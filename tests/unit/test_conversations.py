"""The conversation layer against the in-memory fake API."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

import intelligence_cloud as ic

from .fake_api import FakeAPI, new_id

LOC = "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02"
MGMT = "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a03"
CALL = "0193b6d0-1e2f-7a3b-8c4d-5e6f7a8b9c01"
ALERT = "0193b6e1-1e2f-7a3b-8c4d-5e6f7a8b9c02"
SUMMARY = "Caller asked about a billing question."


def call_row(i=0, **kw):
    row = {"id": CALL if i == 0 else new_id(), "call_date": "2026-11-02T16:41:07Z", "call_type": "inbound",
           "status": "completed", "duration": 284, "caller_name": "Morgan Diaz", "caller_number": "+15555550142",
           "callee_name": "Jordan Reyes", "callee_number": "2102", "location_id": LOC, "summary": SUMMARY,
           "sentiment": "negative", "sentiment_score": -46, "task_count": 1}
    row.update(kw)
    return row


@pytest.fixture
def api():
    a = FakeAPI(role="frontline_user")
    a._me_extra = {"email": "jordan.reyes@example.com", "first_name": "Jordan", "last_name": "Reyes",
                  "company_id": new_id(), "location_ids": [LOC]}
    a._visible_locations = [{"id": LOC, "location_name": "Riverbend - Main"},
                           {"id": MGMT, "location_name": "Riverbend Auto Group - Management"}]
    a._call_rows = [call_row()]
    a._call_details[CALL] = dict(call_row(), analysis={
        "summary": {"text": SUMMARY, "key_points": ["Billed twice"], "action_items": ["Refund"]},
        "sentiment": {"overall": "negative"}, "topics": [{"name": "Billing"}]},
        tasks=[{"id": new_id(), "title": "Call back", "status": "pending", "due_date": "2026-11-03"}],
        vcon={"recording_url": "https://media.example.com/rec?sig=SECRET", "recording_url_expires_at": "2026-11-02T18:41:07Z"})
    a._alert_rows = [{"id": ALERT, "call_id": CALL, "call_date": "2026-11-02T16:41:07Z", "caller_name": "Morgan Diaz",
                     "caller_number": "+15555550142", "callee_name": "Jordan Reyes", "callee_number": "2102",
                     "summary": SUMMARY, "sentiment": "negative", "sentiment_score": -46,
                     "keywords": ["Upset Customer"], "topics": []}]
    a._task_rows = [{"id": new_id(), "title": "Call back", "status": "pending", "due_date": "2026-11-03",
                    "call_id": CALL}, {"id": new_id(), "title": "Done", "status": "done", "call_id": CALL}]
    a._insights = {"stats": {"total_calls": 10, "answered_calls": 8, "unanswered_calls": 2},
                  "topic_call_volumes": [{"name": "Billing", "slug": "billing", "call_count": 4}],
                  "trending_topics": [{"name": "Billing", "slug": "billing", "call_count": 4, "percentage_change": 50,
                                       "previous_call_count": 2, "trend_data": []},
                                      {"name": "Hours", "slug": "hours", "call_count": 1, "percentage_change": -20}]}
    return a


def data_requests(api):
    return [p for _, p in api._calls if not p.endswith("/me")]


def test_caller_numbers_are_masked_by_default(api):
    b = api.client().conversations.calls()[0]
    assert b.caller_number == "***0142" and b.callee_number == "2102"
    full = api.client(mask_numbers=False).conversations.calls()[0]
    assert full.caller_number == "+15555550142"
    assert ic.mask_number("+1 (555) 555-0199") == "***0199" and ic.mask_number(None) is None


def test_brief_prints_only_id_and_time(api, caplog):
    caplog.set_level(logging.DEBUG)
    c = api.client()
    b = c.conversations.brief(CALL)
    assert repr(b) == str(b) == f"CallBrief(id='{CALL}', when='2026-11-02T16:41:07+00:00')"
    a = c.conversations.alert(ALERT)
    assert repr(a) == f"AlertBrief(id='{ALERT}', when='2026-11-02T16:41:07+00:00')"
    for text in (repr(b), repr(a), repr(c.conversations.calls()), caplog.text):
        assert SUMMARY not in text and "5555550142" not in text and "Morgan" not in text


def test_brief_fields(api):
    b = api.client().conversations.brief(CALL)
    assert b.when == datetime(2026, 11, 2, 16, 41, 7, tzinfo=timezone.utc)
    assert (b.direction, b.duration_seconds, b.caller_name, b.callee_number) == ("inbound", 284, "Morgan Diaz", "2102")
    assert b.summary == SUMMARY and b.key_points == ["Billed twice"] and b.topics == ["Billing"]
    assert [t.title for t in b.tasks] == ["Call back"] and b.tasks[0].call_id == CALL
    assert b.sentiment == "negative" and b.sentiment_score == -46 and b.alerts == ["Upset Customer"]


def test_limits_are_enforced_before_any_request(api):
    conv = api.client().conversations
    now = datetime.now(timezone.utc)
    cases = [
        lambda: conv.calls(limit=201), lambda: conv.calls(limit=0),
        lambda: conv.calls(since=now - timedelta(days=32)),
        lambda: conv.calls(since=now - timedelta(days=1), until=now - timedelta(days=2)),
        lambda: conv.calls(day=date(2026, 11, 2), since=now),
        lambda: conv.calls(since=datetime(2026, 11, 1)),  # no time zone
        lambda: conv.calls(since="2026-11-01"),  # date only
        lambda: conv.calls(number="5555550142", search="billing"),
        lambda: conv.alerts(limit=500), lambda: conv.alerts(since=now - timedelta(days=40)),
        lambda: conv.alerts(status="open"),
        lambda: conv.caller_history("5555550142", limit=51),
        lambda: conv.team_view(LOC, since=now - timedelta(days=31, seconds=1)),
        lambda: conv.topics(since=now - timedelta(days=60)),
    ]
    for case in cases:
        with pytest.raises(ic.InvalidRequestError):
            case()
    assert data_requests(api) == []
    assert conv.calls(since=now - timedelta(days=31), until=now)  # 31 days is allowed


def test_calls_follow_pages_up_to_the_limit(api):
    api._call_rows = [call_row(i) for i in range(260)]
    conv = api.client().conversations
    assert len(conv.calls(limit=150)) == 150
    assert api.count("GET", r"/calls") == 2
    assert len(conv.calls(limit=200)) == 200


def test_day_window(api):
    api.client().conversations.calls(day=date(2026, 11, 2), team=LOC)
    _, path, _ = api._bodies[-1]
    assert path.endswith("/calls")


def test_administrator_login_gets_wrong_login_error(api):
    api._role = "reseller_admin"
    conv = api.client().conversations
    for fn in (conv.calls, conv.me, conv.teams, conv.open_tasks, conv.alerts, lambda: conv.brief(CALL),
               lambda: conv.transcript(CALL), lambda: conv.caller_history("5555550142"),
               lambda: conv.team_view(LOC), conv.topics, lambda: conv.recording_link(CALL)):
        with pytest.raises(ic.WrongLoginError) as e:
            fn()
        assert "user login" in str(e.value)
    assert data_requests(api) == []


def test_me_and_teams(api):
    me = api.client().conversations.me()
    assert me.email == "jordan.reyes@example.com" and me.name == "Jordan Reyes" and me.lines is None
    assert [(t.name, t.kind) for t in me.teams] == [("Riverbend - Main", "team"),
                                                    ("Riverbend Auto Group - Management", "management")]


def test_transcript_recording_history_tasks_alerts(api):
    conv = api.client().conversations
    assert conv.transcript(CALL)[0]["speaker"] == "Speaker 1"
    link = conv.recording_link(CALL)
    assert link.url.startswith("https://media.example.com/") and "SECRET" not in repr(link)
    assert [b.id for b in conv.caller_history("5555550142")] == [CALL]
    tasks = conv.open_tasks(team="Riverbend - Main")
    assert [t.title for t in tasks] == ["Call back"] and tasks[0].call_id == CALL
    alerts = conv.alerts(since=datetime(2026, 11, 1, tzinfo=timezone.utc), until=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert alerts[0].alerts == ["Upset Customer"] and alerts[0].caller_number == "***0142" and alerts[0].holder is None
    one = conv.alert(ALERT)
    assert one.call.id == CALL and one.call.key_points == ["Billed twice"]
    assert conv.alert(new_id()) is None


def test_team_view_and_topics(api):
    conv = api.client().conversations
    view = conv.team_view(LOC, day=date(2026, 11, 2))
    assert view.counts["total_calls"] == 1 and [b.id for b in view.briefs] == [CALL]
    assert len(view.alerts) == 1 and [t.title for t in view.open_tasks] == ["Call back"]
    topics = conv.topics()
    assert topics.calls == {"total": 10, "answered": 8, "unanswered": 2}
    assert [t["slug"] for t in topics.rising] == ["billing"] and "trend_data" not in topics.rising[0]


def test_reference_carries_the_id_and_its_page(api):
    conv = api.client().conversations
    ref = conv.reference(conv.brief(CALL))
    assert (ref.kind, ref.id) == ("call", CALL)
    assert ref.link == f"https://app.intelligence.cloud/after-call-copilot/calls/{CALL}"
    assert conv.reference(conv.alert(ALERT)).kind == "alert"
    assert conv.reference(CALL).id == CALL


# ---------------------------------------------------------------------- First Alert event


def test_parse_first_alert_event_shapes():
    flat = {"alert_id": ALERT.upper(), "rule_name": "Customer Threat", "location_id": LOC, "call_id": CALL,
            "timestamp": "2026-11-02T16:46:12Z"}
    ev = ic.parse_first_alert_event(json.dumps(flat))
    assert (ev.alert_id, ev.rule, ev.location_id, ev.call_id) == (ALERT.upper(), "Customer Threat", LOC, CALL)
    assert ev.timestamp == datetime(2026, 11, 2, 16, 46, 12, tzinfo=timezone.utc)
    assert repr(ev) == f"FirstAlertEvent(alert_id='{ALERT.upper()}', timestamp='2026-11-02T16:46:12+00:00')"
    assert ev.raw == flat  # the whole payload, as received
    nested = {"alert": {"id": ALERT}, "rule": {"name": "Upset Customer"}, "location": {"id": LOC},
              "call": {"id": CALL, "caller_number": "+15555550142"}, "fired_at": "2026-11-02T16:46:12Z"}
    ev2 = ic.Client(email="x@example.com", password="pw").conversations.parse_first_alert_event(json.dumps(nested).encode())
    assert (ev2.alert_id, ev2.rule, ev2.call_id) == (ALERT, "Upset Customer", CALL)
    assert "5555550142" not in repr(ev2)
    assert ic.parse_first_alert_event({"id": ALERT}).rule is None
    # the payload is not final: any non-empty string id is accepted
    assert ic.parse_first_alert_event(b'{"alert_id": "fa-12345"}').alert_id == "fa-12345"


def test_parse_first_alert_event_refuses_bad_bodies():
    for bad in (b"not json", b"[1]", b'{"alert_id": ""}', b'{"alert_id": 5}', b"{}"):
        with pytest.raises(ic.WebhookPayloadError):
            ic.parse_first_alert_event(bad)
    with pytest.raises(ic.PayloadTooLargeError):
        ic.parse_first_alert_event(b'{"alert_id": "' + ALERT.encode() + b'", "pad": "' + b"x" * ic.MAX_EVENT_BYTES + b'"}')
