"""0.3.0 policies: input checks before any request, the retry policy, the error tree, the client
signature, AccountError.find and the Deduplicator rule."""
from __future__ import annotations

import inspect
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic

from .test_client import UID, login_ok, make, token_body

SAMPLE = Path(__file__).resolve().parents[2] / "examples" / "after-call-sample.json"


# ---------------------------------------------------------------------- the error tree (copy this table)

ERROR_TREE = [
    # (class, parent)
    ("ApiError", "IntelligenceCloudError"),
    ("AuthError", "ApiError"),
    ("MfaRequiredError", "AuthError"),
    ("PasswordExpiredError", "AuthError"),
    ("ApiKeyNotAllowedError", "ApiError"),
    ("NotFoundError", "ApiError"),
    ("ConflictError", "ApiError"),
    ("ValidationError", "ApiError"),
    ("RateLimitError", "ApiError"),
    ("NetworkError", "ApiError"),
    ("InvalidRequestError", "IntelligenceCloudError"),
    ("WrongLoginError", "IntelligenceCloudError"),
    ("FrontlineRequiredError", "WrongLoginError"),
    ("ConnectorError", "IntelligenceCloudError"),
    ("ConnectorTimeoutError", "ConnectorError"),
    ("ExtensionMappingError", "IntelligenceCloudError"),
    ("AccountError", "IntelligenceCloudError"),
    ("WebhookPayloadError", "IntelligenceCloudError"),
    ("PayloadTooLargeError", "WebhookPayloadError"),
    ("WebhookSignatureError", "IntelligenceCloudError"),
]
# Python only: these are also ValueErrors.
ALSO_VALUE_ERROR = ["InvalidRequestError", "WebhookPayloadError"]


@pytest.mark.parametrize("name,parent", ERROR_TREE)
def test_error_tree(name, parent):
    cls, base = getattr(ic, name), getattr(ic, parent)
    assert issubclass(cls, base)
    assert issubclass(cls, ic.IntelligenceCloudError)


def test_error_tree_is_complete_and_value_errors():
    exported = {n for n in ic.__all__ if n.endswith("Error") and isinstance(getattr(ic, n), type)}
    assert exported == {n for n, _ in ERROR_TREE} | {"IntelligenceCloudError"}
    for n in ALSO_VALUE_ERROR:
        assert issubclass(getattr(ic, n), ValueError)


def test_api_error_fields():
    e = ic.ConflictError(409, "CONFLICT", "server text 5555550142", "req-1", public_message="ours")
    assert e.server_message == e.message == "server text 5555550142"
    assert (e.status, e.code, e.request_id, e.public_message) == (409, "CONFLICT", "req-1", "ours")
    assert "5555550142" not in str(e)
    m = ic.MfaRequiredError()
    assert m.code == "mfa_required" and "Use an API key instead" in str(m) and isinstance(m, ic.AuthError)
    t = ic.ConnectorTimeoutError({"id": "c1", "status": "connecting"}, 600)
    assert isinstance(t, ic.ConnectorError) and t.connector_id == "c1" and t.status == "connecting"


def test_account_error_find():
    conflict = ic.ConflictError(409, "CONFLICT", "x", extensions=["2101"])
    err = ic.AccountError("line", None, ic.ExtensionMappingError("u1", conflict))
    assert err.find(ic.ConflictError) is conflict
    assert err.find(ic.ExtensionMappingError).user_id == "u1"
    assert err.find(ic.ApiError) is conflict and err.find(ic.RateLimitError) is None
    assert ic.AccountError("s", None, ic.InvalidRequestError("bad")).find(ic.ConflictError) is None


# ---------------------------------------------------------------------- A4: the client signature


def test_client_takes_email_and_password_first():
    c = ic.Client("someone@example.com", "pw")
    assert c._email == "someone@example.com" and c._password == "pw"
    params = list(inspect.signature(ic.Client.__init__).parameters.values())[1:]
    assert [p.name for p in params[:2]] == ["email", "password"]
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params[2:])
    with pytest.raises(TypeError):
        ic.Client("someone@example.com", "pw", "https://app.example.com/api/v1")  # type: ignore[misc]


# ---------------------------------------------------------------------- A1: checks before any request


class Down:
    """A transport that fails every request, and counts them."""

    def __init__(self):
        self.n = 0

    def __call__(self, request):
        self.n += 1
        raise httpx.ConnectError("down", request=request)


def down_client():
    t = Down()
    return ic.Client("someone@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None,
                     max_retries=0), t


def _bad_calls(c):
    now = datetime.now(timezone.utc)
    conv, acc = c.conversations, c.accounts
    person = ic.PersonSpec("x@example.com", "A", "B")
    team = ic.TeamSpec("Riverbend - Main", "1 River Rd", "Springfield", "IL", "US", "62701", "service-providers")
    return [
        lambda: conv.calls(since=now - timedelta(days=40)),
        lambda: conv.calls(limit=500),
        lambda: conv.calls(number="5555550142", search="billing"),
        lambda: conv.calls(day=date(2026, 11, 2), since=now),
        lambda: conv.calls(team=""),
        lambda: conv.alerts(status="open"),
        lambda: conv.alerts(limit=0),
        lambda: conv.brief(""),
        lambda: conv.transcript(None),  # type: ignore[arg-type]
        lambda: conv.recording_link(""),
        lambda: conv.caller_history("5555550142", limit=51),
        lambda: conv.caller_history(""),
        lambda: conv.open_tasks(due="tomorrow"),
        lambda: conv.alert(""),
        lambda: conv.team_view(None),  # type: ignore[arg-type]
        lambda: conv.topics(since=now - timedelta(days=60)),
        lambda: acc.create_customer("not a spec"),  # type: ignore[arg-type]
        lambda: acc.create_customer(ic.CustomerSpec("Riverbend Auto Group", person, team)),  # no phone
        lambda: acc.create_customer(ic.CustomerSpec(
            "Riverbend Auto Group", ic.PersonSpec("x@example.com", "A", "B", phone_number="+15555550100"), team,
            alerts=ic.AlertSettings(low_sentiment=ic.AlertSetting(sentiment_below=0)))),
        lambda: acc.get_customer(""),
        lambda: acc.add_team("company-1", team, None),  # type: ignore[arg-type]
        lambda: acc.set_alerts("company-1", None),  # type: ignore[arg-type]
        lambda: acc.set_connector("company-1", "netsapiens"),  # type: ignore[arg-type]
        lambda: acc.add_base_user("company-1", person, team="t", line=""),
        lambda: acc.add_base_user("company-1", "x@example.com", team="t", line="2101"),  # type: ignore[arg-type]
        lambda: acc.add_base_manager("company-1", person, teams=[]),
        lambda: acc.add_integration_user("company-1", ic.PersonSpec("x@example.com", "A", "B", auth_method="sso")),
        lambda: acc.change_license("company-1", "u1", "manager"),
        lambda: acc.move_user("company-1", "u1", from_team="t", to_team="t"),
        lambda: acc.change_line("company-1", "u1", "2101", "2101"),
        lambda: acc.remove_user("company-1", ""),
        lambda: acc.list_members("company-1", license="everyone"),
        lambda: acc.send_invitations("company-1", user_ids="u1"),  # type: ignore[arg-type]
        lambda: acc.activate_alerts(""),
        lambda: acc.offboard_customer(None),  # type: ignore[arg-type]
    ]


def test_bad_input_raises_before_any_request():
    c, t = down_client()
    for i, call in enumerate(_bad_calls(c)):
        with pytest.raises(ic.InvalidRequestError):
            call()
        assert t.n == 0, f"case {i} sent a request"


# ---------------------------------------------------------------------- A2: the retry policy


def test_sign_in_retries_a_503_and_a_network_failure():
    state = {"n": 0}

    def h(r):
        if r.url.path.endswith("/auth/login"):
            state["n"] += 1
            if state["n"] == 1:
                return httpx.Response(503, json={"error": {"code": "UNAVAILABLE"}})
            if state["n"] == 2:
                raise httpx.ConnectError("down", request=r)
            return login_ok(r)
        return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user"}})
    c, t, sleeps = make(h)
    c.account.get_me()
    assert state["n"] == 3 and len(sleeps) == 2


def test_sign_in_429_longer_than_the_wait_fails_at_once():
    def h(r):
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"error": {"code": "RATE_LIMITED"}})
    c, t, sleeps = make(h)
    with pytest.raises(ic.RateLimitError) as e:
        c.login()
    assert sleeps == [] and e.value.retry_after == 120 and len(t.requests) == 1


def test_sign_in_429_within_the_wait_waits_retry_after_once():
    state = {"n": 0}

    def h(r):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "5"}, json={})
        return login_ok(r)
    c, t, sleeps = make(h)
    c.login()
    assert sleeps == [5.0]


def test_reads_retry_5xx_up_to_max_retries_and_creates_do_not():
    def h(r):
        if r.url.path.endswith("/auth/login"):
            return login_ok(r)
        return httpx.Response(503, json={"error": {"code": "UNAVAILABLE"}})
    c, t, sleeps = make(h, max_retries=3)
    with pytest.raises(ic.ApiError) as e:
        c.account.get_me()
    assert e.value.status == 503 and len([r for r in t.requests if r.url.path.endswith("/me")]) == 4
    assert len(sleeps) == 3 and all(s <= 8 * 1.5 for s in sleeps)
    with pytest.raises(ic.ApiError):
        c.companies.create_company(UID, {"company_name": "Riverbend Auto Group", "primary_admin_contact_name": "A",
                                         "primary_admin_contact_email": "a@example.com",
                                         "primary_admin_contact_phone": "+15555550100"})
    assert len([r for r in t.requests if r.method == "POST" and r.url.path.endswith("/companies")]) == 1


def test_user_create_retries_with_the_same_idempotency_key():
    keys = []

    def h(r):
        if r.url.path.endswith("/auth/login"):
            return login_ok(r)
        keys.append(r.headers["Idempotency-Key"])
        if len(keys) == 1:
            return httpx.Response(503, json={})
        return httpx.Response(201, json={"data": {"type": "company_user", "attributes": {"id": UID}}})
    c, t, sleeps = make(h)
    c.users.create_company_user(UID, {"email": "a@example.com", "first_name": "A", "last_name": "B",
                                      "role": "frontline_user"})
    assert len(keys) == 2 and keys[0] == keys[1]


def test_renewal_retries_only_a_request_that_never_left():
    sent = []

    def h(r):
        p = r.url.path
        if p.endswith("/auth/login"):
            sent.append("login")
            return httpx.Response(200, json=token_body(9))
        if p.endswith("/auth/refresh"):
            sent.append("refresh")
            if sent.count("refresh") == 1:
                raise httpx.ConnectError("no route", request=r)  # never reached the server: retried
            if sent.count("refresh") == 2:
                raise httpx.ReadTimeout("slow", request=r)  # may have been used: not sent again
            return httpx.Response(200, json=token_body(2))
        if r.headers["Authorization"] == "Bearer A1":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user"}})
    c, t, sleeps = make(h, token_store=ic.MemoryTokenStore(ic.Tokens("A1", "R1", expires_at=0)))
    c.account.get_me()
    assert sent == ["refresh", "refresh", "login"]


# ---------------------------------------------------------------------- C: the Deduplicator


def test_deduplicator_rule():
    body = json.loads(SAMPLE.read_text())
    d = ic.Deduplicator()
    raw = json.dumps(body).encode()
    assert d.seen(raw) is False
    assert d.seen(raw) is False  # seen() only checks: nothing is recorded until remember()
    d.remember(raw)
    assert d.seen(raw) is True  # identical re-delivery
    assert d.seen(ic.parse_after_call_event(raw)) is True  # the same delivery, parsed
    assert d.seen(json.dumps(body, indent=2, sort_keys=True)) is True  # formatting does not matter
    assert d.seen("\ufeff" + json.dumps(body)) is True and d.seen(b"\xef\xbb\xbf" + raw) is True  # a BOM
    newer = json.loads(json.dumps(body))
    newer["summary"]["text"] = "Updated summary."
    assert d.seen(newer) is False  # same call, newer data: never dropped
    assert ic.upsert_key(newer) == body["call"]["id"] == d.upsert_key(raw)
    other = json.loads(json.dumps(body))
    other["call"]["id"] = "0193b6d0-0000-7a3b-8c4d-000000000002"
    assert d.seen(other) is False  # different call
    alert = {"alert_id": "0193b6e1-1e2f-7a3b-8c4d-5e6f7a8b9c02", "rule_name": "Upset Customer"}
    d.remember(alert)
    assert d.seen(json.dumps(alert)) is True and ic.upsert_key(alert) == alert["alert_id"]


def test_an_id_alone_is_refused():
    d = ic.Deduplicator()
    for bare in (json.loads(SAMPLE.read_text())["call"]["id"], "0193b6e1-alert"):
        with pytest.raises(ic.InvalidRequestError) as e:
            d.seen(bare)
        assert "seen(event)" in str(e.value)
        with pytest.raises(ic.InvalidRequestError):
            d.remember(bare)
    assert not hasattr(d, "is_duplicate")


def test_a_failed_store_is_processed_again_on_retry():
    """The receiver pattern: if seen -> 2xx; upsert; remember; 2xx. A storage failure answers 5xx unremembered."""
    d = ic.Deduplicator()
    stored, fail = {}, {"next": True}

    def receive(body: bytes) -> int:
        ev = ic.parse_after_call_event(body)
        if d.seen(ev):
            return 204
        try:
            if fail["next"]:
                fail["next"] = False
                raise OSError("disk full")
            stored[ic.upsert_key(ev)] = ev.raw
        except OSError:
            return 503
        d.remember(ev)
        return 204
    raw = SAMPLE.read_bytes()
    assert receive(raw) == 503 and stored == {}  # the store failed: not remembered
    assert receive(raw) == 204 and len(stored) == 1  # the sender's retry is processed
    first = dict(next(iter(stored.values())))
    assert receive(raw) == 204 and next(iter(stored.values())) == first  # exact re-delivery skipped
    newer = json.loads(raw)
    newer["summary"]["text"] = "The refund was approved."
    assert receive(json.dumps(newer).encode()) == 204
    assert next(iter(stored.values()))["summary"]["text"] == "The refund was approved."  # newer data replaces


def test_deduplicator_uses_a_shared_store():
    class Shared:
        def __init__(self):
            self.keys = set()

        def has(self, key):
            return key in self.keys

        def add(self, key):
            self.keys.add(key)
    store = Shared()
    a, b = ic.Deduplicator(store=store), ic.Deduplicator(store=store)
    raw = SAMPLE.read_bytes()
    a.remember(raw)
    assert b.seen(raw) is True
