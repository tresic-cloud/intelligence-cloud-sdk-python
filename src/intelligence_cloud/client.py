"""The Intelligence Cloud API client."""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import random
import re
import threading
import time
import uuid
import warnings
from typing import Any, Callable, ContextManager, Dict, Iterator, Mapping, Optional
from urllib.parse import quote, urlsplit

import httpx

from . import _spec
from ._base import Page
from ._version import __version__
from ._redact import RedactedDict, redacted_copy
from ._apikey import INVALID_KEY, PASSWORD_DEPRECATION, is_api_key, refused_with_key
from .auth import MemoryTokenStore, Tokens, TokenStore
from .errors import (
    NetworkError,
    EXTENSION_CONFLICT_MESSAGE,
    ApiError,
    ApiKeyNotAllowedError,
    AuthError,
    ConflictError,
    InvalidRequestError,
    MfaRequiredError,
    NotFoundError,
    PasswordExpiredError,
    RateLimitError,
    ValidationError,
    extension_conflict_numbers,
    requested_numbers,
)

DEFAULT_BASE_URL = "https://app.intelligence.cloud/api/v1"
DEFAULT_APP_URL = "https://app.intelligence.cloud"  # the app's own address; providers often use their own

# Test endpoints whose error text is never surfaced (only success and the HTTP status).
SANITIZED_ERRORS = {"testConnector", "testFirstAlertWebhook", "testAfterCallWebhook"}
# Replies that carry a webhook address or a signing secret: returned as dicts that print with both hidden.
REDACTED_RESPONSES = {"listLocationWebhooks", "createLocationWebhook", "getWebhook", "updateWebhook",
                      "createWebhookSigningSecret", "getWebhookSigningSecret",
                      "listUserWebhooks", "createUserWebhook", "listMyWebhooks", "createMyWebhook"}
# Endpoints whose 409 is the extension-conflict check. The SDK replaces its text with a fixed message.
EXTENSION_CONFLICT_OPS = {"setUserNumberMappings", "updateUserAfterCallSettings"}
RETRY_METHODS = {"GET", "PUT", "PATCH", "DELETE"}
LOGIN_RATE_LIMIT_WAIT = 60.0
MAX_RETRY_AFTER = 60.0  # a longer Retry-After is not waited out: the request fails with RateLimitError
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
API_KEY_ENV = "IC_API_KEY"
# Set by intelligence_cloud.testing while it builds its own password clients, so the deprecation warning
# is kept for the caller's own code.
_QUIET_PASSWORD_WARNING: contextvars.ContextVar[bool] = contextvars.ContextVar("ic_quiet_password_warning", default=False)
_password_warned = False


def _warn_password_sign_in() -> None:
    """The password sign-in deprecation warning, once per process."""
    global _password_warned
    if _password_warned or _QUIET_PASSWORD_WARNING.get():
        return
    _password_warned = True
    warnings.warn(PASSWORD_DEPRECATION, DeprecationWarning, stacklevel=3)


def check_base_url(base_url: str) -> str:
    """Refuse anything but https, except on this machine (localhost, 127.0.0.1, ::1)."""
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return base_url
    if parts.scheme == "http" and host in LOCAL_HOSTS:
        return base_url
    raise InvalidRequestError("base_url must be an https:// URL (http:// only for localhost)")


DEFAULT_DEADLINE = 120.0
# Failures raised before the request left this machine: the server cannot have acted on them.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.LocalProtocolError,
            httpx.UnsupportedProtocol)


def attempt_timeout(seconds: float) -> httpx.Timeout:
    """httpx times each phase separately; split ``seconds`` across them so that one attempt stays within
    ``seconds`` (a response that keeps sending bytes slowly can still run past it: httpx times the gap
    between reads, not the whole read)."""
    return httpx.Timeout(connect=seconds * 0.2, write=seconds * 0.2, read=seconds * 0.5, pool=seconds * 0.1)


_RETRY_AFTER_RE = re.compile(r"^[0-9]{1,9}(\.[0-9]+)?$")


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """Retry-After as seconds (a float), the same in every SDK: only non-negative decimal seconds
    (``[0-9]+(.[0-9]+)?``, at most 9 digits before the point) count. Anything else (an HTTP date, "INF",
    "NaN", "1e2", a negative number, an empty value) is treated as if the header were absent (None),
    so the client's own backoff applies."""
    if value is None or not _RETRY_AFTER_RE.fullmatch(value):
        return None
    return float(value)


_retry_after_seconds = parse_retry_after


def check_app_url(app_url: str) -> str:
    """The app address for page links: https only, trailing slash removed."""
    parts = urlsplit(app_url or "")
    if parts.scheme != "https" or not parts.hostname:
        raise InvalidRequestError("app_url must be an https:// URL")
    return app_url.rstrip("/")


class Client:
    """Calls the API with an API key, or (deprecated) an integration user's email and password.

    ``Client(api_key=...)`` sends the key on every request; with no ``api_key``, ``email`` or
    ``password`` the key is read from the ``IC_API_KEY`` environment variable. A key acts as the user it
    belongs to, with that user's permissions: an admin's key for customers and users, a frontline user's own
    key for that person's conversation data. Signing in with an email and password still works, is
    deprecated and will be retired on 31 March 2027.

    One client per credential. Admin (reseller admin) and frontline logins see different data:
    use one client for each. ``client.accounts`` needs an administrator login and
    ``client.conversations`` a user login. ``mask_numbers=False`` shows caller numbers in full in
    ``client.conversations`` (by default only their last four digits are shown). ``app_url`` is the
    app's address for call and alert page links (default https://app.intelligence.cloud).
    Options, retries and errors: https://docs.intelligence.cloud/sdk/configuration

    >>> client = Client()  # the key from IC_API_KEY
    >>> client.intelligence.whoami()["role"]
    """

    def __init__(
        self,
        email: Optional[str] = None,
        password: Optional[str] = None,
        *,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        token_store: Optional[TokenStore] = None,
        timeout: float = 30,
        user_agent: Optional[str] = None,
        max_retries: int = 3,
        transport: Optional[httpx.BaseTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
        login_rate_limit_wait: float = LOGIN_RATE_LIMIT_WAIT,
        keep_unknown_fields: bool = False,
        mask_numbers: bool = True,
        app_url: str = DEFAULT_APP_URL,
        deadline: float = DEFAULT_DEADLINE,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.base_url = check_base_url(base_url).rstrip("/")
        if api_key is not None and (email is not None or password is not None):
            raise InvalidRequestError("Use either api_key or email and password, not both.")
        if api_key is None and email is None and password is None:
            api_key = os.environ.get(API_KEY_ENV) or None
        if api_key is not None:
            if not is_api_key(api_key):
                raise InvalidRequestError(INVALID_KEY)
            if token_store is not None:
                raise InvalidRequestError("token_store is not used with an API key: a key needs no sign-in or tokens.")
        elif not email or not password:
            raise InvalidRequestError("Give api_key (or set IC_API_KEY), or email and password.")
        self._api_key = api_key  # never printed: __repr__ and errors leave it out
        self._email = email
        self._password = password
        if api_key is None:
            _warn_password_sign_in()
        self._store: TokenStore = token_store or MemoryTokenStore()
        self._auth_lock = threading.Lock()
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        if not isinstance(deadline, (int, float)) or isinstance(deadline, bool) or deadline <= 0:
            raise InvalidRequestError("deadline: a number of seconds above 0")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise InvalidRequestError("timeout: a number of seconds above 0")
        self._deadline = float(deadline)
        self._timeout = float(timeout)
        self._local = threading.local()  # the current request's deadline, per thread
        self._login_wait = max(0.0, float(login_rate_limit_wait))
        self.keep_unknown_fields = keep_unknown_fields
        # client.conversations shows caller numbers as their last four digits unless this is False.
        self.mask_numbers = mask_numbers
        # The app's address for links to call and alert pages (client.conversations.reference).
        self.app_url = check_app_url(app_url)
        self._writes = 0  # write requests attempted; account helpers use it to tell a clean stop from a partial one
        ua = f"intelligence-cloud-python/{__version__}"
        if user_agent:
            ua = f"{user_agent} {ua}"
        self._http = httpx.Client(timeout=attempt_timeout(self._timeout), transport=transport,
                                  headers={"User-Agent": ua})
        self._spent_refresh_tokens: set = set()

        from .resources import (
            AccountAPI, AfterCallSettingsAPI, AlertsAPI, CallsAPI, CompaniesAPI, ConnectorsAPI,
            FirstAlertAPI, GroupsAPI, InsightsAPI, InsightsHubAPI, LocationsAPI, ProductsAPI,
            ResellersAPI, SsoAPI, TasksAPI, UsersAPI, WebhooksAPI,
        )
        from .accounts import Accounts
        from .conversations import Conversations
        from .intelligence import Intelligence

        self.resellers = ResellersAPI(self)
        self.companies = CompaniesAPI(self)
        self.sso = SsoAPI(self)
        self.products = ProductsAPI(self)
        self.locations = LocationsAPI(self)
        self.groups = GroupsAPI(self)
        self.connectors = ConnectorsAPI(self)
        self.first_alert = FirstAlertAPI(self)
        self.insights_hub = InsightsHubAPI(self)
        self.users = UsersAPI(self)
        self.after_call_settings = AfterCallSettingsAPI(self)
        self.account = AccountAPI(self)
        self.calls = CallsAPI(self)
        self.alerts = AlertsAPI(self)
        self.tasks = TasksAPI(self)
        self.insights = InsightsAPI(self)
        self.webhooks = WebhooksAPI(self)
        self.intelligence = Intelligence(self)
        self.accounts = Accounts(self)
        self.conversations = Conversations(self)

    def __repr__(self) -> str:
        if self._api_key is not None:
            return f"Client(base_url={self.base_url!r}, auth_method='api_key')"
        return f"Client(base_url={self.base_url!r}, email={self._email!r})"

    @property
    def auth_method(self) -> str:
        """``"api_key"`` or ``"password"``: how this client authenticates. The key itself is never exposed."""
        return "api_key" if self._api_key is not None else "password"

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP connections. This does not sign out; tokens simply expire."""
        self._http.close()

    # ------------------------------------------------------------------ auth

    def _store_lock(self) -> ContextManager[Any]:
        """The token store's own (cross-process) lock, when it has one."""
        lock = getattr(self._store, "lock", None)
        return lock() if callable(lock) else contextlib.nullcontext()

    def login(self) -> Dict[str, Any]:
        """Sign in now and return the signed-in user. The client also signs in by itself on first use.
        Only for email and password sign-in (deprecated): a client with an API key needs no sign-in."""
        self._no_key("login()")
        with self._budget(), self._auth_lock, self._store_lock():
            return self._login_locked()

    def logout(self) -> None:
        """Sign out. **This ends every session of this user**, including the web app.

        The SDK never calls it by itself. Integration jobs normally let tokens expire instead.
        Only for email and password sign-in: an API key is revoked in the app, not signed out.
        """
        self._no_key("logout()")
        tokens = self._store.get()
        if tokens is None:
            return
        with self._budget():
            resp = self._send_raw("POST", "/auth/logout", op_id="logout", tokens=tokens)
        self._store.set(None)
        if resp.status_code >= 400 and resp.status_code != 401:
            self._raise(resp, "logout")

    def _no_key(self, what: str) -> None:
        if self._api_key is not None:
            raise InvalidRequestError(f"{what} is for email and password sign-in; a client with an API key needs none.")

    def _login_locked(self) -> Dict[str, Any]:
        if not self._email or not self._password:
            text = "No credentials: pass email and password to Client"
            raise AuthError(401, None, text, public_message=text)
        body = RedactedDict(email=self._email, password=self._password)  # prints with the password hidden
        waited = False
        while True:
            resp = self._send_with_retries("POST", "/auth/login", op_id="login", json_body=body,
                                           auth=False, retry_429=False, retry_failures=True, only_unsent=True,
                                           retry_5xx=True)
            if resp.status_code == 429 and not waited and self._login_wait > 0:
                # Wait once, but only when the server's Retry-After fits the configured wait: a longer
                # one fails at once with RateLimitError.retry_after instead of blocking first.
                ra = _retry_after_seconds(resp.headers.get("Retry-After"))
                if ra is None or ra <= self._login_wait:
                    waited = True
                    if not self._wait(ra if ra is not None else self._login_wait):
                        break  # the deadline cannot cover the wait: RateLimitError below
                    continue
            break
        if resp.status_code >= 400:
            self._raise(resp, "login")
        data = _spec.project_response("login", resp.status_code, self._json(resp))
        if not isinstance(data, dict):
            raise AuthError(resp.status_code, None, "Unexpected sign-in response",
                            public_message="Unexpected sign-in response")
        if data.get("status") == "mfa_required":
            raise MfaRequiredError()
        if data.get("password_expired"):
            text = "The password has expired. Change it in the app, then sign in again."
            raise PasswordExpiredError(resp.status_code, "password_expired", text, public_message=text)
        self._store.set(self._tokens_from(data))
        return data.get("user") or {}

    @staticmethod
    def _tokens_from(data: Mapping[str, Any]) -> Tokens:
        expires_in = data.get("expires_in") or 0
        return Tokens(
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            expires_at=(time.time() + float(expires_in)) if expires_in else 0.0,
        )

    def _current_tokens(self) -> Tokens:
        tokens = self._store.get()
        if tokens is not None and not tokens.expired():
            return tokens
        with self._auth_lock, self._store_lock():
            tokens = self._store.get()  # re-read: another thread or process may have renewed already
            if tokens is None:
                self._login_locked()
            elif tokens.expired():
                self._renew_locked(tokens)
            return self._store.get()  # type: ignore[return-value]

    def _renew(self, stale: Tokens) -> Tokens:
        with self._auth_lock, self._store_lock():
            current = self._store.get()
            if current is not None and current.access_token != stale.access_token:
                return current  # another thread or process already renewed
            self._renew_locked(current or stale)
            return self._store.get()  # type: ignore[return-value]

    def _renew_locked(self, tokens: Tokens) -> None:
        """Rotate the refresh token. A refresh token is used once.

        The token may be sent again only after a 429 (the server did not use it), or after a network
        failure that provably never left this machine. Anything else (a 5xx, a failure after the
        request left, an unreadable response) may have used it: it is never sent again, and the client
        signs in instead. Sending a used refresh token ends every session of the login.
        """
        # The refresh token stays inside ``tokens`` (whose printed form hides it), never in a bare local.
        if tokens.refresh_token in self._spent_refresh_tokens:
            self._login_locked()
            return
        attempt = 0
        while True:
            try:
                resp = self._send_with_retries("POST", "/auth/refresh", op_id="refresh",
                                               json_body=RedactedDict(refresh_token=tokens.refresh_token), auth=False,
                                               retry_429=False, retry_failures=True, only_unsent=True)
            except NetworkError:
                resp = None
            if resp is None or resp.status_code != 429:
                break
            wait = self._backoff(attempt, resp.headers.get("Retry-After"))
            if attempt >= self._max_retries or wait is None or not self._wait(wait):
                self._raise(resp, "refresh")
            attempt += 1
        self._spent_refresh_tokens.add(tokens.refresh_token)
        if resp is not None and resp.status_code == 200:
            data = _spec.project_response("refresh", 200, self._json(resp))
            if isinstance(data, dict) and data.get("access_token") and data.get("refresh_token"):
                self._store.set(self._tokens_from(data))  # store the new pair before using it
                return
        self._store.set(None)
        self._login_locked()

    # ------------------------------------------------------------------ transport

    @staticmethod
    def _json(resp: httpx.Response) -> Any:
        if not resp.content:
            return None
        try:
            return resp.json()
        except (ValueError, json.JSONDecodeError):
            return None

    def _url(self, path: str) -> str:
        return self.base_url + path

    def _send_raw(self, method: str, path: str, *, op_id: str, tokens: Optional[Tokens] = None,
                  params: Optional[Mapping[str, str]] = None, json_body: Any = None,
                  headers: Optional[Mapping[str, str]] = None) -> httpx.Response:
        h = RedactedDict({"Accept": "application/json", "X-Request-ID": str(uuid.uuid4())})  # Authorization hidden
        if headers:
            h.update(headers)
        if self._api_key is not None and op_id not in ("login", "refresh", "logout"):
            h["Authorization"] = f"Bearer {self._api_key}"
        elif tokens is not None:
            h["Authorization"] = f"Bearer {tokens.access_token}"
        failed = None
        sent = True
        remaining = self._remaining()
        if remaining <= 0:
            raise NetworkError("timeout", "deadline reached", request_sent=False)
        try:
            return self._http.request(method, self._url(path), params=params or None, json=json_body,
                                      headers=h, timeout=attempt_timeout(min(self._timeout, remaining)))
        except httpx.HTTPError as exc:
            kind = ("timeout" if isinstance(exc, httpx.TimeoutException)
                    else "transport" if isinstance(exc, httpx.TransportError)
                    else "decoding" if isinstance(exc, httpx.DecodingError) else "transport")
            failed = (kind, type(exc).__name__)
            sent = not isinstance(exc, NOT_SENT)
        # Raised outside the except block so the HTTP library's error, which holds the request, is not kept
        # on this error as its context.
        raise NetworkError(*failed, request_sent=sent)

    def _send_with_retries(self, method: str, path: str, *, op_id: str, params=None, json_body=None,
                           headers: Optional[Dict[str, str]] = None, auth: bool = True,
                           retry_429: bool = True, retry_failures: Optional[bool] = None,
                           only_unsent: bool = False, retry_5xx: Optional[bool] = None) -> httpx.Response:
        """Send with the retry policy (README "Retries"): network failures and 5xx are retried up to
        ``max_retries`` with backoff for idempotent requests (reads, updates, deletes, user create with
        its idempotency key) and for sign-in and token renewal (``retry_failures``; renewal retries a
        network failure only when the request never left, ``only_unsent``, so a refresh token is never
        sent twice). 429 honours Retry-After up to MAX_RETRY_AFTER; a longer one fails at once."""
        headers = dict(headers or {})
        idempotent = method in RETRY_METHODS or "Idempotency-Key" in headers
        if retry_failures is not None:
            idempotent = retry_failures
        attempt = 0
        refreshed = False
        while True:
            if attempt > 0 and "Idempotency-Key" in headers:
                headers["Accept-Encoding"] = "identity"
            tokens = self._current_tokens() if auth and self._api_key is None else None
            try:
                resp = self._send_raw(method, path, op_id=op_id, tokens=tokens, params=params,
                                      json_body=json_body, headers=headers)
            except NetworkError as exc:
                if (exc.kind != "decoding" and idempotent and attempt < self._max_retries
                        and not (only_unsent and exc.request_sent)):
                    if not self._wait(self._backoff(attempt, None) or 0.0):
                        raise NetworkError("timeout", "deadline reached", request_sent=exc.request_sent) from None
                    attempt += 1
                    continue
                raise
            if resp.status_code == 401 and auth and not refreshed and self._api_key is None:
                refreshed = True
                self._renew(tokens)  # type: ignore[arg-type]
                continue
            # only_unsent (token renewal): a 5xx may come after the server used the request, so never resend
            five = (idempotent and not only_unsent) if retry_5xx is None else retry_5xx
            retryable = (resp.status_code == 429 and retry_429) or (resp.status_code >= 500 and five)
            if retryable and attempt < self._max_retries:
                wait = self._backoff(attempt, resp.headers.get("Retry-After"))
                if wait is None or not self._wait(wait):
                    return resp  # Retry-After above the limit, or past the deadline: fail now, never wait first
                attempt += 1
                continue
            return resp

    # ------------------------------------------------------------------ the deadline

    @contextlib.contextmanager
    def _budget(self) -> Iterator[None]:
        """Start the deadline for one API request, unless one is running (sign-in inside a request)."""
        if getattr(self._local, "deadline_at", None) is not None:
            yield
            return
        self._local.deadline_at = self._clock() + self._deadline
        try:
            yield
        finally:
            self._local.deadline_at = None

    def _remaining(self) -> float:
        at = getattr(self._local, "deadline_at", None)
        return float("inf") if at is None else at - self._clock()

    def _wait(self, seconds: float) -> bool:
        """Sleep ``seconds`` if the deadline leaves room; otherwise return False without sleeping."""
        if seconds > self._remaining():
            return False
        self._sleep(seconds)
        return True

    @staticmethod
    def _backoff(attempt: int, retry_after: Optional[str]) -> Optional[float]:  # noqa: D401
        """Seconds to wait before the next try, or None when Retry-After asks for more than
        MAX_RETRY_AFTER seconds."""
        wait = parse_retry_after(retry_after)
        if wait is not None:
            return None if wait > MAX_RETRY_AFTER else wait
        base = min(8.0, 0.5 * (2 ** attempt))
        return base + random.uniform(0, base / 2)

    # ------------------------------------------------------------------ errors

    @staticmethod
    def _request_body(resp: httpx.Response) -> Any:
        try:
            content = resp.request.content
            return json.loads(content) if content else None
        except (RuntimeError, ValueError):
            return None

    def _raise(self, resp: httpx.Response, op_id: str) -> None:
        status = resp.status_code
        body = self._json(resp)
        code = message = request_id = None
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                code = err.get("code") or err.get("type")
                message = err.get("message")
                request_id = err.get("request_id")
            elif isinstance(err, str):
                message = err
            elif "statusCode" in body or "message" in body:
                message = body.get("message")
        public: Optional[str] = None  # text the SDK wrote itself; the only text that goes into str(error)
        if message is None:
            message = "Request refused" if body is None and status == 404 else resp.reason_phrase or "Error"
            if body is None and status == 404 and len(str(resp.request.url)) > 1900:
                message = "Refused: the request URL is too long. Send fewer ids per request."
                public = message
        if op_id in SANITIZED_ERRORS:
            message = public = f"Request failed (HTTP {status})."
        if status == 401:
            if self._api_key is not None and public is None:
                public = "The API key cannot be used: it is not valid, has expired or was revoked."
            raise AuthError(status, code, message, request_id, public_message=public)
        if status == 403 and code == "API_KEY_NOT_ALLOWED":
            raise ApiKeyNotAllowedError(self._operation_name(op_id), request_id=request_id,
                                        server_message=message)
        if status == 404:
            raise NotFoundError(status, code, message, request_id, public_message=public)
        if status == 409:
            exts: list = []
            requested = requested_numbers(self._request_body(resp))
            if op_id in EXTENSION_CONFLICT_OPS or requested:
                exts = extension_conflict_numbers(message or "", requested)
                message = public = EXTENSION_CONFLICT_MESSAGE
            raise ConflictError(status, code, message, request_id, extensions=exts, public_message=public,
                                location=resp.headers.get("Location"))
        if status in (400, 422):
            raise ValidationError(status, code, message, request_id, public_message=public)
        if status == 429:
            ra = resp.headers.get("Retry-After")
            raise RateLimitError(status, code, message, request_id,
                                 retry_after=parse_retry_after(ra),
                                 public_message=public)
        raise ApiError(status, code, message, request_id, public_message=public)

    @staticmethod
    def _operation_name(op_id: str) -> str:
        """``"<METHOD> <path template>"`` for an operation: the template, never the filled path."""
        try:
            op = _spec.operation(op_id)
            return f"{op['method']} {op['path']}"
        except Exception:  # an operation the bundled spec does not have
            return op_id

    # ------------------------------------------------------------------ operations

    def _build(self, op_id: str, path: Mapping[str, Any], query: Mapping[str, Any], body: Any):
        op = _spec.operation(op_id)
        url_path = op["path"]
        for name in op["path_params"]:
            value = _spec.check_path_value(path.get(name), f"{op_id}: {name}")
            url_path = url_path.replace("{" + name + "}", quote(value, safe=""))
        params = _spec.encode_query(op_id, query)
        if body is not None:
            _spec.check_body(op_id, body)
        elif op["body"] is not None and op["body"]["required"]:
            from .errors import InvalidRequestError
            raise InvalidRequestError(f"{op_id}: a body is required")
        return op, url_path, params

    def _request(self, op_id: str, path: Mapping[str, Any], query: Mapping[str, Any], body: Any,
                 headers: Optional[Dict[str, str]] = None) -> httpx.Response:
        op, url_path, params = self._build(op_id, path, query, body)
        if self._api_key is not None and refused_with_key(op_id, body):
            raise ApiKeyNotAllowedError(f"{op['method']} {op['path']}")
        if op["method"] != "GET":
            self._writes += 1
        with self._budget():
            resp = self._send_with_retries(op["method"], url_path, op_id=op_id, params=params,
                                           json_body=RedactedDict(body) if body is not None else None,
                                           headers=headers)
        if resp.status_code >= 400:
            self._raise(resp, op_id)
        return resp

    def _call(self, op_id: str, *, path: Mapping[str, Any], query: Mapping[str, Any], body: Any,
              headers: Optional[Dict[str, str]] = None) -> Any:
        resp = self._request(op_id, path, query, body, headers)
        if resp.status_code == 204 or not resp.content:
            return None
        data = _spec.project_response(op_id, resp.status_code, self._json(resp),
                                      keep_unknown=self.keep_unknown_fields)
        return redacted_copy(data) if op_id in REDACTED_RESPONSES else data

    def _page(self, op_id: str, *, path: Mapping[str, Any], query: Mapping[str, Any], body: Any = None) -> Page:
        return Page.from_body(self._call(op_id, path=path, query=query, body=body))

    def _iter(self, op_id: str, *, path: Mapping[str, Any], query: Mapping[str, Any]) -> Iterator[Any]:
        q = dict(query)
        q["limit"] = 100
        cursor: Optional[str] = None
        seen = set()
        while True:
            q["cursor"] = cursor
            page = self._page(op_id, path=path, query=q)
            for item in page.items:
                yield item
            if not page.has_more or not page.next_cursor or page.next_cursor in seen:
                return
            seen.add(page.next_cursor)
            cursor = page.next_cursor
