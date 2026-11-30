"""Final 0.3.0 cross-language rules: whole-value patterns, depth limit, plain event ids, the "unknown"
prefix, top-level body types, sign-in retries, secrets kept out of traceback locals, masked webhook URLs."""
from __future__ import annotations

import json
import traceback
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.receiver import delivery_key
from intelligence_cloud.testing import FakeAPI

SAMPLE = json.loads((Path(__file__).resolve().parents[2] / "examples" / "after-call-sample.json").read_text())
LID = "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02"


class Count:
    def __init__(self):
        self.n = 0

    def __call__(self, r):
        self.n += 1
        raise httpx.ConnectError("down", request=r)


def offline():
    t = Count()
    return ic.Client("a@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None, max_retries=0), t


# ---------------------------------------------------------------------- 1. whole-value patterns


@pytest.mark.parametrize("bad", ["a\n", "a\r", " a", "a ", "﻿a", "a\u0085"])
def test_an_id_with_a_trailing_newline_or_space_is_refused_with_no_request(bad):
    c, t = offline()
    for call in (lambda: c.users.deactivate_company_user("c1", bad), lambda: c.companies.deactivate_company(bad),
                 lambda: c.accounts.get_customer(bad), lambda: c.intelligence.set_first_alert_webhook(bad, None),
                 lambda: c.intelligence.get_call(bad), lambda: c.conversations.reference(bad)):
        with pytest.raises(ic.InvalidRequestError):
            call()
    assert t.n == 0
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_first_alert_event({"alert_id": bad})


def test_retry_after_and_dates_need_the_whole_value():
    from intelligence_cloud.client import parse_retry_after
    assert parse_retry_after("5\n") is None and parse_retry_after("5") == 5.0
    c, t = offline()
    with pytest.raises(ic.InvalidRequestError):
        c.conversations.open_tasks(due="2026-11-02\n")
    assert t.n == 0


# ---------------------------------------------------------------------- 2. depth


def nested(depth, leaf):
    """A First Alert body whose deepest object sits at ``depth`` (the top-level object is depth 1)."""
    value = leaf
    for _ in range(depth - 1):
        value = {"x": value}
    return {"alert_id": "fa-deep", "payload": value} if depth > 1 else dict(leaf, alert_id="fa-deep")


def test_depth_64_is_accepted_and_65_refused():
    ok, deep = nested(63, {}), nested(64, {})  # payload adds one level: 64 and 65 in all
    assert ic.parse_first_alert_event(json.dumps(ok)).alert_id == "fa-deep"
    for body in (deep, json.dumps(deep), json.dumps(deep).encode()):
        with pytest.raises(ic.WebhookPayloadError):
            ic.parse_first_alert_event(body)
        with pytest.raises(ic.WebhookPayloadError):
            ic.Deduplicator().seen(body)
    ac = json.loads(json.dumps(SAMPLE))
    ac["summary"]["text"] = nested(64, {})
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_after_call_event(json.dumps(ac))


def test_very_deep_bodies_fail_cleanly_without_recursion_errors():
    text = '{"alert_id": "fa-deep", "p": ' + "[" * 5000 + "]" * 5000 + "}"
    for parse in (ic.parse_first_alert_event, ic.parse_after_call_event, ic.Deduplicator().seen):
        with pytest.raises(ic.WebhookPayloadError):
            parse(text)
    value: dict = {}
    for _ in range(5000):
        value = {"x": value}
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_first_alert_event({"alert_id": "fa-deep", "p": value})


# ---------------------------------------------------------------------- 3 + 4. event ids and the prefix


@pytest.mark.parametrize("bad", ["", "..", "a/b", "a\n", " a"])
def test_event_ids_used_as_keys_must_be_plain(bad):
    for field in ("call_id", "location_id"):
        e = json.loads(json.dumps(SAMPLE))
        if field == "call_id":
            e["call"]["id"] = bad
        else:
            e["location_id"] = bad
        with pytest.raises(ic.WebhookPayloadError):
            ic.parse_after_call_event(json.dumps(e))
        with pytest.raises(ic.WebhookPayloadError):
            delivery_key(json.dumps(e))


def test_an_event_without_a_string_type_has_the_unknown_prefix():
    assert delivery_key('{"version": "2.0", "data": 1}').startswith("unknown:")
    assert delivery_key('{"type": 5, "data": 1}').startswith("unknown:")
    assert delivery_key('{"type": "something_new"}').startswith("something_new:")


# ---------------------------------------------------------------------- 5. top-level body types


@pytest.mark.parametrize("bad", [123, "5", None, 1.5])
def test_top_level_body_types_are_checked_before_sending(bad):
    c, t = offline()
    with pytest.raises(ic.InvalidRequestError):
        c.intelligence.set_after_call_webhook(LID, "https://hooks.example.com/ic/" + "x" * 32, enabled=bad)
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.save_after_call_webhook(LID, {"webhook_url": "https://hooks.example.com/x", "enabled": bad})
    with pytest.raises(ic.InvalidRequestError):
        c.insights_hub.update_insights_hub_config(LID, {"monitor_all_numbers": bad if bad is not None else "yes"})
    assert t.n == 0


def test_allowed_values_are_left_to_the_platform():
    # No client-side enum check: a value the spec does not list still reaches the request.
    api = FakeAPI(strict=False)
    s = api.seed_customer(people=False)
    api.client(role="admin").connectors.create_connector(
        s.customer.teams[0].location_id, {"name": "x", "type": "examplepbx", "config": {"host": "pbx.example.com"}},
        wait=False)
    assert api.requests[-1].body["type"] == "examplepbx"


# ---------------------------------------------------------------------- 6. sign-in retries


@pytest.mark.parametrize("cls", [httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError])
def test_sign_in_is_not_retried_after_the_request_left(cls):
    sent = []

    def h(r):
        sent.append(r.url.path)
        raise cls("hung", request=r)
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=lambda s: None, deadline=2)
    with pytest.raises(ic.NetworkError):
        c.login()
    assert sent == ["/api/v1/auth/login"]


def test_sign_in_is_retried_after_a_5xx_and_a_connection_that_never_opened():
    state = {"n": 0}

    def h(r):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(503, json={})
        if state["n"] == 2:
            raise httpx.ConnectError("refused", request=r)
        return httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "expires_in": 900,
                                         "user": {"id": "u", "role": "frontline_user"}})
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=lambda s: None)
    c.login()
    assert state["n"] == 3


# ---------------------------------------------------------------------- 7. secrets in traceback locals

PASSWORD, REFRESH, CONN_KEY, HOOK_TOKEN = "pw-SECRET-7f3a", "rt-SECRET-91bc", "KEY-SECRET-55aa", "hooktoken0123456789abcdef0123456789ab"


def locals_text(exc: BaseException) -> str:
    return "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


def assert_clean(exc):
    text = locals_text(exc)
    for secret in (PASSWORD, REFRESH, CONN_KEY, HOOK_TOKEN):
        assert secret not in text, secret


def test_no_secret_in_traceback_locals_for_sign_in_renewal_connector_and_webhook():
    def failing_login(r):
        return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "bad"}})
    c = ic.Client("a@example.com", PASSWORD, transport=httpx.MockTransport(failing_login), sleep=lambda s: None)
    with pytest.raises(ic.AuthError) as e:
        c.login()
    assert_clean(e.value)

    def renewal(r):
        if r.url.path.endswith("/auth/refresh"):
            return httpx.Response(502, json={})
        if r.url.path.endswith("/auth/login"):
            return httpx.Response(401, json={})
        return httpx.Response(401, json={})
    c = ic.Client("a@example.com", PASSWORD, transport=httpx.MockTransport(renewal), sleep=lambda s: None,
                  token_store=ic.MemoryTokenStore(ic.Tokens("A-SECRET", REFRESH, expires_at=0)))
    with pytest.raises(ic.AuthError) as e:
        c.account.get_me()
    assert_clean(e.value)

    api = FakeAPI(connector_outcome="error")
    s = api.seed_customer(people=False)
    with pytest.raises(ic.AccountError) as e:
        api.client(role="admin").accounts.add_team(
            s.customer, ic.TeamSpec("Riverbend - East", "9 Lake St", "Springfield", "IL", "US", "62702",
                                    "service-providers"),
            ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "east.example.com", CONN_KEY))
    assert_clean(e.value)

    api = FakeAPI()
    s = api.seed_customer(people=False)
    admin = api.client(role="admin")
    api.fail_next(422, path=r"/locations/[^/]+/after-call/automation")
    with pytest.raises(ic.ValidationError) as e:
        admin.intelligence.set_after_call_webhook(s.customer.teams[0].location_id,
                                                  "https://hooks.example.com/ic/" + HOOK_TOKEN)
    assert_clean(e.value)


# ---------------------------------------------------------------------- 8. masked webhook URLs in the log


def test_the_fake_log_hides_webhook_paths():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    lid = s.customer.teams[0].location_id
    admin = api.client(role="admin")
    admin.intelligence.set_after_call_webhook(lid, "https://hooks.example.com/ic/" + HOOK_TOKEN)
    admin.intelligence.set_first_alert_webhook(lid, "https://hooks.example.com/fa/" + HOOK_TOKEN)
    text = repr(api.requests)
    assert HOOK_TOKEN not in text and "https://hooks.example.com/***" in text
