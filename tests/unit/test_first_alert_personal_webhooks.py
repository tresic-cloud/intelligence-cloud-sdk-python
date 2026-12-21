"""First Alert on the webhook model (IDB-3508; platform IDB-3067, design Appendix B): the fired rules,
the restricted body and the recipient in First Alert and After Call events, the personal webhook routes,
422 WEBHOOK_OWNER_NOT_ELIGIBLE, and the deprecation of the First Alert configuration's webhook methods."""
from __future__ import annotations

import copy
import json
import warnings

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.receiver import _canonical_hash, delivery_key
from intelligence_cloud.testing import FAKE_API_KEY

LID = "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02"
UID = "0193b6c2-8b2f-7a51-b0e4-1c8f3d5e7a03"
WID = "0193f1c2-0a1b-7c2d-8e3f-4a5b6c7d8e90"
ALERT = "0195a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
CALL = "0195a1b2-0000-7e5f-8a9b-0c1d2e3f4a5c"
COMPANY = "41aa0000-0000-7000-8000-000000000001"
CONNECTOR = "c09d0000-0000-7000-8000-000000000002"
RULE_1 = "0195a1b2-1111-7e5f-8a9b-0c1d2e3f4a5d"
RULE_2 = "0195a1b2-2222-7e5f-8a9b-0c1d2e3f4a5e"
NEW_SECRET = "whsec_" + "A" * 43 + "="

# Design Appendix B: a First Alert event sent to a personal webhook (ids made concrete).
PERSONAL_FA = {
    "version": "1.0",
    "type": "first_alert_triggered",
    "is_test": False,
    "timestamp": "2026-12-18T09:00:00Z",
    "recipient": {"user_id": UID},
    "location": {"id": LID, "company_id": COMPANY, "connector_id": CONNECTOR},
    "alert": {
        "id": ALERT, "status": "open", "created_at": "2026-12-18T09:00:00Z",
        "link": f"https://app.partner.example.com/first-alert-copilot/alerts/{ALERT}",
        "rule_name": "Unhappy customer",
        "rules": [
            {"id": RULE_1, "name": "Unhappy customer", "priority": "high",
             "matched": ["Sentiment < -40", 'Keyword = "cancel"']},
            {"id": RULE_2, "name": "Cancellation", "priority": "medium", "matched": ['Keyword = "cancel"']},
        ],
    },
    "call": {
        "id": CALL, "caller_name": "Jane Doe", "caller_number": "+15551234567",
        "callee_name": "Front desk", "callee_number": "201",
        "direction": "inbound", "duration_seconds": 312, "started_at": "2026-12-18T08:52:10Z",
    },
    "sentiment": {"label": "negative", "score": -55},
    "summary": {"subject": "Billing complaint", "text": "The caller asked to cancel."},
    "keywords": ["cancel", "refund"],
    "topics": ["Billing"],
}

# Design Appendix B: the same event for a company whose email content policy is restricted.
RESTRICTED_FA = {
    "version": "1.0",
    "type": "first_alert_triggered",
    "is_test": False,
    "content": "restricted",
    "timestamp": "2026-12-18T09:00:00Z",
    "recipient": {"user_id": UID},
    "location": {"id": LID, "company_id": COMPANY, "connector_id": CONNECTOR},
    "alert": {
        "id": ALERT, "status": "open", "created_at": "2026-12-18T09:00:00Z",
        "link": f"https://app.partner.example.com/first-alert-copilot/alerts/{ALERT}",
        "rule_name": "Unhappy customer",
        "rules": [{"id": RULE_1, "name": "Unhappy customer", "priority": "high"}],
    },
    "call": {"id": CALL, "direction": "inbound", "duration_seconds": 312, "started_at": "2026-12-18T08:52:10Z"},
}

# The location body is the personal one without recipient.
LOCATION_FA = {k: v for k, v in PERSONAL_FA.items() if k != "recipient"}

# The shape the parser read before First Alert moved onto the webhook model.
OLD_FA = {"alert_id": ALERT, "rule_name": "Customer Threat", "location_id": LID, "call_id": CALL,
          "timestamp": "2026-11-02T16:46:12Z"}

AFTER_CALL = {
    "version": "1.0", "type": "end_of_call_summary", "is_test": False, "location_id": LID,
    "timestamp": "2026-11-02T16:46:12Z",
    "call": {"id": CALL, "caller_name": "Morgan Diaz", "caller_number": "+15555550142", "call_type": "inbound",
             "duration_seconds": 284, "call_date": "2026-11-02"},
    "summary": {"text": "Car not ready.", "sentiment": "negative"},
    "location": {"id": LID, "company_id": COMPANY, "connector_id": CONNECTOR},
}


# ---------------------------------------------------------------------- First Alert events


def test_personal_first_alert_body_parses_every_new_field():
    ev = ic.parse_first_alert_event(json.dumps(PERSONAL_FA))
    # What the parser has always read, unchanged.
    assert (ev.alert_id, ev.rule, ev.location_id, ev.call_id) == (ALERT, "Unhappy customer", LID, CALL)
    assert ev.timestamp is not None and ev.timestamp.isoformat() == "2026-12-18T09:00:00+00:00"
    assert ev.is_test is False and ev.raw == PERSONAL_FA
    # The fired rules, highest priority first, as sent.
    assert ev.rules == [
        ic.FirstAlertRule(id=RULE_1, name="Unhappy customer", priority="high",
                          matched=["Sentiment < -40", 'Keyword = "cancel"']),
        ic.FirstAlertRule(id=RULE_2, name="Cancellation", priority="medium", matched=['Keyword = "cancel"']),
    ]
    assert ev.content == "full" and ev.restricted is False
    assert ev.recipient == ic.EventRecipient(user_id=UID)
    # Printing still shows only the alert id and time: no rule, recipient or call content.
    assert repr(ev) == f"FirstAlertEvent(alert_id='{ALERT}', timestamp='2026-12-18T09:00:00+00:00')"
    assert "Jane" not in str(ev) and UID not in str(ev)


def test_restricted_first_alert_body():
    ev = ic.parse_first_alert_event(json.dumps(RESTRICTED_FA).encode())
    assert ev.content == "restricted" and ev.restricted is True
    assert ev.rule == "Unhappy customer" and ev.alert_id == ALERT and ev.call_id == CALL
    assert ev.rules == [ic.FirstAlertRule(id=RULE_1, name="Unhappy customer", priority="high", matched=[])]
    assert ev.recipient == ic.EventRecipient(user_id=UID)


def test_location_first_alert_body_has_no_recipient():
    ev = ic.parse_first_alert_event(LOCATION_FA)
    assert ev.recipient is None
    assert ev.content == "full" and len(ev.rules) == 2 and ev.location_id == LID


def test_old_first_alert_shape_parses_as_before():
    ev = ic.parse_first_alert_event(json.dumps(OLD_FA))
    assert (ev.alert_id, ev.rule, ev.location_id, ev.call_id) == (ALERT, "Customer Threat", LID, CALL)
    assert ev.timestamp.isoformat() == "2026-11-02T16:46:12+00:00"
    assert ev.rules == [] and ev.recipient is None and ev.content == "full" and ev.restricted is False
    assert ev.raw == OLD_FA
    # The duplicate key is the alert id and a hash of the whole body, as before.
    assert delivery_key(ev) == f"first_alert:{ALERT}:{_canonical_hash(OLD_FA)}"
    assert ic.upsert_key(json.dumps(OLD_FA)) == ALERT
    # Positional construction keeps its order: the new fields come after raw.
    assert ic.FirstAlertEvent(ALERT, "r", LID, CALL, None, True, {"a": 1}).raw == {"a": 1}


def test_odd_rule_entries_are_skipped_or_read_as_none():
    body = copy.deepcopy(PERSONAL_FA)
    body["alert"]["rules"] = [
        "not an object", None,
        {"id": 7, "name": "", "priority": None, "matched": ["ok", 3, None]},
        {"name": "Only a name"},
    ]
    ev = ic.parse_first_alert_event(body)
    assert ev.rules == [ic.FirstAlertRule(id=None, name=None, priority=None, matched=["ok"]),
                        ic.FirstAlertRule(id=None, name="Only a name", priority=None, matched=[])]
    body["alert"]["rules"] = {"not": "a list"}
    assert ic.parse_first_alert_event(body).rules == []


def test_odd_recipient_and_content_values():
    for recipient in ({}, {"user_id": 5}, {"user_id": "a/b"}, "u", None):
        body = dict(PERSONAL_FA, recipient=recipient)
        assert ic.parse_first_alert_event(body).recipient is None
    for content, expected in ((None, "full"), (3, "full"), ("full", "full"), ("restricted", "restricted"),
                              ("summary_only", "summary_only")):
        ev = ic.parse_first_alert_event(dict(PERSONAL_FA, content=content))
        assert ev.content == expected and ev.restricted is (expected == "restricted")


def test_dedup_of_first_alert_bodies_is_unchanged():
    dedup = ic.Deduplicator()
    raw = json.dumps(PERSONAL_FA).encode()
    assert not dedup.seen(raw)
    dedup.remember(raw)
    assert dedup.seen(ic.parse_first_alert_event(raw))
    assert not dedup.seen(RESTRICTED_FA)            # a different body is a different delivery


# ---------------------------------------------------------------------- After Call events


def test_personal_after_call_event_carries_recipient():
    ev = ic.parse_after_call_event(json.dumps(dict(AFTER_CALL, recipient={"user_id": UID})))
    assert isinstance(ev, ic.AfterCallEvent)
    assert ev.recipient == ic.EventRecipient(user_id=UID)
    assert ev.content == "full" and ev.restricted is False
    assert ev.raw["recipient"] == {"user_id": UID}


def test_restricted_after_call_event():
    body = {k: v for k, v in AFTER_CALL.items() if k != "summary"}
    body["call"] = {k: v for k, v in AFTER_CALL["call"].items() if k not in ("caller_name", "caller_number")}
    ev = ic.parse_after_call_event(dict(body, content="restricted", recipient={"user_id": UID}))
    assert ev.content == "restricted" and ev.restricted is True
    assert ev.summary is None and ev.call.caller_name is None and ev.call.caller_number is None
    assert ev.recipient == ic.EventRecipient(user_id=UID)


def test_location_after_call_event_is_unchanged():
    ev = ic.parse_after_call_event(AFTER_CALL)
    assert ev.recipient is None and ev.content == "full"
    assert ev.raw == AFTER_CALL
    assert delivery_key(ev) == f"end_of_call_summary:{LID}:{CALL}:{_canonical_hash(AFTER_CALL)}"


# ---------------------------------------------------------------------- personal webhook routes


def _hook(owner):
    return {"id": WID, "owner": owner, "url": "https://hooks.example.com/me/abc", "events": ["first_alert_triggered"],
            "enabled": True, "receiver_drops_duplicates": False, "signing_secret_last4": "Qx9a",
            "created_at": "2026-12-21T09:00:00Z", "updated_at": "2026-12-21T09:00:00Z"}


def api(log, overrides=None):
    overrides = overrides or {}
    user_hook = _hook({"type": "user", "user_id": UID})

    def h(r: httpx.Request) -> httpx.Response:
        p = r.url.path.replace("/api/v1", "")
        body = json.loads(r.content) if r.content else None
        log.append((r.method, p, body, r.headers.get("Authorization")))
        if (r.method, p) in overrides:
            return overrides[(r.method, p)](r)
        if p == "/auth/login":
            return httpx.Response(200, json={"access_token": "T1", "refresh_token": "R1", "expires_in": 900,
                                             "user": {"id": UID, "role": "frontline_user"}})
        x = {"internal_note": "never passed on"}
        if r.method == "GET" and p in (f"/locations/{LID}/users/{UID}/webhooks", "/me/webhooks"):
            return httpx.Response(200, json={"data": [dict(user_hook, **x)]})
        if r.method == "POST" and p in (f"/locations/{LID}/users/{UID}/webhooks", "/me/webhooks"):
            created = dict(user_hook, **x, url=body["url"], events=body["events"], signing_secret=NEW_SECRET,
                           signing_secret_last4=NEW_SECRET[-4:])
            return httpx.Response(201, json={"data": created}, headers={"Location": f"/api/v1/webhooks/{WID}",
                                                                         "Cache-Control": "no-store"})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": p}})
    return h


def key_client(log, overrides=None):
    return ic.Client(api_key=FAKE_API_KEY, transport=httpx.MockTransport(api(log, overrides)), sleep=lambda s: None)


def person_client(log, overrides=None):
    """A signed-in person (the only kind of caller /me/webhooks accepts)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return ic.Client(email="frontline@example.com", password="pw",
                         transport=httpx.MockTransport(api(log, overrides)), sleep=lambda s: None)


@pytest.fixture
def log():
    return []


def test_admin_lists_and_creates_a_persons_webhooks(log):
    c = key_client(log)
    hooks = ic.unwrap(c.webhooks.list_user_webhooks(LID, UID))
    assert log[-1][:2] == ("GET", f"/locations/{LID}/users/{UID}/webhooks")
    assert hooks == [_hook({"type": "user", "user_id": UID})]       # an undocumented field is dropped
    out = c.webhooks.create_user_webhook(LID, UID, {"url": "https://hooks.example.com/me/new",
                                                    "events": ["first_alert_triggered"]})
    assert log[-1][:3] == ("POST", f"/locations/{LID}/users/{UID}/webhooks",
                           {"url": "https://hooks.example.com/me/new", "events": ["first_alert_triggered"]})
    hook = ic.unwrap(out)
    assert hook["signing_secret"] == NEW_SECRET and hook["owner"] == {"type": "user", "user_id": UID}
    for printed in (repr(out), str(out), repr(hook), str(hook)):
        assert NEW_SECRET not in printed and "/me/new" not in printed


def test_a_person_lists_and_creates_their_own_webhooks(log):
    c = person_client(log)
    hooks = ic.unwrap(c.webhooks.list_my_webhooks())
    assert log[-1][:2] == ("GET", "/me/webhooks") and log[-1][3] == "Bearer T1"
    assert hooks[0]["owner"]["type"] == "user" and "internal_note" not in hooks[0]
    assert "/me/abc" not in repr(hooks)
    out = c.webhooks.create_my_webhook({"url": "https://hooks.example.com/me/mine", "events": ["end_of_call_summary"],
                                        "receiver_drops_duplicates": True})
    assert log[-1][:3] == ("POST", "/me/webhooks", {"url": "https://hooks.example.com/me/mine",
                                                    "events": ["end_of_call_summary"],
                                                    "receiver_drops_duplicates": True})
    assert ic.unwrap(out)["signing_secret"] == NEW_SECRET and NEW_SECRET not in repr(out)


def test_my_webhooks_are_refused_with_an_api_key_before_sending(log):
    c = key_client(log)
    with pytest.raises(ic.ApiKeyNotAllowedError) as e:
        c.webhooks.list_my_webhooks()
    assert e.value.operation == "GET /me/webhooks"
    with pytest.raises(ic.ApiKeyNotAllowedError) as e:
        c.webhooks.create_my_webhook({"url": "https://hooks.example.com/x", "events": ["first_alert_triggered"]})
    assert e.value.operation == "POST /me/webhooks"
    assert log == []


def test_personal_create_checks_the_body_and_ids_before_sending(log):
    c = key_client(log)
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_user_webhook(LID, UID, {"events": ["first_alert_triggered"]})       # url missing
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_user_webhook(LID, UID, {"url": "https://h.example.com", "events": "first_alert_triggered"})
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.list_user_webhooks(LID, "../x")
    assert log == []


def test_owner_not_eligible_is_a_validation_error_with_its_code(log):
    def refuse(r):
        return httpx.Response(422, json={"error": {"code": "WEBHOOK_OWNER_NOT_ELIGIBLE", "request_id": "rq",
                                                   "message": "Personal webhooks are available to frontline users only."}})
    body = {"url": "https://hooks.example.com/a", "events": ["first_alert_triggered"]}
    c = key_client(log, {("POST", f"/locations/{LID}/users/{UID}/webhooks"): refuse})
    with pytest.raises(ic.ValidationError) as e:
        c.webhooks.create_user_webhook(LID, UID, body)
    assert (e.value.status, e.value.code, e.value.request_id) == (422, "WEBHOOK_OWNER_NOT_ELIGIBLE", "rq")
    p = person_client(log, {("POST", "/me/webhooks"): refuse})
    with pytest.raises(ic.ValidationError) as e:
        p.webhooks.create_my_webhook(body)
    assert e.value.code == "WEBHOOK_OWNER_NOT_ELIGIBLE"
    # Never repeated: create is not idempotent.
    assert sum(1 for m, path, _, _ in log if (m, path) == ("POST", "/me/webhooks")) == 1


def test_personal_routes_carry_the_published_summaries():
    c = ic.Client(api_key=FAKE_API_KEY, base_url="https://api.example.com")
    assert c.webhooks.list_user_webhooks.__doc__.startswith("List a person's webhooks. `GET /locations/")
    assert c.webhooks.create_user_webhook.__doc__.startswith("Create a personal webhook for a person. `POST ")
    assert c.webhooks.list_my_webhooks.__doc__.startswith("List your own webhooks. `GET /me/webhooks`")
    assert c.webhooks.create_my_webhook.__doc__.startswith("Create your own personal webhook. `POST /me/webhooks`")


# ---------------------------------------------------------------------- deprecated First Alert webhook methods


def fa_api(log):
    def h(r: httpx.Request) -> httpx.Response:
        p = r.url.path.replace("/api/v1", "")
        body = json.loads(r.content) if r.content else None
        log.append((r.method, p, body))
        if p == f"/locations/{LID}/first-alert/config" and r.method == "GET":
            return httpx.Response(200, json={"data": {"webhook_url": "https://hooks.example.com/fa",
                                                      "connector_mappings": []}})
        if p == f"/locations/{LID}/first-alert/config" and r.method == "PUT":
            return httpx.Response(200, json={"data": body})
        if p.endswith("/first-alert/config/test-webhook"):
            return httpx.Response(200, json={"data": {"success": True, "status_code": 204}})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": p}})
    return h


DEPRECATED_FA = [
    ("intelligence.get_first_alert_webhook", lambda c: c.intelligence.get_first_alert_webhook(LID),
     "list_location_webhooks"),
    ("intelligence.set_first_alert_webhook",
     lambda c: c.intelligence.set_first_alert_webhook(LID, "https://hooks.example.com/fa2"),
     "create_location_webhook"),
    ("intelligence.test_first_alert_webhook", lambda c: c.intelligence.test_first_alert_webhook(LID),
     "test_webhook"),
    ("first_alert.test_first_alert_webhook",
     lambda c: c.first_alert.test_first_alert_webhook(LID, {"url": "https://hooks.example.com/fa"}),
     "test_webhook"),
]


@pytest.mark.parametrize("name,call,replacement", DEPRECATED_FA, ids=[d[0] for d in DEPRECATED_FA])
def test_first_alert_webhook_methods_are_deprecated_but_still_work(log, name, call, replacement):
    c = ic.Client(api_key=FAKE_API_KEY, transport=httpx.MockTransport(fa_api(log)), sleep=lambda s: None)
    with pytest.warns(DeprecationWarning) as caught:
        out = call(c)
    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1, [str(w.message) for w in deprecations]
    text = str(deprecations[0].message)
    assert name in text and replacement in text and "first_alert_triggered" in text and "no sooner than 90 days after the notice" in text
    assert "5 April 2027" not in text
    assert deprecations[0].filename == __file__              # points at the caller's line
    assert out is not None and "/first-alert/config" in log[-1][1]


def test_first_alert_config_and_monitored_numbers_are_not_deprecated(log):
    c = ic.Client(api_key=FAKE_API_KEY, transport=httpx.MockTransport(fa_api(log)), sleep=lambda s: None)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        c.first_alert.get_first_alert_config(LID)
        c.first_alert.add_monitored_numbers(LID, CONNECTOR, ["2101"])
