"""The fake API behind :mod:`intelligence_cloud.testing`: an in-memory stand-in served through
``httpx.MockTransport``. No network, no account. Every value it holds is fictional."""
from __future__ import annotations

import json
import re
import secrets
import uuid
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from .. import _spec
from .._apikey import ALPHABET, checksum, is_api_key
from ..client import _QUIET_PASSWORD_WARNING, Client
from .._redact import redact
from ..errors import InvalidRequestError

RESELLER = "00000000-0000-4000-8000-0000000000aa"
VERTICAL = "00000000-0000-4000-8000-0000000000bb"
VERTICAL_NAMES = {VERTICAL: "Service providers"}
CONNECTOR_TYPES = [{"key": "netsapiens", "name": "NetSapiens"}, {"key": "examplepbx", "name": "Example PBX"}]
SECRET_WORDS = ("key", "secret", "token", "password")
ROLES = {"admin": "reseller_admin", "user": "frontline_user"}
CONNECTOR_OUTCOMES = ("active", "connected", "error", "stuck")
# Fictional keys (the first two valid vectors of api_key_vectors.json). The fake accepts any key that
# passes the client's check. A key given to FakeAPI.client() belongs to the login that client acts as
# (the reseller admin, or a frontline user with role="user"); any other key acts as the reseller admin.
# FAKE_REVOKED_API_KEY is answered 401.
FAKE_API_KEY = "icl_live_HJI6vuAifyVe_Ydfo058NlTElsVwqOIb6WRZnVRgHsLJa65oxgZnklfB_0s3z7Z"
FAKE_REVOKED_API_KEY = "icl_live_000000000000_0000000000000000000000000000000000000000000_3x6H6V"
# What the platform refuses to any key with 403 API_KEY_NOT_ALLOWED, among the published paths.
KEY_REFUSED = [
    (None, re.compile(r"/auth/.*")),
    ("GET", re.compile(r"/products")),
    ("GET", re.compile(r"/connector-types")),
    (None, re.compile(r"/resellers/[^/]+/companies/mfa")),
    ("PATCH", re.compile(r"/companies/[^/]+/security-settings")),
]


def new_id() -> str:
    return str(uuid.uuid4())


def _fake_key() -> str:
    """A new fictional key that passes the client's shape and checksum check."""
    body = "icl_live_" + "".join(secrets.choice(ALPHABET) for _ in range(12)) + "_" + \
        "".join(secrets.choice(ALPHABET) for _ in range(43))
    return f"{body}_{checksum(body)}"


def res(type_: str, attrs: Dict[str, Any]) -> Dict[str, Any]:
    return {"data": {"type": type_, "attributes": attrs}}


def page(rows: List[Dict[str, Any]], type_: Optional[str] = None) -> Dict[str, Any]:
    data = [{"type": type_, "attributes": r} for r in rows] if type_ else rows
    return {"data": data, "pagination": {"has_more": False, "next_cursor": None, "total_count": len(rows)}}


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message, "request_id": "req-fake"}})


@dataclass
class FakeRequest:
    """One request the fake received, whatever answered it (sign-in and token renewal are in
    ``auth_log`` instead). Secret-named body values and URL paths are masked."""

    method: str
    path: str  # without the /api/v1 prefix
    query: Dict[str, str]
    body: Any
    operation: Optional[str]  # the operationId it matched in the published spec, or None
    answer: Any = None  # the HTTP status it got, or "network:connect" | "network:read_timeout" | ...


@dataclass(frozen=True)
class SeededPerson:
    """One person ``seed_customer`` created: sign in as them with ``client(role="user", as_user=...)``."""

    user_id: str
    email: str
    license: str  # "base_user" or "base_manager"
    teams: List[str]  # location ids of their teams (Management not listed)
    lines: List[str]


@dataclass
class SeededCustomer:
    """What ``FakeAPI.seed_customer`` built: the customer and the people's ids by email."""

    customer: Any  # intelligence_cloud.Customer
    base_users: Dict[str, str] = field(default_factory=dict)  # email -> user id
    managers: Dict[str, str] = field(default_factory=dict)  # email -> user id
    people: List[SeededPerson] = field(default_factory=list)

    @property
    def company_id(self) -> str:
        return self.customer.company_id


def _op_table() -> List[Tuple[str, "re.Pattern[str]", str]]:
    """(method, path regex, operationId) for every published operation, most specific first."""
    rows = []
    for op_id, op in _spec.spec()["operations"].items():
        rx = re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", op["path"]) + "$")
        rows.append((op["path"].count("{"), -len(op["path"]), op["method"], rx, op_id))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [(m, rx, op_id) for _, _, m, rx, op_id in rows]


class FakeAPI:
    """An in-memory Intelligence Cloud API for tests and CI. Use :meth:`client` to get a real
    :class:`~intelligence_cloud.Client` wired to it.

    It behaves like the API where it matters to callers: products, groups and alert email preferences
    are per location; number mappings are company-wide with one extension per location (409 otherwise);
    new users start with alert email on; connectors settle in the background; a duplicate email is 409;
    access tokens expire and are renewed; and **sending a refresh token a second time ends every session
    of that login**, as on the platform (the old access token stops working; the next call signs in).

    **Strict mode** (``strict=True``, the default) refuses, with the API's error shape:

    - a path or method the published spec does not define (404);
    - a query parameter it does not define (400), or a query value of the wrong type (integer, boolean),
      outside its enum or range, or not in its format (400);
    - a body missing a required top-level field, with a top-level field the spec does not define, or
      with a top-level field of the wrong JSON type, outside its enum or not in its format; for a list,
      each item's type, enum and format (422).

    Formats use explicit patterns, the same in every SDK: whole number ``-?(0|[1-9][0-9]*)``; date
    ``YYYY-MM-DD`` on a real calendar day; date-time RFC 3339 with seconds, "T" and "Z" or "+HH:MM"; uuid
    hyphenated, all lower or all upper case. Body enums and formats come from the bundled spec.
    Secret-named values (key, secret, token, password, pwd, credential, auth) are masked in the log.

    It does **not** check nested objects, rules that join several fields, or how the platform searches
    and sorts; its data is simpler than the platform's. Run once against a test company before release.

    **Supported surface** (everything else is internal and may change): the constructor, :meth:`client`,
    :meth:`new_api_key`, :meth:`seed_customer`, :meth:`seed_calls`, ``connector_outcome``, ``filter_dates``,
    :meth:`user_key`, :meth:`revoke_key`, :meth:`settle_connector`,
    :meth:`fail_next`, :meth:`fail_write`, :meth:`network_down`, :meth:`rate_limit`, :meth:`expire_access_tokens`, the
    request log (:attr:`requests`, :attr:`writes`, :meth:`writes_since`, :meth:`count`,
    :meth:`reset_log`, :attr:`auth_log`) and the readers :meth:`products`, :meth:`numbers`,
    :meth:`fa_numbers`, :meth:`ih_numbers`, :meth:`group_members`.
    """

    def __init__(self, *, connector_outcome: str = "active", role: str = "admin", strict: bool = True,
                 filter_dates: bool = False):
        if connector_outcome not in CONNECTOR_OUTCOMES + ("connecting",):
            raise ValueError(f"connector_outcome: one of {CONNECTOR_OUTCOMES}")
        self.requests: List[FakeRequest] = []
        self._auth_log: List[Tuple[str, str]] = []
        self._calls: List[Tuple[str, str]] = []  # (METHOD, full path), for the SDK's own tests
        self._bodies: List[Tuple[str, str, Any]] = []
        self.connector_outcome = connector_outcome
        self._role = ROLES.get(role, role)
        self._strict = strict
        # filter_dates=True: calls and alerts honour date_from / date_to and are listed newest first, and the
        # Insights Hub dashboard, when no fixed dashboard was seeded, counts topics from the calls in its window.
        self.filter_dates = filter_dates
        self._companies: Dict[str, Dict[str, Any]] = {}
        self._locations: Dict[str, Dict[str, Any]] = {}
        self._groups: Dict[str, Dict[str, Any]] = {}
        self._rules: Dict[str, Dict[str, Any]] = {}
        self._connectors: Dict[str, Dict[str, Any]] = {}
        self._ih_setup: Dict[str, Dict[str, Any]] = {}
        self._ih_config: Dict[str, bool] = {}
        self._fa_config: Dict[str, Dict[str, Any]] = {}
        self._users: Dict[str, Dict[str, Any]] = {}
        self._mappings: Dict[str, List[Dict[str, Any]]] = {}
        self._email_prefs: Dict[Any, Dict[str, Any]] = {}
        self._invitations: List[str] = []  # user ids emailed an invitation, in order
        self._after_call_hooks: Dict[str, Dict[str, Any]] = {}
        self._domains: Dict[str, List[Dict[str, Any]]] = {}
        self._secrets_sent: List[Dict[str, Any]] = []  # connector configs as sent (keys included)
        self._me_extra: Dict[str, Any] = {}
        # conversation data (user reads)
        self._visible_locations: List[Dict[str, Any]] = []
        self._call_rows: List[Dict[str, Any]] = []
        self._call_details: Dict[str, Dict[str, Any]] = {}
        self._alert_rows: List[Dict[str, Any]] = []
        self._task_rows: List[Dict[str, Any]] = []
        self._insights: Dict[str, Any] = {}
        self._clock = 0
        self._access: Dict[str, Tuple[str, str]] = {}  # live access token -> (role, email)
        self._refresh: Dict[str, Tuple[str, str]] = {}  # unused refresh token -> (role, email)
        self._used_refresh: Dict[str, str] = {}  # used refresh token -> email
        self._logins: Dict[str, str] = {}  # email -> role
        self._keys: Dict[str, Tuple[str, Optional[str]]] = {}  # API key -> (role, email or None) of its owner
        self._revoked_keys: set = set()  # keys revoked when their person or company was deactivated
        self._token_n = 0
        self._request_role = self._role
        self._request_email: Optional[str] = None
        self._fail: Optional[Tuple[int, int]] = None  # (writes left before the failing one, status)
        self._next_failures: List[Dict[str, Any]] = []
        self._down = False
        self._limited: Tuple[int, float] = (0, 0.0)
        self._restricted_keys: set = set()
        self._ops = _op_table()
        self._routes: List[Tuple[str, re.Pattern, Callable]] = []
        self._register()

    # ------------------------------------------------------------------ public surface

    def client(self, role: Optional[str] = None, *, as_user: Optional[str] = None, api_key: Optional[str] = None,
               **client_options: Any) -> Client:
        """A real Client wired to this fake. ``role``: "admin" (an administrator login) or "user" (a
        person's own login); default the role given to FakeAPI. ``as_user`` (with role "user"): the user id
        or email of a person ``seed_customer`` created; the client signs in as them, so the calls, alerts,
        tasks and Insights Hub it sees follow their license and teams. Clients for the same person share
        that login's sessions. ``api_key``: a client that sends this key instead of signing in (for example
        :data:`FAKE_API_KEY`, or :meth:`new_api_key`). The key acts as its login, exactly as that person's
        password login would: the reseller admin by default, or, with ``role="user"`` (and ``as_user``), that
        frontline user, conversation data included. A key client needs ``role="user"`` given here for
        ``as_user``, even when it is the fake's default role. One key belongs to one login (a person may own
        several keys): giving the same key for another login raises InvalidRequestError, so use
        :meth:`new_api_key` for a second one. The fake refuses what the platform refuses to any key.
        Deactivating the key's person or their company revokes the key for good (401), as on the platform;
        reactivating does not bring it back. Other options go to Client, for example
        ``mask_numbers=False``. Waits (retries, connector checks) do not sleep unless you pass ``sleep``."""
        if "transport" in client_options:
            raise InvalidRequestError("FakeAPI.client() wires the fake as the transport: do not pass transport=")
        if role is not None and role not in ROLES and role not in ROLES.values():
            raise InvalidRequestError('role: "admin" or "user"')
        r = ROLES.get(role, role) if role else self._role
        email: Optional[str] = None
        if as_user is not None:
            # A key client must say role="user" itself: the fake's default role does not make a key frontline.
            if r != "frontline_user" or (api_key is not None and role is None):
                raise InvalidRequestError("as_user needs role='user'")
            user = next((u for u in self._users.values() if as_user in (u["id"], u["email"])), None)
            if user is None:
                raise InvalidRequestError("as_user: the user id or email of a person seed_customer created")
            email = user["email"]
        if api_key is not None:
            # Without an explicit role="user" a key client is the reseller admin, whatever the fake's
            # default role, as before frontline keys existed.
            frontline = role is not None and r == "frontline_user"
            owner = ("frontline_user", email) if frontline else ("reseller_admin", None)
            if self._keys.get(api_key, owner) != owner:
                raise InvalidRequestError("This API key already belongs to another login in this fake; "
                                          "use api.new_api_key() for a second one.")
            client_options.setdefault("sleep", lambda s: None)
            key_client = Client(api_key=api_key, transport=httpx.MockTransport(self), **client_options)
            self._keys[api_key] = owner  # only once the client has accepted the key
            return key_client
        if email is None:
            email = f"{'admin' if r == 'reseller_admin' else 'user'}.{len(self._logins) + 1}@example.com"
        self._logins[email] = r
        client_options.setdefault("sleep", lambda s: None)
        quiet = _QUIET_PASSWORD_WARNING.set(True)  # the deprecation warning is for the caller's own clients
        try:
            return Client(email, "fake-password", transport=httpx.MockTransport(self), **client_options)
        finally:
            _QUIET_PASSWORD_WARNING.reset(quiet)

    def new_api_key(self) -> str:
        """A new fictional API key that passes the client's check, different every time. Give it to
        :meth:`client` (``api_key=``) to say whose key it is. One key belongs to one login, as on the
        platform; a person may own several keys."""
        return _fake_key()

    def user_key(self, person: str, *, restricted: bool = False) -> str:
        """A new fictional API key that acts as a person ``seed_customer`` created (their user id or email), as a key
        they created on the API Keys page would. ``restricted``: one with the call and alert permissions only,
        which cannot list locations."""
        user = next((u for u in self._users.values() if person in (u["id"], u["email"])), None)
        if user is None:
            raise InvalidRequestError("user_key: the user id or email of a person seed_customer created")
        key = self.new_api_key()
        self._keys[key] = ("frontline_user", user["email"])
        self._logins[user["email"]] = "frontline_user"
        if restricted:
            self._restricted_keys.add(key)
        return key

    def revoke_key(self, key: str) -> None:
        """From now on this key is refused with 401 API_KEY_INVALID."""
        self._revoked_keys.add(key)

    @property
    def writes(self) -> List[Tuple[str, str]]:
        """Every write request so far as (METHOD, path), oldest first."""
        return self.writes_since(0)

    def writes_since(self, start: int = 0) -> List[Tuple[str, str]]:
        """The writes after ``start`` (an index into :attr:`requests`, e.g. ``len(api.requests)``)."""
        return [(r.method, r.path) for r in self.requests[start:] if r.method != "GET"]

    @property
    def auth_log(self) -> List[Tuple[str, str]]:
        """Every sign-in and renewal request the fake received, whatever answered it, oldest first:
        ("login" | "refresh" | "refresh_reused", email). "refresh_reused" is a renewal that sent a used
        refresh token: every session of that login ended."""
        return list(self._auth_log)

    def count(self, method: str, pattern: str) -> int:
        """How many requests matched ``method`` and the path regex ``pattern`` (without /api/v1)."""
        rx = re.compile("^" + pattern + "$")
        return sum(1 for r in self.requests if r.method == method and rx.fullmatch(r.path))

    def reset_log(self) -> None:
        """Forget the request log and the auth log (state is kept)."""
        self.requests.clear()
        self._auth_log.clear()
        self._calls.clear()
        self._bodies.clear()

    def fail_write(self, nth: int = 1, status: int = 400) -> None:
        """Make the ``nth`` write from now (1 = the next one) fail once with ``status``."""
        if nth < 1:
            raise ValueError("nth: 1 or more")
        self._fail = (nth - 1, status)

    def fail_next(self, status: Optional[int] = None, *, network: Optional[str] = None,
                  sign_in: Optional[str] = None, method: Optional[str] = None, path: Optional[str] = None,
                  retry_after: Optional[float] = None, after_processing: bool = False) -> None:
        """Make the next request that matches ``method`` and the path regex ``path`` (without /api/v1;
        sign-in is "/auth/login", renewal "/auth/refresh") fail once: with HTTP ``status``, or with a
        ``network`` failure: "connect" (never left), "read_timeout" or "write_timeout" (left, no answer),
        or "undecodable" (an answer that cannot be read).

        By default the failure comes **before** the platform acts on the request: nothing changes and a
        renewal's refresh token is still unused. With ``after_processing=True`` the platform has acted
        first (a write is applied, a refresh token is rotated) and the answer is lost, as with a gateway
        error after the server. "connect" is always before.

        ``sign_in``: the next sign-in answers "mfa_required" (MfaRequiredError), "password_expired"
        (PasswordExpiredError) or "invalid_credentials" (AuthError, 401)."""
        if sum(x is not None for x in (status, network, sign_in)) != 1:
            raise ValueError("fail_next: give one of status, network or sign_in")
        if network is not None and network not in NETWORK_FAILURES:
            raise ValueError(f"network: one of {NETWORK_FAILURES}")
        if sign_in is not None:
            if sign_in not in SIGN_IN_OUTCOMES:
                raise ValueError(f"sign_in: one of {SIGN_IN_OUTCOMES}")
            method, path = "POST", "/auth/login"
        self._next_failures.append({"status": status, "network": network, "sign_in": sign_in, "method": method,
                                    "path": re.compile(path) if path else None,
                                    "retry_after": retry_after, "after": bool(after_processing)})

    def network_down(self, down: bool = True) -> None:
        """Every request fails as if there were no network (the client raises NetworkError)."""
        self._down = down

    def rate_limit(self, count: int = 1, retry_after: float = 1) -> None:
        """The next ``count`` requests (sign-in included) answer 429 with ``Retry-After``."""
        self._limited = (count, retry_after)

    def settle_connector(self, connector_or_location: str, outcome: str = "active") -> int:
        """Settle connectors that are waiting ("connecting"): the one with this id, or every waiting one at
        this location. ``outcome``: "active", "connected" or "error". Returns how many were settled."""
        if outcome not in ("active", "connected", "error"):
            raise ValueError('outcome: "active", "connected" or "error"')
        n = 0
        for c in self._connectors.values():
            if connector_or_location in (c["id"], c["location_id"]) and c["status"] == "connecting":
                c["status"] = outcome
                c["_outcome"] = outcome
                if outcome == "error":
                    c["state_reason"] = "invalid_permissions"
                n += 1
        return n

    def expire_access_tokens(self) -> None:
        """Every access token stops working, as when they expire: the next call renews its token."""
        self._access.clear()

    # ------------------------------------------------------------------ plumbing

    def _route(self, method: str, pattern: str):
        def deco(fn):
            self._routes.append((method, re.compile("^/api/v1" + pattern + "$"), fn))
            return fn
        return deco

    def _operation(self, method: str, path: str) -> Optional[str]:
        for m, rx, op_id in self._ops:
            if m == method and rx.fullmatch(path):
                return op_id
        return None

    def _check_strict(self, op_id: Optional[str], request: httpx.Request, path: str, body: Any) -> Optional[httpx.Response]:
        if op_id is None:
            return _error(404, "NOT_FOUND", f"{request.method} {path} is not in the published API")
        op = _spec.operation(op_id)
        unknown = sorted(set(request.url.params.keys()) - set(op["query"]))
        if unknown:
            return _error(400, "VALIDATION_ERROR", f"Unknown query parameter(s): {', '.join(unknown)}")
        for name, value in request.url.params.multi_items():
            problem = _query_problem(op["query"][name], value)
            if problem:
                return _error(400, "VALIDATION_ERROR", f"{name}: {problem}")
        if op["body"] is not None:
            if body is None:
                if op["body"]["required"]:
                    return _error(422, "VALIDATION_ERROR", "A request body is required")
            else:
                schema = _spec._resolve(op["body"]["schema"])
                if not isinstance(body, dict):
                    return _error(422, "VALIDATION_ERROR", "The body must be a JSON object")
                missing = [k for k in (schema.get("required") or []) if k not in body]
                if missing:
                    return _error(422, "VALIDATION_ERROR", f"Missing required field(s): {', '.join(missing)}")
                props = schema.get("properties") or {}
                extra = sorted(set(body) - set(props)) if props else []
                if extra:
                    return _error(422, "VALIDATION_ERROR", f"Unknown field(s): {', '.join(extra)}")
                for name, value in body.items():
                    problem = _value_problem(_spec._resolve(props.get(name, {})), value, items=True)
                    if problem:
                        return _error(422, "VALIDATION_ERROR", f"{name}: {problem}")
        return None

    def _issue(self, role: str, email: str) -> Dict[str, Any]:
        self._token_n += 1
        access, refresh = f"fake-access-{self._token_n}", f"fake-refresh-{self._token_n}"
        self._access[access] = (role, email)
        self._refresh[refresh] = (role, email)
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": 899,
                "user": {"id": new_id(), "role": role}}

    def _end_sessions(self, email: str) -> None:
        for table in (self._access, self._refresh):
            for tok in [t for t, (_, e) in table.items() if e == email]:
                del table[tok]

    def _use_refresh(self, token: Any) -> Optional[Tuple[str, str]]:
        """Use a refresh token once. A second use ends every session of its login."""
        if token in self._refresh:
            owner = self._refresh.pop(token)
            self._used_refresh[token] = owner[1]
            return owner
        if token in self._used_refresh:
            self._end_sessions(self._used_refresh[token])
        return None

    def _take_failure(self, method: str, path: str) -> Optional[Dict[str, Any]]:
        for i, f in enumerate(self._next_failures):
            if (f["method"] is None or f["method"] == method) and (f["path"] is None or f["path"].fullmatch(path)):
                return self._next_failures.pop(i)
        return None

    def _done(self, rec: Optional[FakeRequest], resp: httpx.Response) -> httpx.Response:
        if rec is not None:
            rec.answer = resp.status_code
        return resp

    def _net(self, rec: Optional[FakeRequest], kind: str, request: httpx.Request) -> httpx.Response:
        if rec is not None:
            rec.answer = f"network:{kind}"
        if kind == "undecodable":
            return httpx.Response(200, headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
                                  content=b"this is not gzip")
        exc = {"connect": httpx.ConnectError, "read_timeout": httpx.ReadTimeout,
               "write_timeout": httpx.WriteTimeout}[kind]
        raise exc(f"{kind} (FakeAPI)", request=request)

    def _fail_response(self, rec: Optional[FakeRequest], f: Dict[str, Any], request: httpx.Request) -> httpx.Response:
        if f["network"] is not None:
            return self._net(rec, f["network"], request)
        if f["sign_in"] == "mfa_required":
            return self._done(rec, httpx.Response(200, json={"status": "mfa_required"}))
        if f["sign_in"] == "password_expired":
            body = self._issue(self._role, "expired@example.com")
            return self._done(rec, httpx.Response(200, json=dict(body, password_expired=True)))
        if f["sign_in"] == "invalid_credentials":
            return self._done(rec, _error(401, "UNAUTHORIZED", "Invalid email or password"))
        headers = {"Retry-After": str(f["retry_after"])} if f["retry_after"] is not None else {}
        return self._done(rec, httpx.Response(f["status"], headers=headers, json={"error": {
            "code": "FAKE_FAILURE", "message": "Failed on purpose by FakeAPI.fail_next", "request_id": "req-fake"}}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        full = request.url.path
        path = full[len("/api/v1"):] if full.startswith("/api/v1") else full
        try:
            body = json.loads(request.content) if request.content else None
            bad_json = False
        except ValueError:
            body, bad_json = None, True
        op_id = self._operation(request.method, path)
        auth = path in ("/auth/login", "/auth/refresh")
        rec: Optional[FakeRequest] = None
        if auth:
            who = (body or {}).get("email") if path == "/auth/login" else None
            if path == "/auth/refresh":
                owner = self._refresh.get((body or {}).get("refresh_token"))
                who = owner[1] if owner else self._used_refresh.get((body or {}).get("refresh_token"))
            auth_entry = ["login" if path == "/auth/login" else "refresh", str(who)]
            self._auth_log.append(tuple(auth_entry))  # type: ignore[arg-type]
        elif path != "/auth/logout":
            logged = _masked(body)
            rec = FakeRequest(request.method, path, dict(request.url.params), logged, op_id)
            self.requests.append(rec)
            self._calls.append((request.method, full))
            self._bodies.append((request.method, full, logged))
        if self._down:
            return self._net(rec, "connect", request)
        count, retry_after = self._limited
        if count > 0:
            self._limited = (count - 1, retry_after)
            return self._done(rec, httpx.Response(429, headers={"Retry-After": str(retry_after)},
                                                  json={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}}))
        failure = self._take_failure(request.method, path)
        if failure is not None and failure["network"] == "connect":
            return self._net(rec, "connect", request)  # never left: nothing happens on the server
        if bad_json:
            return self._done(rec, _error(400, "VALIDATION_ERROR", "The body is not JSON"))
        presented = (request.headers.get("Authorization") or "")[len("Bearer "):]
        with_key = presented.startswith("icl_")
        if with_key:
            if not is_api_key(presented) or presented == FAKE_REVOKED_API_KEY or presented in self._revoked_keys:
                return self._done(rec, httpx.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                                                      json={"error": {"code": "API_KEY_INVALID",
                                                                      "message": "The API key cannot be used.",
                                                                      "request_id": "req-fake"}}))
            if any((m is None or m == request.method) and rx.fullmatch(path) for m, rx in KEY_REFUSED) or (
                    request.method == "PATCH" and re.fullmatch(r"/companies/[^/]+", path)
                    and isinstance(body, dict) and "mfa_enforced" in body):
                return self._done(rec, _error(403, "API_KEY_NOT_ALLOWED", "API keys cannot be used for this request."))
        if self._strict:
            refused = self._check_strict(op_id, request, path, body)
            if refused is not None:
                return self._done(rec, refused)
        elif op_id is None:
            return self._done(rec, _error(501, "NOT_IMPLEMENTED", f"{request.method} {path} is not served by this fake"))
        if failure is not None and not failure["after"]:
            return self._fail_response(rec, failure, request)  # nothing happens on the server
        if path == "/auth/login":
            email = str((body or {}).get("email"))
            return httpx.Response(200, json=self._issue(self._logins.get(email, self._role), email))
        if path == "/auth/refresh":
            token = (body or {}).get("refresh_token")
            reused = token in self._used_refresh
            owner = self._use_refresh(token)
            if reused:  # a used refresh token sent again: every session of that login has ended
                self._auth_log[-1] = ("refresh_reused", self._used_refresh[token])
            issued = self._issue(*owner) if owner is not None else None
            if failure is not None:
                return self._fail_response(None, failure, request)  # after processing: the token is used already
            if issued is None:
                return _error(401, "UNAUTHORIZED", "Invalid refresh token")
            return httpx.Response(200, json=issued)
        if path == "/auth/logout":
            return httpx.Response(204)
        token = (request.headers.get("Authorization") or "").replace("Bearer ", "")
        if with_key:  # the key acts as its owner; a key no client() was given acts as the reseller admin
            self._request_role, self._request_email = self._keys.get(presented, ("reseller_admin", None))
            if presented in self._restricted_keys and re.fullmatch(r"/locations(/.*)?", path):
                return self._done(rec, _error(403, "FORBIDDEN", "This key does not hold the permission."))
        elif token not in self._access:
            return self._done(rec, _error(401, "UNAUTHORIZED", "The access token is not valid"))
        else:
            self._request_role, self._request_email = self._access[token]
        if request.method != "GET" and self._fail is not None:
            left, status = self._fail
            if left == 0:
                self._fail = None
                return self._done(rec, _error(status, "FAKE_FAILURE", "Failed on purpose by FakeAPI.fail_write"))
            self._fail = (left - 1, status)
        for method, rx, fn in self._routes:
            m = rx.fullmatch(full)
            if m and method == request.method:
                try:
                    out = fn(request, body, *m.groups())
                except KeyError:
                    return self._done(rec, _error(404, "NOT_FOUND", "Not found"))
                if failure is not None:  # after processing: applied, but the answer is lost
                    return self._fail_response(rec, failure, request)
                if isinstance(out, httpx.Response):
                    return self._done(rec, out)
                status, payload = out
                return self._done(rec, httpx.Response(status, json=payload) if payload is not None
                                  else httpx.Response(status))
        return self._done(rec, _error(501, "NOT_IMPLEMENTED",
                                      f"{op_id or path} is published but this fake does not serve it yet"))

    # ------------------------------------------------------------------ seed data (fictional)

    def seed_customer(self, *, teams: int = 1, people: bool = True) -> SeededCustomer:
        """Build "Riverbend Auto Group" through the account layer: ``teams`` teams with connectors, the
        Management location, groups and the Low Sentiment alert (the phrase alerts stay pending: the
        fake holds no phrase lists). With ``people``, two Base Users per team and one Base Manager on
        every team. The request log is cleared afterwards."""
        from ..accounts import ConnectorSpec, CustomerSpec, PersonSpec, TeamSpec
        outcome, self.connector_outcome = self.connector_outcome, "active"
        try:
            acc = self.client(role="admin").accounts

            def team_spec(i: int) -> Any:
                name = "Riverbend - Main" if i == 0 else f"Riverbend - Team {i + 1}"
                return TeamSpec(name=name, street=f"{100 + i} River Rd", city="Springfield", state="IL",
                                country="US", zipcode="62701", vertical="service-providers")

            def conn(i: int) -> Any:
                return ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", f"riverbend{i + 1}.example.com",
                                                "example-key")
            with warnings.catch_warnings():  # mfa_off's deprecation is for the caller's own specs
                warnings.simplefilter("ignore", DeprecationWarning)
                cust = acc.create_customer(CustomerSpec(
                    company_name="Riverbend Auto Group",
                    admin=PersonSpec("pat.lee@example.com", "Pat", "Lee", phone_number="+15555550100"),
                    team=team_spec(0), connector=conn(0), mfa_off=True))
            for i in range(1, teams):
                acc.add_team(cust, team_spec(i), conn(i))
            seeded = SeededCustomer(customer=cust)
            if people:
                for i, t in enumerate(cust.teams):
                    for j in (1, 2):
                        email = f"base.user{i + 1}{j}@example.com"
                        line = f"2{i + 1:02d}{j}"
                        m = acc.add_base_user(cust, PersonSpec(email, "Base", f"User {i + 1}{j}"), team=t,
                                              line=line, invite=False)
                        seeded.base_users[email] = m.user_id
                        seeded.people.append(SeededPerson(m.user_id, email, "base_user", [t.location_id], [line]))
                mgr = acc.add_base_manager(cust, PersonSpec("dana.cho@example.com", "Dana", "Cho"),
                                           teams=list(cust.teams), line="2001", invite=False)
                seeded.managers["dana.cho@example.com"] = mgr.user_id
                seeded.people.append(SeededPerson(mgr.user_id, "dana.cho@example.com", "base_manager",
                                                  [t.location_id for t in cust.teams], ["2001"]))
            self._visible_locations = [self._visible_row(t.location_id)
                                      for t in ([cust.management] if cust.management else []) + cust.teams]
        finally:
            self.connector_outcome = outcome
        self.reset_log()
        return seeded

    def seed_calls(self, n: int = 3, *, location_id: Optional[str] = None, day: Optional[Any] = None,
                   alerts: bool = True, tasks: bool = True, recording: bool = False, topics: bool = False) -> List[str]:
        """Add ``n`` fictional calls (today, or on ``day``) for user logins to read, each with a detail
        record, an open task and, for every other call, an "Upset Customer" alert. Callers use 555-01xx
        numbers; each call reaches a seeded Base User's line at that location in turn (so a person signed in
        with ``as_user`` sees their own). ``recording``: each call has a recording link (an example.com
        https address that expires in two hours). ``topics``: topic volumes and rising topics for
        ``topics()`` and the Insights Hub dashboard. Returns the call ids, newest first."""
        names = ["Morgan Diaz", "Riley Park", "Avery Lane", "Jamie Fox", "Quinn Hale"]
        lid = location_id or (self._visible_locations[-1]["id"] if self._visible_locations else new_id())
        if not self._visible_locations:
            self._visible_locations = [{"id": lid, "location_name": "Riverbend - Main"}]
        if day is None:
            base = datetime.now(timezone.utc) - timedelta(minutes=5)
        else:
            base = datetime.combine(day, dtime(12, 0)).astimezone().astimezone(timezone.utc)
        lines = [n for u in self._users.values() if lid in u["_locations"]
                 for m in self._mappings.get(u["id"], []) for n in m["monitored_numbers"]
                 if self._connectors.get(m["connector_id"], {}).get("location_id") == lid
                 and "after-call-copilot" in (at := self._users[u["id"]]["_products"].get(lid, set()))
                 and "insights-hub" not in at] or ["2101"]  # Base Users' lines
        expires = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ids: List[str] = []
        new_calls: List[Dict[str, Any]] = []
        new_tasks: List[Dict[str, Any]] = []
        new_alerts: List[Dict[str, Any]] = []
        for i in range(n):
            cid = new_id()
            when = (base - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            row = {"id": cid, "call_date": when, "call_type": "inbound", "status": "completed", "duration": 120 + i,
                   "caller_name": names[i % len(names)], "caller_number": f"+1555555{100 + i % 100:04d}",
                   "callee_name": "Riverbend front desk", "callee_number": lines[i % len(lines)], "location_id": lid,
                   "summary": "The caller asked about a service appointment.", "sentiment": "neutral",
                   "sentiment_score": 0, "task_count": 1 if tasks else 0}
            new_calls.append(row)
            detail = dict(row, analysis={"summary": {"text": row["summary"], "key_points": ["Asked about an appointment"],
                                                     "action_items": ["Call back"]},
                                         "sentiment": {"overall": "neutral"}, "topics": [{"name": "Service"}]},
                          tasks=[{"id": new_id(), "title": "Call back", "status": "pending", "due_date": None}] if tasks else [])
            if recording:
                detail["vcon"] = {"recording_url": f"https://media.example.com/recordings/{cid}.wav?sig=example",
                                  "recording_url_expires_at": expires, "recording_mime_type": "audio/wav"}
            self._call_details[cid] = detail
            if tasks:
                new_tasks.append({"id": new_id(), "title": "Call back", "status": "pending", "due_date": None,
                                          "call_id": cid, "location_id": lid})
            if alerts and i % 2 == 0:
                new_alerts.append({"id": new_id(), "call_id": cid, "call_date": when,
                                           "caller_name": row["caller_name"], "caller_number": row["caller_number"],
                                           "callee_name": row["callee_name"], "callee_number": row["callee_number"],
                                           "summary": row["summary"], "sentiment": "negative", "sentiment_score": -30,
                                           "keywords": ["Upset Customer"], "topics": []})
            ids.append(cid)
        self._call_rows[:0] = new_calls  # newest first, as the API lists them
        if topics:
            self._insights = {
                "stats": {"total_calls": len(self._call_rows), "answered_calls": len(self._call_rows), "unanswered_calls": 0},
                "topic_call_volumes": [{"name": "Service", "slug": "service", "call_count": n},
                                       {"name": "Billing", "slug": "billing", "call_count": max(1, n // 2)}],
                "trending_topics": [{"name": "Service", "slug": "service", "call_count": n, "previous_call_count": 1,
                                     "percentage_change": 100, "trend_data": []},
                                    {"name": "Hours", "slug": "hours", "call_count": 1, "previous_call_count": 2,
                                     "percentage_change": -50, "trend_data": []}]}
        self._task_rows[:0] = new_tasks
        self._alert_rows[:0] = new_alerts
        return ids

    # ------------------------------------------------------------------ state readers (for assertions)

    def _visible_row(self, lid: str) -> Dict[str, Any]:
        """A location as a user login lists it: id, name and the industry (vertical) it is set up in."""
        loc = self._locations[lid]
        row = {"id": lid, "location_name": loc["location_name"]}
        vid = loc.get("vertical_id")
        if vid:
            row["vertical_id"] = vid
            name = loc.get("vertical_name") or VERTICAL_NAMES.get(vid)
            if name:
                row["vertical_name"] = name
        return row

    def _location_users(self, lid: str) -> List[Dict[str, Any]]:
        return [u for u in self._users.values() if lid in u["_locations"]]

    def _tick(self) -> str:
        self._clock += 1
        return f"2026-11-01T00:00:{self._clock:02d}Z"

    def products(self, uid: str, lid: str) -> set:
        """The products a user has at a location."""
        return self._users[uid]["_products"].setdefault(lid, set())

    def numbers(self, uid: str, connector_id: Optional[str] = None) -> List[str]:
        """The numbers mapped to a user (on one connector, or on all)."""
        return [n for m in self._mappings.get(uid, []) if connector_id in (None, m["connector_id"])
                for n in m["monitored_numbers"]]

    def fa_numbers(self, lid: str) -> List[str]:
        """The lines First Alert watches at a location."""
        return [n for m in self._fa_config.get(lid, {}).get("connector_mappings", []) for n in m["monitored_numbers"]]

    def ih_numbers(self, lid: str) -> List[str]:
        """The lines Insights Hub covers at a location."""
        return [n for m in self._ih_setup.get(lid, {}).get("connector_mappings", []) for n in m["monitored_numbers"]]

    def group_members(self, lid: str, name: str) -> List[str]:
        """The user ids in the named group at a location."""
        return next((g["members"] for g in self._groups.values() if g["location_id"] == lid and g["group_name"] == name), [])

    # ------------------------------------------------------------------ routes
    def _register(self) -> None:  # noqa: C901 - a fake server is a long switch
        api = self

        @self._route("GET", r"/me")
        def me(req, body):
            role = api._request_role
            viewer = api._viewer()
            if viewer is not None:
                return 200, {"data": {"id": viewer["id"], "role": role, "email": viewer["email"],
                                      "first_name": viewer.get("first_name"), "last_name": viewer.get("last_name"),
                                      "company_id": viewer["company_id"], "location_ids": list(viewer["_locations"]),
                                      "enabled_products": sorted(set().union(*viewer["_products"].values()))
                                      if viewer["_products"] else [], "user_type": "company_user"}}
            return 200, {"data": dict({"id": new_id(), "role": role,
                                       "reseller_id": RESELLER if role != "frontline_user" else None,
                                       "user_type": "reseller_user" if role != "frontline_user" else "company_user",
                                       "unexpected_field": "redacted"}, **api._me_extra)}

        @self._route("GET", r"/connector-types")
        def connector_types(req, body):
            return 200, {"data": CONNECTOR_TYPES}

        @self._route("GET", r"/verticals")
        def verticals(req, body):
            return 200, {"data": [{"id": VERTICAL, "key": "service-providers", "name": VERTICAL_NAMES[VERTICAL]}]}

        # companies
        @self._route("GET", r"/resellers/([^/]+)/companies")
        def list_companies(req, body, rid):
            q = req.url.params.get("search", "")
            rows = [c for c in api._companies.values() if c["company_name"].lower().startswith(q.lower())]
            return 200, {"data": [{"type": "company", "attributes": c} for c in rows], "has_more": False,
                         "next_cursor": None, "total_count": len(rows)}

        @self._route("POST", r"/resellers/([^/]+)/companies")
        def create_company(req, body, rid):
            cid = new_id()
            c = dict(body, id=cid, reseller_id=rid, is_active=True, mfa_enforced=True)
            api._companies[cid] = c
            return 201, {"data": {"type": "company", "attributes": c},
                         "invited_user": {"id": new_id(), "email": body["primary_admin_contact_email"]}}

        @self._route("GET", r"/companies/([^/]+)")
        def get_company(req, body, cid):
            return (200, res("company", api._companies[cid])) if cid in api._companies else (404, {"error": {}})

        @self._route("PATCH", r"/companies/([^/]+)")
        def patch_company(req, body, cid):
            api._companies[cid].update(body)
            return 200, res("company", api._companies[cid])

        @self._route("POST", r"/companies/([^/]+)/deactivate")
        def deact_company(req, body, cid):
            if not api._companies[cid]["is_active"]:
                return 409, {"error": {"code": "CONFLICT", "message": "Company is already inactive"}}
            api._companies[cid]["is_active"] = False
            api._revoke_keys({u["email"] for u in api._users.values() if u["company_id"] == cid})
            return 200, res("company", api._companies[cid])

        @self._route("GET", r"/locations/([^/]+)/after-call/automation")
        def get_hook(req, body, lid):
            return 200, {"data": api._after_call_hooks.get(lid)}

        @self._route("PUT", r"/locations/([^/]+)/after-call/automation")
        def put_hook(req, body, lid):
            api._after_call_hooks[lid] = {"webhook_url": body["webhook_url"], "enabled": body.get("enabled", True)}
            return 200, {"data": api._after_call_hooks[lid]}

        @self._route("POST", r"/companies/([^/]+)/reactivate")
        def react_company(req, body, cid):
            api._companies[cid]["is_active"] = True
            return 200, res("company", api._companies[cid])

        @self._route("POST", r"/companies/([^/]+)/domains")
        def claim(req, body, cid):
            d = {"id": "dom-1", "domain": body["domain"], "status": "pending",
                 "verification": {"type": "TXT", "name": "_ic-verify." + body["domain"], "value": "abc"}}
            api._domains.setdefault(cid, []).append(d)
            return 201, {"data": d}

        @self._route("GET", r"/companies/([^/]+)/domains")
        def list_domains(req, body, cid):
            return 200, {"data": api._domains.get(cid, [])}

        # locations
        @self._route("GET", r"/companies/([^/]+)/locations")
        def list_locations(req, body, cid):
            q = req.url.params.get("search", "")
            rows = [x for x in api._locations.values() if x["company_id"] == cid and q.lower() in x["location_name"].lower()]
            return 200, page(rows, "location")

        @self._route("POST", r"/companies/([^/]+)/locations")
        def create_location(req, body, cid):
            lid = new_id()
            api._locations[lid] = dict(body, id=lid, company_id=cid, is_active=True, created_at=api._tick())
            return 201, res("location", api._locations[lid])

        @self._route("GET", r"/companies/([^/]+)/locations/([^/]+)")
        def get_location(req, body, cid, lid):
            return 200, res("location", api._locations[lid])

        @self._route("PATCH", r"/companies/([^/]+)/locations/([^/]+)")
        def patch_location(req, body, cid, lid):
            api._locations[lid].update(body)
            return 200, res("location", api._locations[lid])

        # groups
        @self._route("GET", r"/locations/([^/]+)/user-groups")
        def list_groups(req, body, lid):
            q = req.url.params.get("search", "")
            rows = [{k: v for k, v in g.items() if k != "members"} for g in api._groups.values()
                    if g["location_id"] == lid and q.lower() in g["group_name"].lower()]
            return 200, page(rows, "user_group")

        @self._route("POST", r"/locations/([^/]+)/user-groups")
        def create_group(req, body, lid):
            gid = new_id()
            api._groups[gid] = {"id": gid, "location_id": lid, "group_name": body["group_name"], "members": []}
            return 201, res("user_group", api._groups[gid])

        @self._route("GET", r"/locations/([^/]+)/user-groups/([^/]+)")
        def get_group(req, body, lid, gid):
            g = api._groups[gid]
            return 200, res("user_group", dict(g, members=[{"id": m} for m in g["members"]]))

        @self._route("GET", r"/locations/([^/]+)/users/([^/]+)/group-membership")
        def get_membership(req, body, lid, uid):
            return 200, {"data": [{"id": g["id"], "name": g["group_name"], "is_member": uid in g["members"]}
                                  for g in api._groups.values() if g["location_id"] == lid]}

        @self._route("PUT", r"/locations/([^/]+)/users/([^/]+)/group-membership")
        def put_membership(req, body, lid, uid):
            for g in api._groups.values():
                if g["location_id"] != lid:
                    continue
                if g["id"] in body["group_ids"] and uid not in g["members"]:
                    g["members"].append(uid)
                if g["id"] not in body["group_ids"] and uid in g["members"]:
                    g["members"].remove(uid)
            return get_membership(req, None, lid, uid)

        # rules
        @self._route("GET", r"/locations/([^/]+)/first-alert/rules")
        def list_rules(req, body, lid):
            rows = [{k: v for k, v in r.items() if k != "triggers"} for r in api._rules.values() if r["location_id"] == lid]
            return 200, page(rows, "first_alert_rule")

        @self._route("POST", r"/locations/([^/]+)/first-alert/rules")
        def create_rule(req, body, lid):
            rid = new_id()
            r = dict(body, id=rid, location_id=lid, groups=[{"id": g} for g in body.get("group_ids", [])])
            r.pop("group_ids", None)
            api._rules[rid] = r
            return 201, res("first_alert_rule", r)

        @self._route("GET", r"/locations/([^/]+)/first-alert/rules/([^/]+)")
        def get_rule(req, body, lid, rid):
            return 200, res("first_alert_rule", api._rules[rid])

        @self._route("PATCH", r"/locations/([^/]+)/first-alert/rules/([^/]+)")
        def patch_rule(req, body, lid, rid):
            body = dict(body)
            if "group_ids" in body:
                api._rules[rid]["groups"] = [{"id": g} for g in body.pop("group_ids")]
            api._rules[rid].update(body)
            return 200, res("first_alert_rule", api._rules[rid])

        # connectors
        @self._route("GET", r"/locations/([^/]+)/connectors")
        def list_conns(req, body, lid):
            rows = [{k: v for k, v in c.items() if k != "config"} for c in api._connectors.values() if c["location_id"] == lid]
            return 200, page(rows)

        @self._route("POST", r"/locations/([^/]+)/connectors")
        def create_conn(req, body, lid):
            cid = new_id()
            api._secrets_sent.append(dict(body["config"]))
            public = {k: v for k, v in body["config"].items() if not any(w in k.lower() for w in SECRET_WORDS)}
            api._connectors[cid] = {"id": cid, "location_id": lid, "name": body["name"], "type": body["type"],
                                   "status": "connecting", "_polls": 0, "_outcome": api.connector_outcome,
                                   "config": dict(public, unexpected_field="redacted")}
            return 202, {"data": api._connectors[cid]}

        @self._route("GET", r"/locations/([^/]+)/connectors/([^/]+)")
        def get_conn(req, body, lid, cid):
            c = api._connectors[cid]
            c["_polls"] += 1
            outcome = c.get("_outcome", api.connector_outcome)  # fixed when the connector was created
            if c["status"] == "connecting" and c["_polls"] >= 2 and outcome not in ("stuck", "connecting"):
                c["status"] = outcome
                if c["status"] == "error":
                    c["state_reason"] = "invalid_permissions"
                    c["status_message"] = "The key was refused."
            if c["status"] == "deactivating":
                c["status"] = "inactive"
            return 200, {"data": c}

        @self._route("PATCH", r"/locations/([^/]+)/connectors/([^/]+)")
        def patch_conn(req, body, lid, cid):
            c = api._connectors[cid]
            if "name" in body:
                c["name"] = body["name"]
            if "config" in body:
                api._secrets_sent.append(dict(body["config"]))
                c["config"].update({k: v for k, v in body["config"].items()
                                    if not any(w in k.lower() for w in SECRET_WORDS)})
                c["_key"] = body["config"].get("api_key")
            return 200, {"data": c}

        @self._route("POST", r"/locations/([^/]+)/connectors/([^/]+)/deactivate")
        def deact_conn(req, body, lid, cid):
            api._connectors[cid]["status"] = "deactivating"
            return 202, {"data": api._connectors[cid]}

        @self._route("POST", r"/locations/([^/]+)/connectors/([^/]+)/reactivate")
        def react_conn(req, body, lid, cid):
            api._connectors[cid].update(status="connecting", _polls=0, _outcome=api.connector_outcome)  # a new attempt
            return 202, {"data": api._connectors[cid]}

        # Insights Hub
        @self._route("GET", r"/locations/([^/]+)/insights-hub/setup")
        def get_ih(req, body, lid):
            s = api._ih_setup.get(lid, {"connector_mappings": [], "group_access": []})
            return 200, {"data": {"type": "insights_hub_setup", "attributes": s}}

        @self._route("POST", r"/locations/([^/]+)/insights-hub/setup")
        def post_ih(req, body, lid):
            api._ih_setup[lid] = {"connector_mappings": body["connector_mappings"], "group_access": body["group_access"]}
            return 201, {"data": {"type": "insights_hub_setup", "attributes": api._ih_setup[lid]}}

        @self._route("PATCH", r"/locations/([^/]+)/insights-hub/setup")
        def patch_ih(req, body, lid):
            s = api._ih_setup.setdefault(lid, {"connector_mappings": [], "group_access": []})
            s.update(body)
            return 200, {"data": {"type": "insights_hub_setup", "attributes": s}}

        @self._route("GET", r"/locations/([^/]+)/insights-hub/config")
        def get_ihc(req, body, lid):
            return 200, {"data": {"type": "insights_hub_config",
                                  "attributes": {"monitor_all_numbers": api._ih_config.get(lid, False)}}}

        @self._route("PATCH", r"/locations/([^/]+)/insights-hub/config")
        def patch_ihc(req, body, lid):
            api._ih_config[lid] = body["monitor_all_numbers"]
            return get_ihc(req, None, lid)

        # First Alert config
        @self._route("GET", r"/locations/([^/]+)/first-alert/config")
        def get_fa(req, body, lid):
            return 200, {"data": api._fa_config.get(lid, {"webhook_url": None, "connector_mappings": []})}

        @self._route("PUT", r"/locations/([^/]+)/first-alert/config")
        def put_fa(req, body, lid):
            api._fa_config[lid] = {"webhook_url": body.get("webhook_url"),
                                  "connector_mappings": [dict(m, id=new_id()) for m in body["connector_mappings"]]}
            return get_fa(req, None, lid)

        # users
        @self._route("GET", r"/companies/([^/]+)/users")
        def list_users(req, body, cid):
            q = (req.url.params.get("search") or "").lower()
            lid = req.url.params.get("location_id")
            rows = [api._user_attrs(u) for u in api._users.values() if u["company_id"] == cid and q in u["email"].lower()
                    and (not lid or lid in u["_locations"])]
            return 200, page(rows, "company_user")

        @self._route("POST", r"/companies/([^/]+)/users")
        def create_user(req, body, cid):
            if not req.headers.get("Idempotency-Key"):
                return 400, {"error": {"code": "VALIDATION_ERROR", "message": "Idempotency-Key header is required"}}
            if any(u["email"].lower() == body["email"].lower() for u in api._users.values()):
                return 409, {"error": {"code": "CONFLICT", "message": "A user with this email already exists"}}
            uid = new_id()
            api._users[uid] = {"id": uid, "company_id": cid, "email": body["email"], "role": body["role"],
                               "first_name": body.get("first_name"), "last_name": body.get("last_name"),
                              "status": "invited", "_locations": list(body.get("location_ids", [])), "_products": {},
                              "invited_at": None}
            if body.get("send_invitation"):
                api._invitations.append(uid)
                api._users[uid]["invited_at"] = api._tick()
            return 201, {"data": {"type": "company_user", "attributes": api._user_attrs(api._users[uid])},
                         "meta": {"invitation_link": "https://app.example.com/accept?token=SECRET"}}

        @self._route("GET", r"/companies/([^/]+)/users/([^/]+)")
        def get_user(req, body, cid, uid):
            return 200, {"data": {"type": "company_user", "attributes": api._user_attrs(api._users[uid])}}

        @self._route("PATCH", r"/companies/([^/]+)/users/([^/]+)")
        def patch_user(req, body, cid, uid):
            if "location_ids" in body:
                api._users[uid]["_locations"] = list(body["location_ids"])
            if "department" in body:
                api._users[uid]["department"] = body["department"]
            return get_user(req, None, cid, uid)

        @self._route("POST", r"/companies/([^/]+)/users/([^/]+)/deactivate")
        def deact_user(req, body, cid, uid):
            if api._users[uid]["status"] == "deactivated":
                return 409, {"error": {"code": "CONFLICT", "message": "User is already deactivated"}}
            api._users[uid]["status"] = "deactivated"
            api._revoke_keys({api._users[uid]["email"]})
            return get_user(req, None, cid, uid)

        @self._route("POST", r"/companies/([^/]+)/users/([^/]+)/resend-invitation")
        def resend(req, body, cid, uid):
            if api._users[uid]["status"] != "invited":
                return 409, {"error": {"code": "CONFLICT", "message": "User does not have a pending invitation"}}
            api._invitations.append(uid)
            api._users[uid]["invited_at"] = api._tick()
            return 202, {"data": {"type": "invitation_resend", "attributes": {"user_id": uid,
                                                                             "email": api._users[uid]["email"]}}}

        @self._route("POST", r"/companies/([^/]+)/users/([^/]+)/reactivate")
        def react_user(req, body, cid, uid):
            api._users[uid]["status"] = "active"
            return get_user(req, None, cid, uid)

        @self._route("GET", r"/companies/([^/]+)/users/([^/]+)/connector-mappings")
        def get_maps(req, body, cid, uid):
            return 200, {"data": api._mappings.get(uid, [])}

        @self._route("PUT", r"/companies/([^/]+)/users/([^/]+)/connector-mappings")
        def put_maps(req, body, cid, uid):
            for m in body["mappings"]:
                if api._connectors.get(m["connector_id"], {}).get("status") not in ("active", "connected"):
                    return 422, {"error": {"code": "VALIDATION_ERROR", "message": "connector not found or inactive"}}
            for m in body["mappings"]:  # one extension, one location
                lid = api._connectors[m["connector_id"]]["location_id"]
                for other, maps in api._mappings.items():
                    if other == uid:
                        continue
                    for om in maps:
                        olid = api._connectors.get(om["connector_id"], {}).get("location_id")
                        clash = set(om["monitored_numbers"]) & set(m["monitored_numbers"])
                        if olid != lid and clash:
                            return 409, {"error": {"code": "CONFLICT",
                                                   "message": f"Extension {sorted(clash)[0]} is monitored at another location"}}
            api._mappings[uid] = body["mappings"]
            return 200, {"data": body["mappings"]}

        @self._route("GET", r"/locations/([^/]+)/users")
        def list_loc_users(req, body, lid):
            return 200, page([api._loc_user(u, lid) for u in api._location_users(lid)], "location_user")

        @self._route("GET", r"/locations/([^/]+)/users/([^/]+)")
        def get_loc_user(req, body, lid, uid):
            return 200, {"data": {"type": "location_user", "attributes": api._loc_user(api._users[uid], lid)}}

        @self._route("POST", r"/locations/([^/]+)/users/([^/]+)/products/([^/]+)/enable")
        def enable(req, body, lid, uid, key):
            api.products(uid, lid).add(key)
            return 200, {"data": {"product_key": key, "enabled": True}}

        @self._route("POST", r"/locations/([^/]+)/users/([^/]+)/products/([^/]+)/disable")
        def disable(req, body, lid, uid, key):
            api.products(uid, lid).discard(key)
            return 200, {"data": {"product_key": key, "enabled": False}}

        @self._route("PUT", r"/locations/([^/]+)/users/([^/]+)/first-alert/email-preferences")
        def email_prefs(req, body, lid, uid):
            api._email_prefs[(lid, uid)] = body
            return 200, {"emailNotifications": {"masterEnabled": body["masterEnabled"], "alerts": []}}

        @self._route("GET", r"/locations/([^/]+)/users/([^/]+)/first-alert/notification-preferences")
        def get_prefs(req, body, lid, uid):
            master = api._email_prefs.get((lid, uid), {"masterEnabled": True})["masterEnabled"]
            alerts = [{"alertId": r["id"], "alertName": r["name"], "emailEnabled": master}
                      for r in api._rules.values() if r["location_id"] == lid]
            return 200, {"emailNotifications": {"masterEnabled": master, "alerts": alerts},
                         "digest": {"enabled": False}, "webhook": {"url": None}}

        # conversation data (frontline)
        @self._route("GET", r"/locations")
        def visible_locations(req, body):
            viewer = api._viewer()
            if viewer is not None:
                return 200, page([api._visible_row(lid) for lid in viewer["_locations"] if lid in api._locations],
                                 "location")
            return 200, page(api._visible_locations, "location")

        @self._route("GET", r"/calls")
        def list_calls(req, body):
            if api._request_role != "frontline_user":  # administrator logins get empty lists, as on the API
                return api._paged(req, [], "calls", {"total_calls": 0, "missed_calls": 0})
            lid = req.url.params.get("location_id")
            q = req.url.params.get("search")
            rows = [r for r in api._call_rows if api._in_scope(r) and (not lid or r.get("location_id") in lid.split(","))
                    and (not q or q in (r.get("caller_number") or "") + (r.get("summary") or ""))
                    and _in_window(req, r.get("call_date"), api.filter_dates)
                    and _matches(req, "status", r) and _matches(req, "sentiment", r)]
            if api.filter_dates:  # newest first, as the API lists them
                rows.sort(key=lambda r: _when(r.get("call_date")) or datetime.min.replace(tzinfo=timezone.utc),
                          reverse=True)
            return api._paged(req, rows, "calls", {"total_calls": len(rows), "missed_calls": 0})

        @self._route("GET", r"/calls/([^/]+)")
        def get_call(req, body, cid):
            if cid not in api._call_details or not api._in_scope(api._call_details[cid]):
                return 404, {"error": {"code": "NOT_FOUND", "message": "not found"}}
            return 200, {"data": api._call_details[cid]}

        @self._route("GET", r"/calls/([^/]+)/transcript")
        def get_transcript(req, body, cid):
            return 200, {"data": {"transcript": [{"time": 0.0, "speaker": "Speaker 1", "name": "Sam", "text": "Hello"}]}}

        @self._route("GET", r"/alerts")
        def list_alerts(req, body):
            if api._request_role != "frontline_user":
                return api._paged(req, [], "alerts", {"total": 0})
            # as published: caller or callee name or number, summary text, or an exact lowercase alert id
            q = (req.url.params.get("search") or "").lower()
            fields = ("caller_name", "caller_number", "callee_name", "callee_number", "summary")
            lid = req.url.params.get("location_id")
            rows = [a for a in api._alert_rows if api._alert_in_scope(a) and (not q or a["id"] == q
                    or any(q in str(a.get(f) or "").lower() for f in fields))
                    and _in_window(req, a.get("call_date"), api.filter_dates)
                    and (not lid or api._call_details.get(a.get("call_id"), {}).get("location_id") in lid.split(","))]
            if api.filter_dates:
                rows.sort(key=lambda r: _when(r.get("call_date")) or datetime.min.replace(tzinfo=timezone.utc),
                          reverse=True)
            return api._paged(req, rows, "alerts", {"total": len(rows)})

        @self._route("GET", r"/tasks")
        def list_tasks(req, body):
            if api._request_role != "frontline_user":
                return 200, {"data": [], "meta": {"has_more": False, "next_cursor": None}}
            st = req.url.params.get("status")
            rows = [t for t in api._task_rows if (st != "open" or t["status"] in ("pending", "in_progress", "overdue"))
                    and api._in_scope(api._call_details.get(t.get("call_id"), {"location_id": t.get("location_id")}))]
            return 200, {"data": rows, "meta": {"has_more": False, "next_cursor": None}}

        @self._route("GET", r"/insights/dashboard")
        def insights(req, body):
            viewer = api._viewer()
            if viewer is not None and not any("insights-hub" in p for p in viewer["_products"].values()):
                return 403, {"error": {"code": "FORBIDDEN", "message": "Insights Hub access is needed"}}
            if api._insights or not api.filter_dates:
                return 200, {"data": api._insights}
            return 200, {"data": api._insights_from_calls(req)}

    def _insights_from_calls(self, req: httpx.Request) -> Dict[str, Any]:
        """Topic volumes counted from the calls in the window (and teams) the dashboard was asked for: each call
        counts once per topic in its detail record. Used when no fixed dashboard was seeded."""
        lid = req.url.params.get("location_id")
        start, end = req.url.params.get("start"), req.url.params.get("end")
        rows = [d for d in self._call_details.values() if self._in_scope(d)
                and (not lid or d.get("location_id") in lid.split(","))
                and _between(d.get("call_date"), start, end)]
        counts: Dict[str, int] = {}
        for d in rows:
            for t in {t.get("name") for t in ((d.get("analysis") or {}).get("topics") or []) if isinstance(t, dict)}:
                if t:
                    counts[t] = counts.get(t, 0) + 1
        return {"stats": {"total_calls": len(rows), "answered_calls": len(rows), "unanswered_calls": 0},
                "topic_call_volumes": [{"name": k, "slug": k.lower().replace(" ", "-"), "call_count": v}
                                       for k, v in sorted(counts.items())],
                "trending_topics": []}

    def _revoke_keys(self, emails: set) -> None:
        """Revoke, for good, every key that belongs to one of these people, as the platform does when a
        person (owner_deactivated) or their company (company_deactivated) is deactivated. Reactivating
        does not bring the keys back."""
        self._revoked_keys.update(k for k, (_, email) in self._keys.items() if email is not None and email in emails)

    def _viewer(self) -> Optional[Dict[str, Any]]:
        """The seeded person this request signed in as (client(as_user=...)), or None for a generic login."""
        if self._request_role != "frontline_user" or not self._request_email:
            return None
        return next((u for u in self._users.values() if u["email"] == self._request_email), None)

    def _alert_locations(self, viewer: Dict[str, Any]) -> set:
        """Locations where the person is in an alert group (a manager of that team)."""
        names = ("Customer Threats", "Upset Customers", "Low Sentiment Calls")
        return {g["location_id"] for g in self._groups.values() if g["group_name"] in names and viewer["id"] in g["members"]}

    def _in_scope(self, row: Mapping[str, Any]) -> bool:
        """What the platform shows a person: a manager their teams' calls, a Base User their own lines' calls."""
        viewer = self._viewer()
        if viewer is None:
            return True
        if row.get("location_id") in self._alert_locations(viewer):
            return True
        lines = {n for m in self._mappings.get(viewer["id"], []) for n in m["monitored_numbers"]}
        return bool({row.get("callee_number"), row.get("caller_number")} & lines) and \
            row.get("location_id") in viewer["_locations"]

    def _alert_in_scope(self, alert: Mapping[str, Any]) -> bool:
        viewer = self._viewer()
        if viewer is None:
            return True
        call = self._call_details.get(alert.get("call_id"), {})
        return call.get("location_id") in self._alert_locations(viewer)

    def _paged(self, req: httpx.Request, rows: List[Dict[str, Any]], key: str, summary: Dict[str, Any]):
        limit = int(req.url.params.get("limit") or 50)
        start = int(req.url.params.get("cursor") or 0)
        chunk = rows[start:start + limit]
        more = start + limit < len(rows)
        return 200, {"data": {key: chunk, "summary": summary},
                     "meta": {"has_more": more, "next_cursor": str(start + limit) if more else None, "limit": limit}}

    def _user_attrs(self, u: Dict[str, Any]) -> Dict[str, Any]:
        return {"id": u["id"], "company_id": u["company_id"], "email": u["email"], "role": u["role"],
                "status": u["status"], "locations": [{"location_id": x} for x in u["_locations"]],
                "invited_at": u.get("invited_at"),
                **({"department": u["department"]} if u.get("department") else {})}

    def _loc_user(self, u: Dict[str, Any], lid: str) -> Dict[str, Any]:
        return {"id": u["id"], "email": u["email"], "role": u["role"], "status": u["status"], "location_id": lid,
                "enabled_products": sorted(u["_products"].get(lid, set())),
                "groups": [g["group_name"] for g in self._groups.values()
                           if g["location_id"] == lid and u["id"] in g["members"]]}


def _when(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _between(value: Any, start: Optional[str], end: Optional[str]) -> bool:
    """``value`` (a date-time) within [start, end], as the API filters date_from / date_to (both inclusive)."""
    when = _when(value)
    if when is None:
        return not start and not end
    lo, hi = _when(start), _when(end)
    return (lo is None or when >= lo) and (hi is None or when <= hi)


def _in_window(req: httpx.Request, value: Any, on: bool = True) -> bool:
    return not on or _between(value, req.url.params.get("date_from"), req.url.params.get("date_to"))


SENTIMENT_BANDS = ("crisis", "very_negative", "negative", "mildly_negative", "below_neutral", "neutral", "positive",
                   "none")


def _band(row: Mapping[str, Any]) -> str:
    """The sentiment filter band of a call, as the service files it: the call's ``sentiment_label`` when it is
    one of the eight filter values, otherwise its three-way ``sentiment`` (positive, neutral, negative; none
    when it has none). A row's ``sentiment`` "negative" covers five bands: crisis, very_negative, negative,
    mildly_negative and below_neutral."""
    label = row.get("sentiment_label")
    if label in SENTIMENT_BANDS:
        return label
    s = row.get("sentiment")
    return s if s in ("positive", "neutral", "negative") else "none"


def _matches(req: httpx.Request, name: str, row: Mapping[str, Any]) -> bool:
    """The list's ``status`` / ``sentiment`` filters: status must equal the call's; sentiment matches its band."""
    want = req.url.params.get(name)
    if want is None:
        return True
    if name == "sentiment":
        return _band(row) == want
    return row.get(name) == want


def _masked(value: Any) -> Any:
    """A copy safe to log: secret-named values as "***" and URL fields with their path hidden, at any
    depth (the SDK's own redaction rule)."""
    return redact(value)


SIGN_IN_OUTCOMES = ("mfa_required", "password_expired", "invalid_credentials")
NETWORK_FAILURES = ("connect", "read_timeout", "write_timeout", "undecodable")
_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


# Explicit patterns, the same in every SDK's testing module (no lenient library parsing).
INTEGER_RE = re.compile(r"^-?(0|[1-9][0-9]*)$")
DATE_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
DATE_TIME_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]+)?"
                          r"(Z|[+-]([0-9]{2}):([0-9]{2}))$")
UUID_RE = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                     r"|[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12})$")


def _real_date(y: str, m: str, d: str) -> bool:
    try:
        date(int(y), int(m), int(d))
        return True
    except ValueError:
        return False


def _format_problem(fmt: Optional[str], value: str) -> Optional[str]:
    if fmt == "uuid" and not UUID_RE.fullmatch(value):
        return "not a UUID (hyphenated, all lower or all upper case)"
    if fmt == "date-time":
        m = DATE_TIME_RE.fullmatch(value)
        if (not m or not _real_date(*m.group(1, 2, 3)) or int(m.group(4)) > 23 or int(m.group(5)) > 59
                or int(m.group(6)) > 59 or (m.group(9) and (int(m.group(9)) > 23 or int(m.group(10)) > 59))):
            return "not an RFC 3339 date-time (YYYY-MM-DDTHH:MM:SS, then Z or +HH:MM)"
    if fmt == "date":
        m = DATE_RE.fullmatch(value)
        if not m or not _real_date(*m.groups()):
            return "not a date (YYYY-MM-DD)"
    return None


def _value_problem(schema: Mapping[str, Any], value: Any, items: bool = False) -> Optional[str]:
    """Type, enum and format of one JSON value (and of each item of a list, one level down)."""
    if not schema:
        return None
    types = schema.get("type")
    types = [types] if isinstance(types, str) else list(types or [])
    if value is None:
        return None if (not types or "null" in types) else "must not be null"
    if types:
        ok = False
        for t in types:
            py = _JSON_TYPES.get(t)
            if py is None:
                continue
            if t in ("integer", "number") and isinstance(value, bool):
                continue
            if isinstance(value, py):
                ok = True
        if not ok:
            return f"must be {' or '.join(t for t in types if t != 'null')}"
    if "enum" in schema and value not in schema["enum"]:
        return f"must be one of {schema['enum']}"
    if isinstance(value, str):
        problem = _format_problem(schema.get("format"), value)
        if problem:
            return problem
    if items and isinstance(value, list) and schema.get("items"):
        item_schema = _spec._resolve(schema["items"])
        for v in value:
            problem = _value_problem(item_schema, v)
            if problem:
                return f"item {v!r}: {problem}"
    return None


def _query_problem(q: Mapping[str, Any], raw: str) -> Optional[str]:
    """A query value as sent (text) against its published parameter."""
    t = q.get("type")
    values = raw.split(",") if t == "array" else [raw]
    item = q.get("items") or {} if t == "array" else q
    for v in values:
        it = item.get("type")
        if it == "integer":
            if not INTEGER_RE.fullmatch(v):
                return "must be a whole number"
            n = int(v)
            if "minimum" in item and n < item["minimum"] or "maximum" in item and n > item["maximum"]:
                return f"must be from {item.get('minimum')} to {item.get('maximum')}"
            continue
        if it == "boolean" and v not in ("true", "false"):
            return 'must be "true" or "false"'
        if "enum" in item and v not in item["enum"]:
            return f"must be one of {item['enum']}"
        problem = _format_problem(item.get("format"), v)
        if problem:
            return problem
    return None
