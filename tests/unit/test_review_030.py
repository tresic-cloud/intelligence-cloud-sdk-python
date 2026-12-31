"""Regression tests for the 0.3.0 review: refresh-token reuse, arguments read once, type checks, the
deadline, unsent failures, the testing module's failure knobs and strictness, First Alert ids, dates."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FakeAPI

UID = "0193b6d0-0000-7a3b-8c4d-000000000001"
BASE = "https://app.intelligence.cloud/api/v1"


def tok(n):
    return {"access_token": f"A{n}", "refresh_token": f"R{n}", "expires_in": 900,
            "user": {"id": UID, "role": "frontline_user"}}


def run_refresh(fail):
    """The first renewal fails with ``fail``; returns what was sent to the auth endpoints."""
    sent = []

    def h(r):
        p = r.url.path
        if p.endswith("/auth/login"):
            sent.append("login")
            return httpx.Response(200, json=tok(9))
        if p.endswith("/auth/refresh"):
            sent.append(("refresh", json.loads(r.content)["refresh_token"]))
            if len([s for s in sent if s != "login"]) == 1:
                return fail(r)
            return httpx.Response(200, json=tok(2))
        if r.headers["Authorization"] == "Bearer A1":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user"}})
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=lambda s: None,
                  token_store=ic.MemoryTokenStore(ic.Tokens("A1", "R1", expires_at=0)))
    c.account.get_me()
    return sent


def _raise(cls):
    def f(r):
        raise cls("x", request=r)
    return f


# ---------------------------------------------------------------------- B1 + S6: renewal


@pytest.mark.parametrize("fail", [lambda r: httpx.Response(502, json={}), lambda r: httpx.Response(500, json={}),
                                  _raise(httpx.ReadTimeout), _raise(httpx.WriteTimeout),
                                  _raise(httpx.RemoteProtocolError)])
def test_a_refresh_token_that_may_be_used_is_never_sent_again(fail):
    assert run_refresh(fail) == [("refresh", "R1"), "login"]


@pytest.mark.parametrize("cls", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                                 httpx.LocalProtocolError, httpx.UnsupportedProtocol])
def test_a_refresh_that_never_left_is_sent_again(cls):
    assert run_refresh(_raise(cls)) == [("refresh", "R1"), ("refresh", "R1")]


@pytest.mark.parametrize("failure", [{"status": 502}, {"status": 503}, {"network": "read_timeout"},
                                     {"network": "write_timeout"}, {"network": "undecodable"}])
def test_the_fake_catches_refresh_token_reuse(failure):
    api = FakeAPI()
    api.seed_calls(1)
    me = api.client(role="user")
    me.conversations.calls()
    api.expire_access_tokens()
    api.fail_next(**failure, path="/auth/refresh", after_processing=True)
    me.conversations.calls()  # renewal fails after the platform used the token: the client signs in
    kinds = [k for k, _ in api.auth_log]
    assert "refresh_reused" not in kinds and kinds[-2:] == ["refresh", "login"]


@pytest.mark.parametrize("failure", [{"status": 429, "retry_after": 1}, {"network": "connect"}])
def test_a_renewal_refused_before_processing_keeps_its_token(failure):
    api = FakeAPI()
    api.seed_calls(1)
    me = api.client(role="user")
    me.conversations.calls()
    api.reset_log()
    api.expire_access_tokens()
    api.fail_next(**failure, path="/auth/refresh")  # before processing (the default): the token is unused
    assert len(me.conversations.calls()) == 1
    assert [k for k, _ in api.auth_log] == ["refresh", "refresh"]  # the same token sent again worked: no reuse, no sign-in


def test_the_fake_ends_every_session_when_a_refresh_token_is_reused():
    api = FakeAPI()
    t = api._issue("frontline_user", "user.1@example.com")
    raw = httpx.Client(base_url=BASE, transport=httpx.MockTransport(api))
    first = raw.post("/auth/refresh", json={"refresh_token": t["refresh_token"]})
    assert first.status_code == 200
    assert raw.post("/auth/refresh", json={"refresh_token": t["refresh_token"]}).status_code == 401
    assert ("refresh_reused", "user.1@example.com") in api.auth_log
    for access in (t["access_token"], first.json()["access_token"]):  # old and new sessions both end
        assert raw.get("/me", headers={"Authorization": f"Bearer {access}"}).status_code == 401
    assert raw.post("/auth/refresh", json={"refresh_token": first.json()["refresh_token"]}).status_code == 401


# ---------------------------------------------------------------------- B2: arguments read once


def test_generators_are_read_once():
    api = FakeAPI()
    s = api.seed_customer(teams=2, people=True)
    admin = api.client(role="admin")
    cust = admin.accounts.get_customer(s.company_id)
    m = admin.accounts.add_base_manager(cust, ic.PersonSpec("gen.mgr@example.com", "G", "M"),
                                        teams=(t for t in cust.teams), invite=False)
    assert sorted(m.teams) == sorted(t.location_id for t in cust.teams)
    uid = s.base_users["base.user11@example.com"]
    up = admin.accounts.change_license(cust, uid, "base_manager", teams=(t for t in cust.teams[:1]))
    assert up.license == "base_manager"
    invited = admin.accounts.send_invitations(cust, user_ids=(u for u in [m.user_id]))
    assert invited == [m.user_id]
    admin.accounts.set_alerts(cust, ic.AlertSettings(
        customer_threat=ic.AlertSetting(phrases=(p for p in ["example phrase one"]))))
    rules = [r for r in api._rules.values() if r["name"] == "Customer Threat"]
    assert rules and all(r["triggers"][1]["config"]["keywords"] == ["example phrase one"] for r in rules)


# ---------------------------------------------------------------------- S1: types


class Down:
    n = 0

    def __call__(self, r):
        self.n += 1
        raise httpx.ConnectError("down", request=r)


def test_wrong_types_raise_invalid_request_with_no_request():
    t = Down()
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None, max_retries=0)
    acc, conv = c.accounts, c.conversations
    team = ic.TeamSpec("Main", "1 Rd", "Springfield", "IL", "US", "62701", "service-providers")

    def P(**k):
        return ic.PersonSpec(**{"email": "x@example.com", "first_name": "A", "last_name": "B", **k})
    cust = ic.Customer(company_id="c1", teams=[ic.Team("L1", "Main")])
    cases = [
        lambda: acc.add_base_user("c1", P(email=123), team="t", line="1"),
        lambda: acc.create_customer(ic.CustomerSpec(123, P(phone_number="+15555550100"), team)),
        lambda: acc.create_customer(ic.CustomerSpec("Co", P(phone_number=5555550100), team)),
        lambda: acc.create_customer(ic.CustomerSpec("Co", P(phone_number="+15555550100"), team, mfa_off="yes")),
        lambda: acc.create_customer(ic.CustomerSpec("Co", P(phone_number="+15555550100"),
                                                    ic.TeamSpec("Main", 1, "Springfield", "IL", "US", "62701", "v"))),
        lambda: acc.add_base_user(cust, P(), team=ic.Team("L9", "Other"), line="2101"),
        lambda: acc.move_user("c1", "u1", from_team=ic.Team("L1", "Main"), to_team=ic.Team("L1", "Main")),
        lambda: acc.add_base_user("c1", P(), team="t", line=object()),
        lambda: acc.add_base_user("c1", P(), team="t", line=2101),
        lambda: acc.add_base_user("c1", P(), team="t", line="2101", invite="no"),
        lambda: acc.set_alerts("c1", ic.AlertSettings()),
        lambda: acc.set_connector("c1", ic.ConnectorSpec("netsapiens", {"k": "v"}, name=5)),
        lambda: acc.remove_user("c1", "u1", keep_lines=1),
        lambda: acc.sync_lines("c1", dry_run="yes"),
        lambda: conv.open_tasks(due=20261102),
        lambda: conv.open_tasks(due="20261102"),
        lambda: conv.open_tasks(due=datetime(2026, 11, 2, tzinfo=timezone.utc)),
        lambda: conv.reference(".."),
        lambda: conv.reference("../admin"),
    ]
    for i, case in enumerate(cases):
        with pytest.raises(ic.InvalidRequestError):
            case()
        assert t.n == 0, f"case {i} sent a request"


def test_due_date_accepts_only_yyyy_mm_dd():
    api = FakeAPI()
    api.seed_calls(1)
    conv = api.client(role="user").conversations
    assert isinstance(conv.open_tasks(due="2026-11-02"), list)
    assert isinstance(conv.open_tasks(due=date(2026, 11, 2)), list)


# ---------------------------------------------------------------------- S4: the deadline


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


def test_deadline_caps_retry_waits_and_fails_without_sleeping_first():
    clock = Clock()

    def h(r):
        if r.url.path.endswith("/auth/login"):
            return httpx.Response(200, json=tok(1))
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": {"code": "RATE_LIMITED"}})
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=clock.sleep, clock=clock,
                  deadline=40)
    with pytest.raises(ic.RateLimitError) as e:
        c.account.get_me()
    assert clock.now == 30 and e.value.retry_after == 30  # one wait fit; the second would pass the deadline


def test_deadline_stops_network_retries_with_a_timeout():
    clock = Clock()
    timeouts = []

    def h(r):
        timeouts.append(r.extensions["timeout"]["read"])
        clock.now += 25  # each attempt takes 25 s before failing
        raise httpx.ConnectError("down", request=r)
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=clock.sleep, clock=clock,
                  deadline=60, timeout=30, max_retries=10)
    with pytest.raises(ic.NetworkError) as e:
        c.login()
    assert e.value.kind == "timeout" and clock.now <= 60 + 25
    assert timeouts[0] == pytest.approx(30 * 0.5)  # one attempt's phases share the timeout
    assert all(t <= 30 * 0.5 for t in timeouts) and timeouts[-1] < timeouts[0]  # later attempts get what is left


def test_deadline_is_checked():
    for bad in (0, -1, True, "120"):
        with pytest.raises(ic.InvalidRequestError):
            ic.Client("a@example.com", "pw", deadline=bad)


# ---------------------------------------------------------------------- S5b + S5c: knobs and strictness


def test_fail_next_covers_each_failure_the_sdk_distinguishes():
    api = FakeAPI()
    api.seed_calls(1)
    me = api.client(role="user")
    api.fail_next(503, method="GET", path="/calls")
    assert len(me.conversations.calls()) == 1  # a 5xx on a read is retried
    api.fail_next(network="read_timeout", path="/calls")
    assert len(me.conversations.calls()) == 1  # so is a timeout
    api.fail_next(network="undecodable", path="/calls")
    with pytest.raises(ic.NetworkError) as e:
        me.conversations.calls()
    assert e.value.kind == "decoding"  # an unreadable answer is not retried
    api.fail_next(network="connect")
    assert len(me.conversations.calls()) == 1
    with pytest.raises(ValueError):
        api.fail_next()
    with pytest.raises(ValueError):
        api.fail_next(network="dns")


def test_strict_mode_checks_values():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    raw = httpx.Client(base_url=BASE, transport=httpx.MockTransport(api))
    lid = s.customer.teams[0].location_id
    cases = [
        ("PATCH", f"/locations/{lid}/insights-hub/config", {"monitor_all_numbers": "yes"}, None, 422),
        ("PATCH", f"/locations/{lid}/insights-hub/config", {"monitor_all_numbers": False, "zzz": 1}, None, 422),
        ("POST", f"/locations/{lid}/user-groups", {"group_name": 5}, None, 422),
        ("GET", "/calls", None, {"limit": "500"}, 400),
        ("GET", "/calls", None, {"status": "bogus"}, 400),
        ("GET", "/calls", None, {"location_id": "not-a-uuid"}, 400),
        ("GET", "/calls", None, {"date_from": "2026-11-01T00:00:00"}, 400),
        ("GET", "/calls", None, {"multi_leg": "yes"}, 400),
    ]
    for method, path, body, params, status in cases:
        r = raw.request(method, path, json=body, params=params)
        assert r.status_code == status, (path, body, params, r.text)
        assert r.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------------- N1 / N3 / N5


@pytest.mark.parametrize("payload", [{"alert_id": ".."}, {"alert_id": "../../admin?x=1#"},
                                     {"alert_id": 5, "alert": {"id": "evil"}}, {"alert_id": "a" * 129},
                                     {"alert": {"id": "a b"}}])
def test_first_alert_ids_are_plain(payload):
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_first_alert_event(payload)


def test_links_carry_only_plain_ids():
    api = FakeAPI()
    api._call_rows.append({"id": "../x", "call_date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    b = api.client(role="user").conversations.calls()[0]
    assert b.id == "../x" and b.link is None
    assert ic.parse_first_alert_event({"alert_id": "fa_123-x"}).alert_id == "fa_123-x"


def test_find_survives_a_cause_that_is_not_an_exception():
    class W(Exception):
        cause = "oops"
    assert ic.AccountError("s", None, W()).find(ic.ConflictError) is None


def test_fake_surface_is_small_and_transport_is_refused():
    api = FakeAPI()
    with pytest.raises(ic.InvalidRequestError):
        api.client(transport=httpx.HTTPTransport())
    with pytest.raises(ic.InvalidRequestError):
        api.client(role="superuser")
    public = {n for n in dir(api) if not n.startswith("_")}
    assert public == {"client", "new_api_key", "seed_customer", "seed_calls", "connector_outcome", "fail_next", "fail_write",
                      "settle_connector",
                      "network_down", "rate_limit", "expire_access_tokens", "requests", "writes", "writes_since",
                      "count", "reset_log", "auth_log", "products", "numbers", "fa_numbers", "ih_numbers",
                      "group_members", "filter_dates", "user_key", "revoke_key"}
