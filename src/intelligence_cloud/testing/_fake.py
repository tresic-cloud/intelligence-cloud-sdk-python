"""The fake API behind :mod:`intelligence_cloud.testing`: an in-memory stand-in served through
``httpx.MockTransport``. No network, no account. Every value it holds is fictional."""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from .. import _spec
from ..client import Client

RESELLER = "00000000-0000-4000-8000-0000000000aa"
VERTICAL = "00000000-0000-4000-8000-0000000000bb"
CONNECTOR_TYPES = [{"key": "netsapiens", "name": "NetSapiens"}, {"key": "examplepbx", "name": "Example PBX"}]
SECRET_WORDS = ("key", "secret", "token", "password")
ROLES = {"admin": "reseller_admin", "user": "frontline_user"}
CONNECTOR_OUTCOMES = ("active", "connected", "error", "stuck")


def new_id() -> str:
    return str(uuid.uuid4())


def res(type_: str, attrs: Dict[str, Any]) -> Dict[str, Any]:
    return {"data": {"type": type_, "attributes": attrs}}


def page(rows: List[Dict[str, Any]], type_: Optional[str] = None) -> Dict[str, Any]:
    data = [{"type": type_, "attributes": r} for r in rows] if type_ else rows
    return {"data": data, "pagination": {"has_more": False, "next_cursor": None, "total_count": len(rows)}}


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message, "request_id": "req-fake"}})


@dataclass
class FakeRequest:
    """One request the fake received (sign-in and token renewal are not logged)."""

    method: str
    path: str  # without the /api/v1 prefix
    query: Dict[str, str]
    body: Any
    operation: Optional[str]  # the operationId it matched in the published spec


@dataclass
class SeededCustomer:
    """What ``FakeAPI.seed_customer`` built: the customer and the people's ids by email."""

    customer: Any  # intelligence_cloud.Customer
    base_users: Dict[str, str] = field(default_factory=dict)
    managers: Dict[str, str] = field(default_factory=dict)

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
    new users start with alert email on; connectors settle in the background; a duplicate email is 409.

    With ``strict=True`` (the default) it refuses requests the published spec does not define: an
    unknown path or method (404), an unknown query parameter (400) or a body missing a required field
    (422), with the API's error shape.

    Knobs for the failures your code must handle: ``connector_outcome`` ("active", "connected", "error"
    or "stuck"), :meth:`fail_write`, :meth:`network_down` and :meth:`rate_limit`. Assert on
    :attr:`requests` and :attr:`writes`.
    """

    def __init__(self, *, connector_outcome: str = "active", role: str = "admin", strict: bool = True):
        self.requests: List[FakeRequest] = []
        self.calls: List[Tuple[str, str]] = []  # (METHOD, full path), kept for older tests
        self.bodies: List[Tuple[str, str, Any]] = []
        self.connector_outcome = connector_outcome
        self.role = ROLES.get(role, role)
        self.strict = strict
        self.companies: Dict[str, Dict[str, Any]] = {}
        self.locations: Dict[str, Dict[str, Any]] = {}
        self.groups: Dict[str, Dict[str, Any]] = {}
        self.rules: Dict[str, Dict[str, Any]] = {}
        self.connectors: Dict[str, Dict[str, Any]] = {}
        self.ih_setup: Dict[str, Dict[str, Any]] = {}
        self.ih_config: Dict[str, bool] = {}
        self.fa_config: Dict[str, Dict[str, Any]] = {}
        self.users: Dict[str, Dict[str, Any]] = {}
        self.mappings: Dict[str, List[Dict[str, Any]]] = {}
        self.email_prefs: Dict[Any, Dict[str, Any]] = {}
        self.invitations: List[str] = []  # user ids emailed an invitation, in order
        self.after_call_hooks: Dict[str, Dict[str, Any]] = {}
        self.domains: Dict[str, List[Dict[str, Any]]] = {}
        self.secrets_sent: List[Dict[str, Any]] = []  # connector configs as sent (keys included), for assertions
        self.me_extra: Dict[str, Any] = {}
        # conversation data (user reads)
        self.visible_locations: List[Dict[str, Any]] = []
        self.call_rows: List[Dict[str, Any]] = []
        self.call_details: Dict[str, Dict[str, Any]] = {}
        self.alert_rows: List[Dict[str, Any]] = []
        self.task_rows: List[Dict[str, Any]] = []
        self.insights: Dict[str, Any] = {}
        self._clock = 0
        self._tokens: Dict[str, str] = {}  # access token -> role
        self._logins: Dict[str, str] = {}  # email -> role
        self._token_n = 0
        self._fail: Optional[Tuple[int, int]] = None  # (writes left before the failing one, status)
        self._down = False
        self._limited: Tuple[int, float] = (0, 0.0)
        self._ops = _op_table()
        self.routes: List[Tuple[str, re.Pattern, Callable]] = []
        self._register()

    # ------------------------------------------------------------------ public surface

    def client(self, role: Optional[str] = None, **client_options: Any) -> Client:
        """A real Client wired to this fake. ``role``: "admin" (an administrator login) or "user" (a
        person's own login); default the role given to FakeAPI. Other options go to Client, for example
        ``mask_numbers=False``. Waits (retries, connector checks) do not sleep unless you pass ``sleep``."""
        r = ROLES.get(role, role) if role else self.role
        email = f"{'admin' if r == 'reseller_admin' else 'user'}.{len(self._logins) + 1}@example.com"
        self._logins[email] = r
        client_options.setdefault("sleep", lambda s: None)
        return Client(email, "fake-password", transport=httpx.MockTransport(self), **client_options)

    @property
    def writes(self) -> List[Tuple[str, str]]:
        """Every write request so far as (METHOD, path), oldest first."""
        return self.writes_since(0)

    def writes_since(self, start: int = 0) -> List[Tuple[str, str]]:
        """The writes after ``start`` (an index into :attr:`requests`, e.g. ``len(api.requests)``)."""
        return [(r.method, r.path) for r in self.requests[start:] if r.method != "GET"]

    def count(self, method: str, pattern: str) -> int:
        """How many requests matched ``method`` and the path regex ``pattern`` (without /api/v1)."""
        rx = re.compile("^" + pattern + "$")
        return sum(1 for r in self.requests if r.method == method and rx.match(r.path))

    def reset_log(self) -> None:
        """Forget the request log (state is kept)."""
        self.requests.clear()
        self.calls.clear()
        self.bodies.clear()

    def fail_write(self, nth: int = 1, status: int = 400) -> None:
        """Make the ``nth`` write from now (1 = the next one) fail once with ``status``."""
        if nth < 1:
            raise ValueError("nth: 1 or more")
        self._fail = (nth - 1, status)

    def network_down(self, down: bool = True) -> None:
        """Every request fails as if there were no network (the client raises NetworkError)."""
        self._down = down

    def rate_limit(self, count: int = 1, retry_after: float = 1) -> None:
        """The next ``count`` requests (sign-in included) answer 429 with ``Retry-After``."""
        self._limited = (count, retry_after)

    # ------------------------------------------------------------------ plumbing

    def route(self, method: str, pattern: str):
        def deco(fn):
            self.routes.append((method, re.compile("^/api/v1" + pattern + "$"), fn))
            return fn
        return deco

    def _operation(self, method: str, path: str) -> Optional[str]:
        for m, rx, op_id in self._ops:
            if m == method and rx.match(path):
                return op_id
        return None

    def _check_strict(self, op_id: Optional[str], request: httpx.Request, path: str, body: Any) -> Optional[httpx.Response]:
        if op_id is None:
            return _error(404, "NOT_FOUND", f"{request.method} {path} is not in the published API")
        op = _spec.operation(op_id)
        unknown = sorted(set(request.url.params.keys()) - set(op["query"]))
        if unknown:
            return _error(400, "VALIDATION_ERROR", f"Unknown query parameter(s): {', '.join(unknown)}")
        if op["body"] is not None:
            if body is None:
                if op["body"]["required"]:
                    return _error(422, "VALIDATION_ERROR", "A request body is required")
            else:
                schema = _spec._resolve(op["body"]["schema"])
                missing = [k for k in (schema.get("required") or []) if not isinstance(body, dict) or k not in body]
                if missing:
                    return _error(422, "VALIDATION_ERROR", f"Missing required field(s): {', '.join(missing)}")
        return None

    def _role_of(self, request: httpx.Request) -> str:
        token = (request.headers.get("Authorization") or "").replace("Bearer ", "")
        return self._tokens.get(token, self.role)

    def _issue(self, role: str) -> Dict[str, Any]:
        self._token_n += 1
        access, refresh = f"fake-access-{self._token_n}", f"fake-refresh-{self._token_n}"
        self._tokens[access] = role
        self._tokens[refresh] = role
        return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": 899,
                "user": {"id": new_id(), "role": role}}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self._down:
            raise httpx.ConnectError("the fake network is down", request=request)
        count, retry_after = self._limited
        if count > 0:
            self._limited = (count - 1, retry_after)
            return httpx.Response(429, headers={"Retry-After": str(retry_after)},
                                  json={"error": {"code": "RATE_LIMITED", "message": "Too many requests"}})
        full = request.url.path
        path = full[len("/api/v1"):] if full.startswith("/api/v1") else full
        try:
            body = json.loads(request.content) if request.content else None
        except ValueError:
            return _error(400, "VALIDATION_ERROR", "The body is not JSON")
        op_id = self._operation(request.method, path)
        if self.strict:
            refused = self._check_strict(op_id, request, path, body)
            if refused is not None:
                return refused
        if path == "/auth/login":
            role = self._logins.get((body or {}).get("email"), self.role)
            return httpx.Response(200, json=self._issue(role))
        if path == "/auth/refresh":
            role = self._tokens.pop((body or {}).get("refresh_token"), None)
            if role is None:
                return _error(401, "UNAUTHORIZED", "Invalid refresh token")
            return httpx.Response(200, json=self._issue(role))
        if path == "/auth/logout":
            return httpx.Response(204)
        self.requests.append(FakeRequest(request.method, path, dict(request.url.params), body, op_id))
        self.calls.append((request.method, full))
        self.bodies.append((request.method, full, body))
        if request.method != "GET" and self._fail is not None:
            left, status = self._fail
            if left == 0:
                self._fail = None
                return _error(status, "FAKE_FAILURE", "Failed on purpose by FakeAPI.fail_write")
            self._fail = (left - 1, status)
        self._request_role = self._role_of(request)
        for method, rx, fn in self.routes:
            m = rx.match(full)
            if m and method == request.method:
                try:
                    out = fn(request, body, *m.groups())
                except KeyError:
                    return _error(404, "NOT_FOUND", "Not found")
                if isinstance(out, httpx.Response):
                    return out
                status, payload = out
                return httpx.Response(status, json=payload) if payload is not None else httpx.Response(status)
        return _error(501, "NOT_IMPLEMENTED", f"{op_id or path} is published but this fake does not serve it yet")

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
                        m = acc.add_base_user(cust, PersonSpec(email, "Base", f"User {i + 1}{j}"), team=t,
                                              line=f"2{i + 1:02d}{j}", invite=False)
                        seeded.base_users[email] = m.user_id
                mgr = acc.add_base_manager(cust, PersonSpec("dana.cho@example.com", "Dana", "Cho"),
                                           teams=list(cust.teams), line="2001", invite=False)
                seeded.managers["dana.cho@example.com"] = mgr.user_id
            self.visible_locations = [{"id": t.location_id, "location_name": t.name}
                                      for t in ([cust.management] if cust.management else []) + cust.teams]
        finally:
            self.connector_outcome = outcome
        self.reset_log()
        return seeded

    def seed_calls(self, n: int = 3, *, location_id: Optional[str] = None, day: Optional[Any] = None,
                   alerts: bool = True, tasks: bool = True) -> List[str]:
        """Add ``n`` fictional calls (today, or on ``day``) for user logins to read, each with a detail
        record, an open task and, for every other call, an "Upset Customer" alert. Callers use 555-01xx
        numbers. Returns the call ids, newest first."""
        names = ["Morgan Diaz", "Riley Park", "Avery Lane", "Jamie Fox", "Quinn Hale"]
        lid = location_id or (self.visible_locations[-1]["id"] if self.visible_locations else new_id())
        if not self.visible_locations:
            self.visible_locations = [{"id": lid, "location_name": "Riverbend - Main"}]
        if day is None:
            base = datetime.now(timezone.utc) - timedelta(minutes=5)
        else:
            base = datetime.combine(day, dtime(12, 0)).astimezone().astimezone(timezone.utc)
        ids: List[str] = []
        new_calls: List[Dict[str, Any]] = []
        new_tasks: List[Dict[str, Any]] = []
        new_alerts: List[Dict[str, Any]] = []
        for i in range(n):
            cid = new_id()
            when = (base - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            row = {"id": cid, "call_date": when, "call_type": "inbound", "status": "completed", "duration": 120 + i,
                   "caller_name": names[i % len(names)], "caller_number": f"+1555555{100 + i % 100:04d}",
                   "callee_name": "Riverbend front desk", "callee_number": "2101", "location_id": lid,
                   "summary": "The caller asked about a service appointment.", "sentiment": "neutral",
                   "sentiment_score": 0, "task_count": 1 if tasks else 0}
            new_calls.append(row)
            detail = dict(row, analysis={"summary": {"text": row["summary"], "key_points": ["Asked about an appointment"],
                                                     "action_items": ["Call back"]},
                                         "sentiment": {"overall": "neutral"}, "topics": [{"name": "Service"}]},
                          tasks=[{"id": new_id(), "title": "Call back", "status": "pending", "due_date": None}] if tasks else [])
            self.call_details[cid] = detail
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
        self.call_rows[:0] = new_calls  # newest first, as the API lists them
        self.task_rows[:0] = new_tasks
        self.alert_rows[:0] = new_alerts
        return ids

    # ------------------------------------------------------------------ state readers (for assertions)

    def location_users(self, lid: str) -> List[Dict[str, Any]]:
        return [u for u in self.users.values() if lid in u["_locations"]]

    def tick(self) -> str:
        self._clock += 1
        return f"2026-11-01T00:00:{self._clock:02d}Z"

    def products(self, uid: str, lid: str) -> set:
        """The products a user has at a location."""
        return self.users[uid]["_products"].setdefault(lid, set())

    def numbers(self, uid: str, connector_id: Optional[str] = None) -> List[str]:
        """The numbers mapped to a user (on one connector, or on all)."""
        return [n for m in self.mappings.get(uid, []) if connector_id in (None, m["connector_id"])
                for n in m["monitored_numbers"]]

    def fa_numbers(self, lid: str) -> List[str]:
        """The lines First Alert watches at a location."""
        return [n for m in self.fa_config.get(lid, {}).get("connector_mappings", []) for n in m["monitored_numbers"]]

    def ih_numbers(self, lid: str) -> List[str]:
        """The lines Insights Hub covers at a location."""
        return [n for m in self.ih_setup.get(lid, {}).get("connector_mappings", []) for n in m["monitored_numbers"]]

    def group_members(self, lid: str, name: str) -> List[str]:
        """The user ids in the named group at a location."""
        return next((g["members"] for g in self.groups.values() if g["location_id"] == lid and g["group_name"] == name), [])

    # ------------------------------------------------------------------ routes
    def _register(self) -> None:  # noqa: C901 - a fake server is a long switch
        api = self

        @self.route("GET", r"/me")
        def me(req, body):
            role = api._request_role
            return 200, {"data": dict({"id": new_id(), "role": role,
                                       "reseller_id": RESELLER if role != "frontline_user" else None,
                                       "user_type": "reseller_user" if role != "frontline_user" else "company_user",
                                       "unexpected_field": "redacted"}, **api.me_extra)}

        @self.route("GET", r"/connector-types")
        def connector_types(req, body):
            return 200, {"data": CONNECTOR_TYPES}

        @self.route("GET", r"/verticals")
        def verticals(req, body):
            return 200, {"data": [{"id": VERTICAL, "key": "service-providers", "name": "Service providers"}]}

        # companies
        @self.route("GET", r"/resellers/([^/]+)/companies")
        def list_companies(req, body, rid):
            q = req.url.params.get("search", "")
            rows = [c for c in api.companies.values() if c["company_name"].lower().startswith(q.lower())]
            return 200, {"data": [{"type": "company", "attributes": c} for c in rows], "has_more": False,
                         "next_cursor": None, "total_count": len(rows)}

        @self.route("POST", r"/resellers/([^/]+)/companies")
        def create_company(req, body, rid):
            cid = new_id()
            c = dict(body, id=cid, reseller_id=rid, is_active=True, mfa_enforced=True)
            api.companies[cid] = c
            return 201, {"data": {"type": "company", "attributes": c},
                         "invited_user": {"id": new_id(), "email": body["primary_admin_contact_email"]}}

        @self.route("GET", r"/companies/([^/]+)")
        def get_company(req, body, cid):
            return (200, res("company", api.companies[cid])) if cid in api.companies else (404, {"error": {}})

        @self.route("PATCH", r"/companies/([^/]+)")
        def patch_company(req, body, cid):
            api.companies[cid].update(body)
            return 200, res("company", api.companies[cid])

        @self.route("POST", r"/companies/([^/]+)/deactivate")
        def deact_company(req, body, cid):
            if not api.companies[cid]["is_active"]:
                return 409, {"error": {"code": "CONFLICT", "message": "Company is already inactive"}}
            api.companies[cid]["is_active"] = False
            return 200, res("company", api.companies[cid])

        @self.route("GET", r"/locations/([^/]+)/after-call/automation")
        def get_hook(req, body, lid):
            return 200, {"data": api.after_call_hooks.get(lid)}

        @self.route("PUT", r"/locations/([^/]+)/after-call/automation")
        def put_hook(req, body, lid):
            api.after_call_hooks[lid] = {"webhook_url": body["webhook_url"], "enabled": body.get("enabled", True)}
            return 200, {"data": api.after_call_hooks[lid]}

        @self.route("POST", r"/companies/([^/]+)/reactivate")
        def react_company(req, body, cid):
            api.companies[cid]["is_active"] = True
            return 200, res("company", api.companies[cid])

        @self.route("POST", r"/companies/([^/]+)/domains")
        def claim(req, body, cid):
            d = {"id": "dom-1", "domain": body["domain"], "status": "pending",
                 "verification": {"type": "TXT", "name": "_ic-verify." + body["domain"], "value": "abc"}}
            api.domains.setdefault(cid, []).append(d)
            return 201, {"data": d}

        @self.route("GET", r"/companies/([^/]+)/domains")
        def list_domains(req, body, cid):
            return 200, {"data": api.domains.get(cid, [])}

        # locations
        @self.route("GET", r"/companies/([^/]+)/locations")
        def list_locations(req, body, cid):
            q = req.url.params.get("search", "")
            rows = [x for x in api.locations.values() if x["company_id"] == cid and q.lower() in x["location_name"].lower()]
            return 200, page(rows, "location")

        @self.route("POST", r"/companies/([^/]+)/locations")
        def create_location(req, body, cid):
            lid = new_id()
            api.locations[lid] = dict(body, id=lid, company_id=cid, is_active=True, created_at=api.tick())
            return 201, res("location", api.locations[lid])

        @self.route("GET", r"/companies/([^/]+)/locations/([^/]+)")
        def get_location(req, body, cid, lid):
            return 200, res("location", api.locations[lid])

        @self.route("PATCH", r"/companies/([^/]+)/locations/([^/]+)")
        def patch_location(req, body, cid, lid):
            api.locations[lid].update(body)
            return 200, res("location", api.locations[lid])

        # groups
        @self.route("GET", r"/locations/([^/]+)/user-groups")
        def list_groups(req, body, lid):
            q = req.url.params.get("search", "")
            rows = [{k: v for k, v in g.items() if k != "members"} for g in api.groups.values()
                    if g["location_id"] == lid and q.lower() in g["group_name"].lower()]
            return 200, page(rows, "user_group")

        @self.route("POST", r"/locations/([^/]+)/user-groups")
        def create_group(req, body, lid):
            gid = new_id()
            api.groups[gid] = {"id": gid, "location_id": lid, "group_name": body["group_name"], "members": []}
            return 201, res("user_group", api.groups[gid])

        @self.route("GET", r"/locations/([^/]+)/user-groups/([^/]+)")
        def get_group(req, body, lid, gid):
            g = api.groups[gid]
            return 200, res("user_group", dict(g, members=[{"id": m} for m in g["members"]]))

        @self.route("GET", r"/locations/([^/]+)/users/([^/]+)/group-membership")
        def get_membership(req, body, lid, uid):
            return 200, {"data": [{"id": g["id"], "name": g["group_name"], "is_member": uid in g["members"]}
                                  for g in api.groups.values() if g["location_id"] == lid]}

        @self.route("PUT", r"/locations/([^/]+)/users/([^/]+)/group-membership")
        def put_membership(req, body, lid, uid):
            for g in api.groups.values():
                if g["location_id"] != lid:
                    continue
                if g["id"] in body["group_ids"] and uid not in g["members"]:
                    g["members"].append(uid)
                if g["id"] not in body["group_ids"] and uid in g["members"]:
                    g["members"].remove(uid)
            return get_membership(req, None, lid, uid)

        # rules
        @self.route("GET", r"/locations/([^/]+)/first-alert/rules")
        def list_rules(req, body, lid):
            rows = [{k: v for k, v in r.items() if k != "triggers"} for r in api.rules.values() if r["location_id"] == lid]
            return 200, page(rows, "first_alert_rule")

        @self.route("POST", r"/locations/([^/]+)/first-alert/rules")
        def create_rule(req, body, lid):
            rid = new_id()
            r = dict(body, id=rid, location_id=lid, groups=[{"id": g} for g in body.get("group_ids", [])])
            r.pop("group_ids", None)
            api.rules[rid] = r
            return 201, res("first_alert_rule", r)

        @self.route("GET", r"/locations/([^/]+)/first-alert/rules/([^/]+)")
        def get_rule(req, body, lid, rid):
            return 200, res("first_alert_rule", api.rules[rid])

        @self.route("PATCH", r"/locations/([^/]+)/first-alert/rules/([^/]+)")
        def patch_rule(req, body, lid, rid):
            body = dict(body)
            if "group_ids" in body:
                api.rules[rid]["groups"] = [{"id": g} for g in body.pop("group_ids")]
            api.rules[rid].update(body)
            return 200, res("first_alert_rule", api.rules[rid])

        # connectors
        @self.route("GET", r"/locations/([^/]+)/connectors")
        def list_conns(req, body, lid):
            rows = [{k: v for k, v in c.items() if k != "config"} for c in api.connectors.values() if c["location_id"] == lid]
            return 200, page(rows)

        @self.route("POST", r"/locations/([^/]+)/connectors")
        def create_conn(req, body, lid):
            if body["type"] not in [t["key"] for t in CONNECTOR_TYPES]:
                return 422, {"error": {"code": "VALIDATION_ERROR", "message": "unknown connector type"}}
            cid = new_id()
            api.secrets_sent.append(dict(body["config"]))
            public = {k: v for k, v in body["config"].items() if not any(w in k.lower() for w in SECRET_WORDS)}
            api.connectors[cid] = {"id": cid, "location_id": lid, "name": body["name"], "type": body["type"],
                                   "status": "connecting", "_polls": 0,
                                   "config": dict(public, unexpected_field="redacted")}
            return 202, {"data": api.connectors[cid]}

        @self.route("GET", r"/locations/([^/]+)/connectors/([^/]+)")
        def get_conn(req, body, lid, cid):
            c = api.connectors[cid]
            c["_polls"] += 1
            if c["status"] == "connecting" and c["_polls"] >= 2 and api.connector_outcome not in ("stuck", "connecting"):
                c["status"] = api.connector_outcome
                if c["status"] == "error":
                    c["state_reason"] = "invalid_permissions"
                    c["status_message"] = "The key was refused."
            if c["status"] == "deactivating":
                c["status"] = "inactive"
            return 200, {"data": c}

        @self.route("PATCH", r"/locations/([^/]+)/connectors/([^/]+)")
        def patch_conn(req, body, lid, cid):
            c = api.connectors[cid]
            if "name" in body:
                c["name"] = body["name"]
            if "config" in body:
                api.secrets_sent.append(dict(body["config"]))
                c["config"].update({k: v for k, v in body["config"].items()
                                    if not any(w in k.lower() for w in SECRET_WORDS)})
                c["_key"] = body["config"].get("api_key")
            return 200, {"data": c}

        @self.route("POST", r"/locations/([^/]+)/connectors/([^/]+)/deactivate")
        def deact_conn(req, body, lid, cid):
            api.connectors[cid]["status"] = "deactivating"
            return 202, {"data": api.connectors[cid]}

        @self.route("POST", r"/locations/([^/]+)/connectors/([^/]+)/reactivate")
        def react_conn(req, body, lid, cid):
            api.connectors[cid].update(status="connecting", _polls=0)
            return 202, {"data": api.connectors[cid]}

        # Insights Hub
        @self.route("GET", r"/locations/([^/]+)/insights-hub/setup")
        def get_ih(req, body, lid):
            s = api.ih_setup.get(lid, {"connector_mappings": [], "group_access": []})
            return 200, {"data": {"type": "insights_hub_setup", "attributes": s}}

        @self.route("POST", r"/locations/([^/]+)/insights-hub/setup")
        def post_ih(req, body, lid):
            api.ih_setup[lid] = {"connector_mappings": body["connector_mappings"], "group_access": body["group_access"]}
            return 201, {"data": {"type": "insights_hub_setup", "attributes": api.ih_setup[lid]}}

        @self.route("PATCH", r"/locations/([^/]+)/insights-hub/setup")
        def patch_ih(req, body, lid):
            s = api.ih_setup.setdefault(lid, {"connector_mappings": [], "group_access": []})
            s.update(body)
            return 200, {"data": {"type": "insights_hub_setup", "attributes": s}}

        @self.route("GET", r"/locations/([^/]+)/insights-hub/config")
        def get_ihc(req, body, lid):
            return 200, {"data": {"type": "insights_hub_config",
                                  "attributes": {"monitor_all_numbers": api.ih_config.get(lid, False)}}}

        @self.route("PATCH", r"/locations/([^/]+)/insights-hub/config")
        def patch_ihc(req, body, lid):
            api.ih_config[lid] = body["monitor_all_numbers"]
            return get_ihc(req, None, lid)

        # First Alert config
        @self.route("GET", r"/locations/([^/]+)/first-alert/config")
        def get_fa(req, body, lid):
            return 200, {"data": api.fa_config.get(lid, {"webhook_url": None, "connector_mappings": []})}

        @self.route("PUT", r"/locations/([^/]+)/first-alert/config")
        def put_fa(req, body, lid):
            api.fa_config[lid] = {"webhook_url": body.get("webhook_url"),
                                  "connector_mappings": [dict(m, id=new_id()) for m in body["connector_mappings"]]}
            return get_fa(req, None, lid)

        # users
        @self.route("GET", r"/companies/([^/]+)/users")
        def list_users(req, body, cid):
            q = (req.url.params.get("search") or "").lower()
            lid = req.url.params.get("location_id")
            rows = [api._user_attrs(u) for u in api.users.values() if u["company_id"] == cid and q in u["email"].lower()
                    and (not lid or lid in u["_locations"])]
            return 200, page(rows, "company_user")

        @self.route("POST", r"/companies/([^/]+)/users")
        def create_user(req, body, cid):
            assert req.headers.get("Idempotency-Key")
            if any(u["email"].lower() == body["email"].lower() for u in api.users.values()):
                return 409, {"error": {"code": "CONFLICT", "message": "A user with this email already exists"}}
            uid = new_id()
            api.users[uid] = {"id": uid, "company_id": cid, "email": body["email"], "role": body["role"],
                              "status": "invited", "_locations": list(body.get("location_ids", [])), "_products": {},
                              "invited_at": None}
            if body.get("send_invitation"):
                api.invitations.append(uid)
                api.users[uid]["invited_at"] = api.tick()
            return 201, {"data": {"type": "company_user", "attributes": api._user_attrs(api.users[uid])},
                         "meta": {"invitation_link": "https://app.example.com/accept?token=SECRET"}}

        @self.route("GET", r"/companies/([^/]+)/users/([^/]+)")
        def get_user(req, body, cid, uid):
            return 200, {"data": {"type": "company_user", "attributes": api._user_attrs(api.users[uid])}}

        @self.route("PATCH", r"/companies/([^/]+)/users/([^/]+)")
        def patch_user(req, body, cid, uid):
            if "location_ids" in body:
                api.users[uid]["_locations"] = list(body["location_ids"])
            if "department" in body:
                api.users[uid]["department"] = body["department"]
            return get_user(req, None, cid, uid)

        @self.route("POST", r"/companies/([^/]+)/users/([^/]+)/deactivate")
        def deact_user(req, body, cid, uid):
            if api.users[uid]["status"] == "deactivated":
                return 409, {"error": {"code": "CONFLICT", "message": "User is already deactivated"}}
            api.users[uid]["status"] = "deactivated"
            return get_user(req, None, cid, uid)

        @self.route("POST", r"/companies/([^/]+)/users/([^/]+)/resend-invitation")
        def resend(req, body, cid, uid):
            if api.users[uid]["status"] != "invited":
                return 409, {"error": {"code": "CONFLICT", "message": "User does not have a pending invitation"}}
            api.invitations.append(uid)
            api.users[uid]["invited_at"] = api.tick()
            return 202, {"data": {"type": "invitation_resend", "attributes": {"user_id": uid,
                                                                             "email": api.users[uid]["email"]}}}

        @self.route("POST", r"/companies/([^/]+)/users/([^/]+)/reactivate")
        def react_user(req, body, cid, uid):
            api.users[uid]["status"] = "active"
            return get_user(req, None, cid, uid)

        @self.route("GET", r"/companies/([^/]+)/users/([^/]+)/connector-mappings")
        def get_maps(req, body, cid, uid):
            return 200, {"data": api.mappings.get(uid, [])}

        @self.route("PUT", r"/companies/([^/]+)/users/([^/]+)/connector-mappings")
        def put_maps(req, body, cid, uid):
            for m in body["mappings"]:
                if api.connectors.get(m["connector_id"], {}).get("status") not in ("active", "connected"):
                    return 422, {"error": {"code": "VALIDATION_ERROR", "message": "connector not found or inactive"}}
            for m in body["mappings"]:  # one extension, one location
                lid = api.connectors[m["connector_id"]]["location_id"]
                for other, maps in api.mappings.items():
                    if other == uid:
                        continue
                    for om in maps:
                        olid = api.connectors.get(om["connector_id"], {}).get("location_id")
                        clash = set(om["monitored_numbers"]) & set(m["monitored_numbers"])
                        if olid != lid and clash:
                            return 409, {"error": {"code": "CONFLICT",
                                                   "message": f"Extension {sorted(clash)[0]} is monitored at another location"}}
            api.mappings[uid] = body["mappings"]
            return 200, {"data": body["mappings"]}

        @self.route("GET", r"/locations/([^/]+)/users")
        def list_loc_users(req, body, lid):
            return 200, page([api._loc_user(u, lid) for u in api.location_users(lid)], "location_user")

        @self.route("GET", r"/locations/([^/]+)/users/([^/]+)")
        def get_loc_user(req, body, lid, uid):
            return 200, {"data": {"type": "location_user", "attributes": api._loc_user(api.users[uid], lid)}}

        @self.route("POST", r"/locations/([^/]+)/users/([^/]+)/products/([^/]+)/enable")
        def enable(req, body, lid, uid, key):
            api.products(uid, lid).add(key)
            return 200, {"data": {"product_key": key, "enabled": True}}

        @self.route("POST", r"/locations/([^/]+)/users/([^/]+)/products/([^/]+)/disable")
        def disable(req, body, lid, uid, key):
            api.products(uid, lid).discard(key)
            return 200, {"data": {"product_key": key, "enabled": False}}

        @self.route("PUT", r"/locations/([^/]+)/users/([^/]+)/first-alert/email-preferences")
        def email_prefs(req, body, lid, uid):
            api.email_prefs[(lid, uid)] = body
            return 200, {"emailNotifications": {"masterEnabled": body["masterEnabled"], "alerts": []}}

        @self.route("GET", r"/locations/([^/]+)/users/([^/]+)/first-alert/notification-preferences")
        def get_prefs(req, body, lid, uid):
            master = api.email_prefs.get((lid, uid), {"masterEnabled": True})["masterEnabled"]
            alerts = [{"alertId": r["id"], "alertName": r["name"], "emailEnabled": master}
                      for r in api.rules.values() if r["location_id"] == lid]
            return 200, {"emailNotifications": {"masterEnabled": master, "alerts": alerts},
                         "digest": {"enabled": False}, "webhook": {"url": None}}

        # conversation data (frontline)
        @self.route("GET", r"/locations")
        def visible_locations(req, body):
            return 200, page(api.visible_locations, "location")

        @self.route("GET", r"/calls")
        def list_calls(req, body):
            if api._request_role != "frontline_user":  # administrator logins get empty lists, as on the API
                return api._paged(req, [], "calls", {"total_calls": 0, "missed_calls": 0})
            lid = req.url.params.get("location_id")
            q = req.url.params.get("search")
            rows = [r for r in api.call_rows if (not lid or r.get("location_id") in lid.split(","))
                    and (not q or q in (r.get("caller_number") or "") + (r.get("summary") or ""))]
            return api._paged(req, rows, "calls", {"total_calls": len(rows), "missed_calls": 0})

        @self.route("GET", r"/calls/([^/]+)")
        def get_call(req, body, cid):
            if cid not in api.call_details:
                return 404, {"error": {"code": "NOT_FOUND", "message": "not found"}}
            return 200, {"data": api.call_details[cid]}

        @self.route("GET", r"/calls/([^/]+)/transcript")
        def get_transcript(req, body, cid):
            return 200, {"data": {"transcript": [{"time": 0.0, "speaker": "Speaker 1", "name": "Sam", "text": "Hello"}]}}

        @self.route("GET", r"/alerts")
        def list_alerts(req, body):
            if api._request_role != "frontline_user":
                return api._paged(req, [], "alerts", {"total": 0})
            # as published: caller or callee name or number, summary text, or an exact lowercase alert id
            q = (req.url.params.get("search") or "").lower()
            fields = ("caller_name", "caller_number", "callee_name", "callee_number", "summary")
            rows = [a for a in api.alert_rows if not q or a["id"] == q
                    or any(q in str(a.get(f) or "").lower() for f in fields)]
            return api._paged(req, rows, "alerts", {"total": len(rows)})

        @self.route("GET", r"/tasks")
        def list_tasks(req, body):
            if api._request_role != "frontline_user":
                return 200, {"data": [], "meta": {"has_more": False, "next_cursor": None}}
            st = req.url.params.get("status")
            rows = [t for t in api.task_rows if st != "open" or t["status"] in ("pending", "in_progress", "overdue")]
            return 200, {"data": rows, "meta": {"has_more": False, "next_cursor": None}}

        @self.route("GET", r"/insights/dashboard")
        def insights(req, body):
            return 200, {"data": api.insights}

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
                "groups": [g["group_name"] for g in self.groups.values()
                           if g["location_id"] == lid and u["id"] in g["members"]]}
