"""Sign-in and the session.

- Sign-in happens only in a real terminal: the email is typed, the password and any emailed code at a
  hidden prompt. There is no way to pass a password by argument, environment or pipe.
- The keychain entry (``keyring``) holds the refresh token and the strict-mode choice made at sign-in, as
  ``{"refresh": ..., "strict": true|false}``. The access token lives in memory. Relaxing strict mode needs a
  new sign-in (``ic-connector login --no-strict``), so it needs the password; tightening it does not.
- Refresh tokens are single use, and sending a used one ends every session of the person, the web app
  included. So every renewal runs under the lock file in the connector's fixed folder and, **before the
  refresh is sent, the entry is taken out of the keychain** (kept in memory). On success the new entry is
  written before the lock is released. If the process stops in between, no token is left to replay: the
  next start says "signed out". The entry is put back only when the request provably never left this
  computer (no connection, or a 429 the service did not act on); then the tool says the service could not
  be reached.
- The SDK client never renews by itself: :class:`ConnectorClient` asks this session for the access token.
- A session started with an emailed code cannot be renewed: when it ends, the person signs in again.
- ``logout`` forgets the session on this computer only; the person's other sessions (the web app) go on.
"""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import json
import os
import sys
import threading
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

from .._redact import RedactedDict
from ..auth import MemoryTokenStore, Tokens
from ..client import DEFAULT_BASE_URL, NOT_SENT, Client
from ..errors import WrongLoginError
from . import policy
from .config import file_lock, write_json
from .errors import ConnectorError, SignedOut
from .guard import ReadOnlyTransport
from .reads import ReadOnlyConversations

KEYCHAIN_UNAVAILABLE = "The OS keychain is not available to the connector. " + policy.SIGNED_OUT
UNREACHABLE = "Intelligence Cloud could not be reached. Check the network and try again."
ACCESS_SKEW = 30.0  # renew this many seconds before the access token expires
SPENT_FILE = "spent.json"  # hashes of refresh tokens already sent (never the tokens)
SPENT_KEEP = 64


class SpentUnreadable(ConnectorError):
    def __init__(self) -> None:
        super().__init__("session_unverifiable", "The connector's record of used sessions could not be read, so it "
                                                 "did not renew the session. Run `ic-connector login` in a terminal "
                                                 "window.", 401)


# ---------------------------------------------------------------------------------------------- keychain

def default_keyring() -> Any:
    import keyring  # the connector extra
    return keyring


class KeychainSession:
    """The signed-in session: the keychain entry, the access token in memory, and renewal under the lock."""

    def __init__(self, keyring: Any, lock_path: Path, transport: ReadOnlyTransport,
                 base_url: str = DEFAULT_BASE_URL, clock: Callable[[], float] = time.time):
        if not isinstance(transport, ReadOnlyTransport):
            raise ValueError("the session needs the read-only transport")
        self._kr = keyring
        self._lock_path = lock_path
        self._transport = transport
        self._base_url = base_url.rstrip("/")
        self._clock = clock
        self._access: Optional[Tokens] = None
        self._mutex = threading.RLock()

    # ------------------------------------------------------------------ the entry
    def _read(self) -> Optional[Dict[str, Any]]:
        try:
            value = self._kr.get_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)
        except Exception:  # keyring.errors.KeyringError and backend failures
            raise SignedOut(KEYCHAIN_UNAVAILABLE) from None
        if not value:
            return None
        try:
            entry = json.loads(value)
        except ValueError:
            return None
        if not isinstance(entry, dict) or not isinstance(entry.get("refresh"), str) or not entry["refresh"]:
            return None
        return entry

    def _write(self, entry: Dict[str, Any]) -> None:
        try:
            self._kr.set_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT,
                                  json.dumps({"refresh": entry["refresh"], "strict": entry.get("strict") is not False}))
        except Exception:
            self._give_up()  # whatever is stored now may be a spent token: it must not stay readable
            raise SignedOut("The session could not be saved to the keychain. " + policy.SIGNED_OUT) from None

    def _delete(self) -> None:
        with contextlib.suppress(Exception):
            self._kr.delete_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT)

    def _gone(self) -> bool:
        """True when the keychain holds no entry (read back after a delete)."""
        try:
            return self._kr.get_password(policy.KEYRING_SERVICE, policy.KEYRING_ACCOUNT) in (None, "")
        except Exception:
            return False

    def _give_up(self) -> None:
        """Delete the entry and confirm it is gone; when it cannot be removed, the spent list (below) still
        stops it from ever being sent."""
        self._access = None
        self._delete()
        if not self._gone():
            self._delete()

    # ------------------------------------------------------------------ refresh tokens already sent
    # A short list of one-way hashes of the refresh tokens this computer has sent. A token on the list is
    # never sent again, whatever the keychain says (a keychain that refused a delete, a restore after a crash).
    def _spent_path(self) -> Path:
        return self._lock_path.parent / SPENT_FILE

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(("ic-connector-spent:" + token).encode("utf-8")).hexdigest()

    def _spent(self) -> list:
        """The hashes. A missing file is an empty list; a file that exists but cannot be read refuses renewal
        (fails closed): it could hide a token that was already sent."""
        path = self._spent_path()
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError):
            raise SpentUnreadable() from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise SpentUnreadable() from None
        spent = data.get("spent") if isinstance(data, dict) else None
        if not isinstance(spent, list) or not all(isinstance(h, str) for h in spent):
            raise SpentUnreadable()
        return spent

    def _mark_spent(self, token: str) -> None:
        spent = [h for h in self._spent() if h != self._hash(token)] + [self._hash(token)]
        write_json(self._spent_path(), {"spent": spent[-SPENT_KEEP:]})

    @contextlib.contextmanager
    def lock(self):
        with self._mutex, file_lock(self._lock_path):
            yield

    # ------------------------------------------------------------------ what others ask
    def has_session(self) -> bool:
        """Read under the lock: while another process renews, the entry is briefly out of the keychain."""
        with self.lock():
            return self._read() is not None

    def strict(self) -> bool:
        """The strict-mode choice stored with the session. No session, or anything unreadable: strict."""
        try:
            with self.lock():
                entry = self._read()
        except SignedOut:
            return True
        return entry is None or entry.get("strict") is not False

    def save(self, tokens: Tokens, strict: bool = True) -> None:
        """Store a new sign-in (called by ``login`` only). A spent list that cannot be read is started afresh:
        the new token has never been sent, and the old entry is replaced."""
        with self.lock():
            try:
                self._spent()
            except SpentUnreadable:
                write_json(self._spent_path(), {"spent": []})
            self._write({"refresh": tokens.refresh_token, "strict": bool(strict)})
            self._access = Tokens(access_token=tokens.access_token, refresh_token="", expires_at=tokens.expires_at)

    def tighten(self) -> bool:
        """Turn strict mode on for the stored session. Returns False when there is no session."""
        with self.lock():
            entry = self._read()
            if entry is None:
                return False
            entry["strict"] = True
            self._write(entry)
            return True

    def forget(self) -> bool:
        """Delete the entry. False when the keychain still holds it afterwards."""
        with self.lock():
            self._give_up()
            return self._gone()

    def drop_access(self) -> None:
        self._access = None

    # ------------------------------------------------------------------ the access token
    def _fresh(self, held: Optional[Tokens], stale: Optional[str]) -> bool:
        if held is None or not held.access_token or (stale is not None and held.access_token == stale):
            return False
        return not held.expires_at or self._clock() < held.expires_at - ACCESS_SKEW

    def access_token(self, stale: Optional[str] = None) -> Tokens:
        """A usable access token, renewing under the lock when there is none or ``stale`` was refused."""
        held = self._access
        if self._fresh(held, stale):
            return held  # type: ignore[return-value]
        with self.lock():
            held = self._access
            if self._fresh(held, stale):
                return held  # type: ignore[return-value]
            entry = self._read()
            if entry is None:
                self._access = None
                raise SignedOut()
            self._renew_locked(entry)
            return self._access  # type: ignore[return-value]

    def _renew_locked(self, entry: Dict[str, Any]) -> None:
        """Under the lock. The order is what keeps a single-use token from being sent twice:
        1. a token already on the spent list is never sent: the session is given up;
        2. the entry is taken out of the keychain and the delete is read back; if it is still there, nothing
           is sent (the keychain is not working);
        3. the token goes on the spent list (if that cannot be written, the entry is put back and nothing is
           sent);
        4. the refresh is sent on a fresh connection that is closed afterwards;
        5. success: the new entry is written before the lock is released. The token is put back only when the
           request provably never left this computer, or the service answered 429 (it did not use the token);
           every other outcome may have reached the service, so the session is given up."""
        self._access = None
        token = entry["refresh"]
        if self._hash(token) in self._spent():
            self._give_up()
            raise SignedOut()
        self._delete()  # the tombstone: from here on a stop leaves no token to replay
        if not self._gone():
            raise SignedOut("The OS keychain did not let the connector update the session, so it was not "
                            "renewed. Check the keychain, then run `ic-connector login` in a terminal window.")
        try:
            self._mark_spent(token)
        except (OSError, ConnectorError):
            self._write(entry)  # nothing was sent: the token is unused, put it back
            raise ConnectorError("folder_unavailable", "The connector could not update its folder, so it did not "
                                                       "renew the session. Check that your user can write to it, "
                                                       "then try again.", 503) from None
        fresh = self._transport.fresh()
        http = httpx.Client(transport=fresh, timeout=30)
        try:
            resp = http.post(self._base_url + "/auth/refresh", json=RedactedDict(refresh_token=token),
                             headers={"Accept": "application/json", "Connection": "close"})
            body = resp.read()
        except NOT_SENT:
            self._unmark_and_restore(entry)  # provably never left: the token is unused, put it back
            raise ConnectorError("network", UNREACHABLE, 0) from None
        except httpx.HTTPError:
            self._give_up()  # it may have reached the service: the token counts as spent
            raise SignedOut() from None
        finally:
            http.close()
            fresh.close()
        if resp.status_code == 429:
            self._unmark_and_restore(entry)  # refused before use
            raise ConnectorError("rate_limited", "Intelligence Cloud asked the connector to slow down. "
                                                 "Try again in a minute.", 429)
        try:
            data = json.loads(body) if resp.status_code == 200 and body else {}
        except ValueError:
            data = {}
        tokens = _tokens(data if isinstance(data, dict) else {})
        if tokens is None:
            self._give_up()
            raise SignedOut()
        self._write({"refresh": tokens.refresh_token, "strict": entry.get("strict") is not False})
        self._access = Tokens(access_token=tokens.access_token, refresh_token="", expires_at=tokens.expires_at)

    def _unmark_and_restore(self, entry: Dict[str, Any]) -> None:
        h = self._hash(entry["refresh"])
        with contextlib.suppress(OSError):
            write_json(self._spent_path(), {"spent": [x for x in self._spent() if x != h]})
        self._write(entry)


# ---------------------------------------------------------------------------------------------- the client

CLIENT_OPTIONS = {"app_url", "sleep", "timeout", "deadline"}  # nothing that could unmask numbers or skip the guard


class ConnectorClient(Client):
    """The SDK client with its token handling replaced: every access token comes from the session, which
    renews with the tombstone rule above. The client never signs in or renews by itself."""

    def __init__(self, session: KeychainSession, transport: ReadOnlyTransport, base_url: str, **options: Any):
        super().__init__(None, None, base_url=base_url, transport=transport, mask_numbers=True,
                         user_agent="ic-connector", **options)
        self._session = session

    def _current_tokens(self) -> Tokens:
        return self._session.access_token()

    def _renew(self, stale: Tokens) -> Tokens:
        return self._session.access_token(stale=stale.access_token if stale is not None else "")

    def login(self) -> Dict[str, Any]:  # never: sign-in happens in a terminal only
        raise SignedOut()


def _client_options(options: Dict[str, Any]) -> Dict[str, Any]:
    if set(options) - CLIENT_OPTIONS:
        raise ValueError("unsupported client option")
    return {k: v for k, v in options.items() if v is not None}


def session_client(session: KeychainSession, transport: httpx.BaseTransport, base_url: str = DEFAULT_BASE_URL,
                   **options: Any) -> Client:
    """The client the tools read through: numbers masked, behind the read-only guard, tokens from the session."""
    if not isinstance(transport, ReadOnlyTransport):
        raise ValueError("the connector's client needs the read-only transport")
    return ConnectorClient(session, transport, base_url, **_client_options(options))


def make_client(store: Any, transport: httpx.BaseTransport, base_url: str = DEFAULT_BASE_URL,
                **options: Any) -> Client:
    """A client on a token store (sign-in only: the tokens just issued, before anything is stored)."""
    if not isinstance(transport, ReadOnlyTransport):
        raise ValueError("the connector's client needs the read-only transport")
    return Client(None, None, base_url=base_url, token_store=store, transport=transport, mask_numbers=True,
                  user_agent="ic-connector", **_client_options(options))


# ---------------------------------------------------------------------------------------------- terminal

class Terminal:
    """The real terminal. Tests pass their own object with the same four methods."""

    def interactive(self) -> bool:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name == "nt":
            return windows_console()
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


class _WindowsConsoleAPI:
    """The two calls the console check needs, from msvcrt and kernel32."""

    def get_osfhandle(self, fd: int) -> int:
        import msvcrt
        return msvcrt.get_osfhandle(fd)

    def get_console_mode(self, handle: int) -> bool:
        import ctypes
        from ctypes import wintypes
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))  # type: ignore[attr-defined]


def windows_console(stdin: Any = None, api: Any = None) -> bool:
    """True only when standard input is a real Windows console. ``isatty()`` alone is also true for NUL; the
    console API (``GetConsoleMode``) answers only for a console. Anything that cannot be determined is False."""
    api = api if api is not None else _WindowsConsoleAPI()
    try:
        handle = api.get_osfhandle((stdin or sys.stdin).fileno())
        if handle is None or handle == -1:
            return False
        return api.get_console_mode(handle) is True
    except Exception:
        return False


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


Factory = Callable[[], ReadOnlyConversations]

__all__ = ["KeychainSession", "ConnectorClient", "Terminal", "sign_in", "check_user_login", "session_client",
           "make_client", "LoginFailed", "WrongLoginError", "default_keyring", "windows_console"]
