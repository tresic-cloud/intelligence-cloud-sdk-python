"""Sign-in and the session.

- Sign-in happens only in a real terminal: the email is typed, the password and any emailed code at a
  hidden prompt. There is no way to pass a password by argument, environment or pipe.
- Only the refresh token is stored, in the OS keychain (``keyring``). The access token lives in memory.
- Refresh tokens are single use. Every renewal runs under a lock file, and the new refresh token is written
  to the keychain before the lock is released (the SDK client calls :meth:`KeychainTokenStore.set` inside
  the store's ``lock()``). A renewal that fails deletes the stored token: the tools then say "signed out".
- A session started with an emailed code cannot be renewed: when it ends, the person signs in again.
- ``logout`` forgets the session on this computer only; the person's other sessions (the web app) go on.
"""
from __future__ import annotations

import contextlib
import getpass
import os
import sys
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

from .._redact import RedactedDict
from ..auth import MemoryTokenStore, Tokens
from ..client import DEFAULT_BASE_URL, Client
from ..errors import AuthError, WrongLoginError
from . import policy
from .config import file_lock
from .errors import ConnectorError, SignedOut
from .guard import ReadOnlyTransport
from .reads import ReadOnlyConversations


# ---------------------------------------------------------------------------------------------- keychain

def default_keyring() -> Any:
    import keyring  # the connector extra
    return keyring


class KeychainTokenStore:
    """A :class:`~intelligence_cloud.TokenStore` that keeps the refresh token in the OS keychain and the
    access token in this process's memory only."""

    def __init__(self, keyring: Any, lock_path: Path):
        self._kr = keyring
        self._lock_path = lock_path
        self._access: Optional[Tokens] = None  # access token + expiry, held with the refresh token it came with

    def _read(self) -> Optional[str]:
        try:
            value = self._kr.get_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)
        except Exception:  # keyring.errors.KeyringError and backend failures
            raise SignedOut("The OS keychain is not available to the connector. " + policy.SIGNED_OUT) from None
        return value or None

    def get(self) -> Optional[Tokens]:
        refresh = self._read()
        if refresh is None:
            self._access = None
            return None
        held = self._access
        if held is None:
            # No access token in this process yet: an expired pair makes the client renew under the lock.
            return Tokens(access_token="", refresh_token=refresh, expires_at=1.0)
        return Tokens(access_token=held.access_token, refresh_token=refresh, expires_at=held.expires_at)

    def set(self, tokens: Optional[Tokens]) -> None:
        if tokens is None:
            self.forget()
            return
        try:
            self._kr.set_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT, tokens.refresh_token)
        except Exception:
            self.forget()
            raise AuthError(401, "keychain", "The session could not be saved to the keychain.",
                            public_message="The session could not be saved to the keychain.") from None
        self._access = Tokens(access_token=tokens.access_token, refresh_token="", expires_at=tokens.expires_at)

    def forget(self) -> None:
        self._access = None
        with contextlib.suppress(Exception):
            self._kr.delete_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)

    def has_session(self) -> bool:
        return self._read() is not None

    @contextlib.contextmanager
    def lock(self):
        with file_lock(self._lock_path):
            yield


# ---------------------------------------------------------------------------------------------- the client

CLIENT_OPTIONS = {"app_url", "sleep", "timeout", "deadline"}  # nothing that could unmask numbers or skip the guard


def make_client(store: Any, transport: httpx.BaseTransport, base_url: str = DEFAULT_BASE_URL, **options: Any) -> Client:
    """A client with no password (it can only renew), numbers masked, behind the read-only guard."""
    if not isinstance(transport, ReadOnlyTransport):
        raise ValueError("the connector's client needs the read-only transport")
    if set(options) - CLIENT_OPTIONS:
        raise ValueError("unsupported client option")
    opts: Dict[str, Any] = {k: v for k, v in options.items() if v is not None}
    return Client(None, None, base_url=base_url, token_store=store, transport=transport, mask_numbers=True,
                  user_agent="ic-connector", **opts)


# ---------------------------------------------------------------------------------------------- terminal

class Terminal:
    """The real terminal. Tests pass their own object with the same four methods."""

    def interactive(self) -> bool:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name == "nt":
            return True
        try:
            open("/dev/tty").close()
        except OSError:
            return False
        return True

    def ask(self, prompt: str) -> Optional[str]:
        try:
            return input(prompt)
        except (EOFError, OSError):
            return None

    def secret(self, prompt: str) -> Optional[str]:
        """Hidden input. getpass's fallback (reading with echo) is refused."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                return getpass.getpass(prompt)
            except (getpass.GetPassWarning, EOFError, OSError):
                return None

    def say(self, text: str) -> None:
        print(text, file=sys.stderr if not sys.stdout.isatty() else sys.stdout)


NO_TERMINAL = ("Signing in needs a terminal window: open Terminal (or PowerShell) and run `ic-connector login`. "
               "The connector never reads a password from an argument, a variable or a pipe.")

LOGIN_ERRORS = {
    "invalid_credentials": "The email or password is wrong.",
    "account_deactivated": "This account is deactivated.",
    "account_not_activated": "This account has not accepted its invitation yet.",
    "federated_address": "This address signs in through the company's identity provider; the connector needs a "
                         "password sign-in.",
}


class LoginFailed(ConnectorError):
    def __init__(self, message: str, code: str = "login_failed"):
        super().__init__(code, message, 401)


def _error_code(body: Any) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    code = err.get("code") if isinstance(err, dict) else err
    return str(code or "").lower()


@dataclass
class SignIn:
    tokens: Tokens
    used_code: bool


def _post(http: httpx.Client, base_url: str, path: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    try:
        resp = http.post(base_url.rstrip("/") + path, json=RedactedDict(body), headers={"Accept": "application/json"})
    except httpx.HTTPError:
        raise LoginFailed("Intelligence Cloud could not be reached. Check the network and try again.",
                          "network") from None
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


def _tokens(data: Dict[str, Any]) -> Optional[Tokens]:
    if not isinstance(data.get("access_token"), str) or not isinstance(data.get("refresh_token"), str):
        return None
    expires = data.get("expires_in")
    return Tokens(access_token=data["access_token"], refresh_token=data["refresh_token"],
                  expires_at=time.time() + float(expires) if isinstance(expires, (int, float)) and expires else 0.0)


def sign_in(term: Any, transport: ReadOnlyTransport, base_url: str = DEFAULT_BASE_URL) -> SignIn:
    """Ask for the email, password and (when the account needs one) the emailed code. Returns the tokens;
    stores nothing."""
    if not term.interactive():
        raise LoginFailed(NO_TERMINAL, "no_terminal")
    email = (term.ask("Email: ") or "").strip()
    if not email or "@" not in email:
        raise LoginFailed("Type the email address you sign in with.", "no_email")
    password = term.secret("Password (hidden): ")
    if not password:
        raise LoginFailed(NO_TERMINAL if password is None else "No password typed.", "no_password")
    with httpx.Client(transport=transport, timeout=30) as http:
        status, data = _post(http, base_url, "/auth/login", {"email": email, "password": password})
        del password
        if status == 429:
            raise LoginFailed("Too many sign-ins from this network. Wait a minute and try again.", "rate_limited")
        if status != 200:
            raise LoginFailed(LOGIN_ERRORS.get(_error_code(data), f"Sign-in failed (HTTP {status})."))
        used_code = data.get("status") == "mfa_required"
        if used_code:
            data = _code(term, http, base_url, data)
    if data.get("password_expired"):
        raise LoginFailed("This password has expired. Change it in the Intelligence Cloud app, then sign in again.",
                          "password_expired")
    tokens = _tokens(data)
    if tokens is None:
        raise LoginFailed("Sign-in failed (unexpected answer).")
    return SignIn(tokens, used_code)


def _code(term: Any, http: httpx.Client, base_url: str, first: Dict[str, Any]) -> Dict[str, Any]:
    mfa_token = first.get("mfa_token")
    if not isinstance(mfa_token, str) or not mfa_token:
        raise LoginFailed("This account needs an emailed sign-in code, and the sign-in did not start one. Try again.",
                          "mfa_unavailable")
    n = first.get("code_length") if isinstance(first.get("code_length"), int) else 6
    where = first.get("masked_email") if isinstance(first.get("masked_email"), str) else "your email"
    term.say(f"A {n}-digit sign-in code was sent to {where}. Type r to send a new one.")
    for _ in range(policy.MFA_ATTEMPTS):
        code = (term.secret("Code (hidden, or r to resend): ") or "").strip()
        if code.lower() == "r":
            _post(http, base_url, "/auth/mfa/challenge", {"mfa_token": mfa_token})
            term.say("A new code was sent.")
            continue
        if not code:
            continue
        status, data = _post(http, base_url, "/auth/mfa/verify", {"mfa_token": mfa_token, "otp": code})
        if status == 200 and _tokens(data) is not None:
            term.say(policy.CODE_SESSION_NOTE)
            return data
        if status == 429:
            raise LoginFailed("Too many tries. Wait a minute and sign in again.", "rate_limited")
        term.say("That code did not work.")
    raise LoginFailed("Sign-in not completed: the code was not accepted.", "mfa_failed")


def check_user_login(tokens: Tokens, transport: ReadOnlyTransport, base_url: str = DEFAULT_BASE_URL) -> Any:
    """Who the new tokens belong to, read before anything is stored. Raises WrongLoginError for an
    administrator login. Returns (reads, me, store) so the checks can run on the same session."""
    store = MemoryTokenStore(tokens)
    client = make_client(store, transport, base_url)
    reads = ReadOnlyConversations(client)
    me = reads.me()  # WrongLoginError for anything but a user login
    return reads, me, store


def save(store: KeychainTokenStore, tokens: Tokens) -> None:
    with store.lock():
        store.set(tokens)


Factory = Callable[[], ReadOnlyConversations]

__all__ = ["KeychainTokenStore", "Terminal", "sign_in", "check_user_login", "save", "make_client", "LoginFailed",
           "WrongLoginError", "default_keyring"]
