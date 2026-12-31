"""The person's API key: where it is kept and the client that uses it.

- The key is the person's own, created on the API Keys page of the web app. It acts as that person.
- It is stored in the OS keychain (Keychain on a Mac, Credential Manager on Windows) with the strict-mode choice
  and the day it was connected: ``{"key": ..., "strict": true, "connected_on": "2027-01-04"}``. Nowhere else.
- It reaches the connector only through the masked window or a terminal's hidden prompt (see connect.py): never
  from a tool argument, the command line, the environment, a pipe or a file.
- There is nothing to renew. A key that expired or was revoked is refused by the service, and the person connects
  a new one.
"""
from __future__ import annotations

import contextlib
import json
import sys
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx

from .._apikey import is_api_key
from ..client import DEFAULT_BASE_URL, Client
from . import policy
from .config import file_lock
from .errors import ConnectorError, SignedOut
from .guard import ReadOnlyTransport


def default_keyring(platform: str = sys.platform) -> Any:
    """This system's own keychain, named here so that no keyring setting can choose another store (a plain file,
    say). On Windows the entry stays on this computer and does not roam with the person's profile."""
    try:
        if platform == "darwin":
            from keyring.backends.macOS import Keyring
            return Keyring()
        if platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring
            vault = WinVaultKeyring()
            vault.persist = "local machine"
            return vault
        from keyring.backends.SecretService import Keyring as SecretService
        return SecretService()
    except Exception:  # noqa: BLE001 - every use then says the keychain is not available
        return NoKeychain()


class NoKeychain:
    def _refuse(self, *args: Any) -> Any:
        raise RuntimeError("no keychain")

    get_password = set_password = delete_password = _refuse


class KeychainKey:
    """The one keychain entry of this connector."""

    def __init__(self, keyring: Any, lock_path: Path):
        self._kr = keyring
        self._lock_path = lock_path
        self._mutex = threading.RLock()

    @contextlib.contextmanager
    def lock(self):
        with self._mutex, file_lock(self._lock_path):
            yield

    def _read(self) -> Optional[Dict[str, Any]]:
        try:
            value = self._kr.get_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)
        except Exception:  # keyring.errors.KeyringError and backend failures
            raise ConnectorError("keychain_unavailable", policy.KEYCHAIN_UNAVAILABLE, 401) from None
        try:
            entry = json.loads(value) if value else None
        except ValueError:
            return None
        if not isinstance(entry, dict) or not is_api_key(entry.get("key")):
            return None
        return entry

    def _write(self, entry: Dict[str, Any]) -> None:
        try:
            self._kr.set_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT, json.dumps(entry))
        except Exception:
            raise ConnectorError("keychain_unavailable", policy.KEYCHAIN_NOT_SAVED, 401) from None

    # ------------------------------------------------------------------ what others ask
    def key(self) -> str:
        entry = self._read()
        if entry is None:
            raise SignedOut()
        return entry["key"]

    def strict(self) -> bool:
        """The strict-mode choice made when connecting. No key, or anything unreadable: strict."""
        try:
            entry = self._read()
        except ConnectorError:
            return True
        return entry is None or entry.get("strict") is not False

    def save(self, key: str, *, strict: bool = True, today: Optional[date] = None) -> None:
        if not is_api_key(key):
            raise ConnectorError("bad_key", policy.NOT_A_KEY, 400)
        with self.lock():
            self._write({"key": key, "strict": bool(strict), "connected_on": (today or date.today()).isoformat()})

    def tighten(self) -> bool:
        """Turn strict mode on. False when no key is stored."""
        with self.lock():
            entry = self._read()
            if entry is None:
                return False
            self._write(dict(entry, strict=True))
            return True

    def forget(self) -> bool:
        """Delete the entry. False when the keychain still holds it afterwards."""
        with self.lock():
            with contextlib.suppress(Exception):
                self._kr.delete_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)
            try:
                return self._kr.get_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT) in (None, "")
            except Exception:
                return False

    def expiry(self, today: Optional[date] = None) -> Optional[Tuple[date, int]]:
        """(the latest day the key can last to, days left). The service does not tell a key when it expires, so
        this counts the longest a full-access key lasts from the day it was connected; it may end sooner."""
        try:
            entry = self._read()
            end = date.fromisoformat((entry or {}).get("connected_on") or "") + timedelta(days=policy.KEY_MAX_DAYS)
        except (ConnectorError, TypeError, ValueError):
            return None
        return end, (end - (today or date.today())).days


CLIENT_OPTIONS = {"app_url", "sleep", "timeout", "deadline"}  # nothing that could unmask numbers or skip the guard


def key_client(key: str, transport: httpx.BaseTransport, base_url: str = DEFAULT_BASE_URL, **options: Any) -> Client:
    """The client the tools read through: the person's key, numbers masked, behind the read-only guard."""
    if not isinstance(transport, ReadOnlyTransport):
        raise ValueError("the connector's client needs the read-only transport")
    if set(options) - CLIENT_OPTIONS:
        raise ValueError("unsupported client option")
    return Client(api_key=key, base_url=base_url, transport=transport, mask_numbers=True, user_agent="ic-connector",
                  **{k: v for k, v in options.items() if v is not None})


__all__ = ["KeychainKey", "key_client", "default_keyring"]
