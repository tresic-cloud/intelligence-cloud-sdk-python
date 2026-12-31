"""Connecting: ask for the key, check it, and only then keep it.

A key is stored only when all of this holds: it has the shape and checksum of a key; the service accepts it; it
belongs to a user (not an administrator); it can list that person's teams (a restricted key cannot); and none of
those teams is in healthcare. Anything else stores nothing and leaves an earlier key as it was.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from .._apikey import is_api_key
from ..errors import ApiError, AuthError, WrongLoginError
from . import checks, policy, window
from .brand import Brand
from .errors import ConnectorError, public_error
from .guard import ReadOnlyTransport
from .reads import ReadOnlyConversations
from .session import KeychainKey, key_client


def steps(brand: Brand) -> str:
    return (f"1. Sign in to {brand.product} in the page that opened in your browser:\n{brand.keys_page}\n"
            "2. Choose Create key. Name it after this computer, choose Full access, 90 days.\n"
            "3. Copy the key and paste it here.\n\n"
            "Your key is kept in this computer's keychain. It is never shown to the assistant.")


def check_key(key: str, transport: ReadOnlyTransport, base_url: str, table: Mapping[str, Any],
              industries: Callable[[Any], Any] = checks.visible_industries) -> Any:
    """Who the key belongs to, or a ConnectorError saying what is wrong with it. Stores nothing."""
    if not is_api_key(key):
        raise ConnectorError("bad_key", policy.NOT_A_KEY, 400)
    reads = ReadOnlyConversations(key_client(key, transport, base_url))
    try:
        me = reads.me()
    except WrongLoginError:
        raise ConnectorError("admin_key", policy.ADMIN_KEY, 403) from None
    except AuthError:
        raise ConnectorError("key_refused", policy.KEY_REFUSED_NEW, 401) from None
    except ApiError as exc:
        if exc.status == 403:
            raise ConnectorError("restricted_key", policy.RESTRICTED_KEY, 403) from None
        raise
    try:
        health = checks.health(industries(reads), table)
    except Exception:  # noqa: BLE001 - fails closed
        health = checks.CheckResult(False, "unknown", policy.INDUSTRY_UNKNOWN)
    if not health.ok:
        raise ConnectorError("healthcare" if health.state == "healthcare" else "industry_unknown", health.message, 403)
    return me


@dataclass
class Attempt:
    state: str = "none"      # none | waiting | connected | failed
    message: str = ""


class Connecting:
    """The window an assistant can open but never see into. One at a time, on its own thread: a person takes
    longer than an assistant waits for a tool, so the tool answers at once and the result is read later."""

    def __init__(self, brand: Brand, keychain: KeychainKey, transport: ReadOnlyTransport, base_url: str,
                 table: Mapping[str, Any], industries: Callable[[Any], Any],
                 ask: Callable[[str, str], str] = window.ask_in_window,
                 open_page: Callable[[str], None] = window.open_page,
                 clear: Callable[[str], None] = window.clear_clipboard):
        self.brand, self.keychain, self.transport, self.base_url = brand, keychain, transport, base_url
        self.table, self.industries = table, industries
        self.ask, self.open_page, self.clear = ask, open_page, clear
        self.last = Attempt()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        """Open the window. False when one is already open."""
        with self._lock:
            if self.last.state == "waiting":
                return False
            self.last = Attempt("waiting")
            self._thread = threading.Thread(target=self._run, name="connect", daemon=True)
            self._thread.start()
            return True

    def wait(self, seconds: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(seconds)

    def _run(self) -> None:
        try:
            self.open_page(self.brand.keys_page)
            me = self.connect(self.ask(f"Connect {self.brand.name}", steps(self.brand)))
            self.last = Attempt("connected", f"Connected as {me.name or 'you'}.")
        except BaseException as exc:  # noqa: BLE001 - every failure becomes a plain sentence
            self.last = Attempt("failed", public_error(exc).message)

    def connect(self, key: str, strict: bool = True) -> Any:
        """Check the key and keep it. Used by the window and by the terminal command."""
        try:
            me = check_key(key, self.transport, self.base_url, self.table, self.industries)
        finally:
            if key.startswith("icl_"):  # also one that was cut short or refused
                self.clear(key)
        self.keychain.save(key, strict=strict)
        return me
