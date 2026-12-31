"""Every tool against the fake API, as a manager and as a Base User; strict and non-strict tool lists; field
projection; masked numbers."""
from __future__ import annotations

import pytest

from intelligence_cloud.connector import policy
from intelligence_cloud.connector.tools import registry
from intelligence_cloud.connector.tools.registry import SCALAR, project, tools_for

STRICT = ["my_setup", "find_calls", "call", "caller_history", "open_tasks", "alerts", "alert", "whoami", "topics", "open_in_app",
          "trends", "call_facts"]
OPEN = ["my_setup", "find_calls", "call", "caller_history", "open_tasks", "alerts", "alert", "transcript", "recording_link",
        "whoami", "topics", "open_in_app", "trends", "call_facts"]


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    assert set(data) == {"error"} and set(data["error"]) == {"status", "code", "message"}
    return data["error"]


def test_strict_and_open_tool_lists():
    assert [t.name for t in tools_for(True)] == STRICT
    assert [t.name for t in tools_for(False)] == OPEN


def test_strict_is_the_default_and_is_chosen_when_connecting(world):
    assert world.connector().strict is True  # no session: strict
    assert world.login() == 0
    assert [t.name for t in world.connector().tools] == STRICT
    assert world.stored()["strict"] is True
    assert world.login(strict=False) == 0
    assert world.stored()["strict"] is False
    assert [t.name for t in world.connector().tools] == OPEN


def test_strict_mode_refuses_the_transcript_tools_as_unknown(signed_in):
    c = signed_in.connector()
    for name in ("transcript", "recording_link"):
        e = err(c.call(name, {"call_id": signed_in.call_ids[0]}))
        assert e["code"] == "unknown_tool"
    assert all("/transcript" not in r.path for r in signed_in.api.requests)


def test_every_tool_schema_is_closed_and_read_only():
    for t in tools_for(False):
        schema = t.input_schema()
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert t.kind in (registry.CONTENT, registry.AGGREGATE, registry.ANALYSIS)


@pytest.mark.parametrize("who", ["manager", "user"])
def test_every_tool_as_manager_and_as_user(world, who):
    email = world.manager if who == "manager" else world.user
    assert world.login(email) == 0, world.output()
    c = world.connector(strict=False)
    me = ok(c.call("whoami"))
    assert me["role"] == "frontline_user" and me["teams"] and "untrusted_content" not in me
    calls = ok(c.call("find_calls", {"limit": 10}))
    assert calls["untrusted_content"] is True and calls["notice"] == policy.UNTRUSTED_NOTICE
    if who == "manager":
        assert calls["count"] == len(world.call_ids)
    else:
        assert 0 < calls["count"] < len(world.call_ids)  # a Base User sees their own lines' calls only
    cid = calls["calls"][0]["id"]
    one = ok(c.call("call", {"call_id": cid}))["call"]
    assert one["id"] == cid and one["key_points"] and one["tasks"] and one["link"].endswith(cid)
    hist = ok(c.call("caller_history", {"number": "+15555550100"}))
    assert hist["number"] == "***0100"
    tasks = ok(c.call("open_tasks"))
    assert tasks["count"] >= 1 and all(t["call_id"] for t in tasks["tasks"])
    alerts = ok(c.call("alerts"))
    if who == "manager":
        assert alerts["count"] >= 1
        a = ok(c.call("alert", {"alert_id": alerts["alerts"][0]["id"]}))
        assert a["call"]["id"] == alerts["alerts"][0]["call_id"]
        assert a["holder"] is None and "not available" in a["holder_note"] and a["link"]
    tr = ok(c.call("transcript", {"call_id": cid}))
    assert tr["segments"] and tr["untrusted_content"] is True
    rec = ok(c.call("recording_link", {"call_id": cid}))
    assert rec["url"].startswith("https://") and rec["expires_at"]
    link = ok(c.call("open_in_app", {"kind": "call", "id": cid}))
    assert link == {"kind": "call", "id": cid, "link": one["link"], "budget_left_today": link["budget_left_today"]}
    topics_result = c.call("topics")
    if who == "manager":
        t = ok(topics_result)
        assert t["topics"][0] == {"name": "Service", "call_count": len(world.call_ids)}
        assert t["untrusted_content"] is True
    else:
        assert err(topics_result)["code"] == "forbidden"  # no Insights Hub for a Base User


def test_alert_open_in_app_and_missing_alert(signed_in):
    c = signed_in.connector()
    aid = ok(c.call("alerts"))["alerts"][0]["id"]
    link = ok(c.call("open_in_app", {"kind": "alert", "id": aid}))
    assert link["link"].endswith("/first-alert-copilot/alerts/" + aid)
    missing = err(c.call("alert", {"alert_id": "0193b6e1-1e2f-7a3b-8c4d-5e6f7a8b9c99"}))
    assert missing["code"] == "not_found"


def test_numbers_stay_masked_and_the_typed_number_is_echoed_masked(signed_in):
    import json
    c = signed_in.connector()
    hist = ok(c.call("caller_history", {"number": "+1 555 555 0101"}))
    assert hist["number"] == "***0101"
    short = ok(c.call("caller_history", {"number": "2101"}))
    assert short["number"] == policy.NUMBER_NOT_SHOWN and "2101" not in json.dumps(short["number"])
    found = ok(c.call("find_calls", {"number": "+15555550101"}))
    for row in found["calls"]:
        assert row["caller_number"].startswith("***")
    import json
    text = json.dumps([hist, found])
    assert "5555550101" not in text and "555 555 0101" not in text


def test_unknown_api_fields_never_reach_a_result(signed_in):
    api = signed_in.api
    for row in api._call_rows:
        row["internal_note"] = "SHOULD-NOT-LEAK"
    for detail in api._call_details.values():
        detail["internal_note"] = "SHOULD-NOT-LEAK"
        detail["analysis"]["internal"] = "SHOULD-NOT-LEAK"
    api._insights["topic_call_volumes"][0]["internal"] = "SHOULD-NOT-LEAK"
    c = signed_in.connector()
    import json
    out = [ok(c.call("find_calls")), ok(c.call("call", {"call_id": signed_in.call_ids[0]})), ok(c.call("topics"))]
    assert "SHOULD-NOT-LEAK" not in json.dumps(out)


def test_projection_fails_closed():
    spec = {"a": SCALAR, "rows": [{"x": SCALAR}], "obj": {"y": SCALAR}}
    value = {"a": {"nested": "no"}, "rows": [{"x": 1, "z": 2}, "junk"], "obj": {"y": "ok", "w": 1}, "extra": 1}
    assert project(value, spec) == {"a": None, "rows": [{"x": 1}, None], "obj": {"y": "ok"}}


def test_every_returned_field_is_declared(signed_in):
    """The result of each tool holds only the tool's fields plus the fixed wrapper fields."""
    c = signed_in.connector(strict=False)
    cid = signed_in.call_ids[0]
    aid = ok(c.call("alerts"))["alerts"][0]["id"]
    calls = {"my_setup": {}, "whoami": {}, "find_calls": {}, "call": {"call_id": cid}, "caller_history": {"number": "5555550100"},
             "open_tasks": {}, "alerts": {}, "alert": {"alert_id": aid}, "transcript": {"call_id": cid},
             "recording_link": {"call_id": cid}, "topics": {}, "open_in_app": {"kind": "call", "id": cid},
             "trends": {"split": "sentiment", "by": "week", "compare": True}, "call_facts": {}}
    wrapper = {"untrusted_content", "notice", "budget_left_today"}
    around = {"connected", "strict_mode", "key", "support"}  # what my_setup says about the connection itself
    for spec in tools_for(False):
        data = ok(c.call(spec.name, calls[spec.name]))
        assert set(data) - wrapper - (around if spec.name == "my_setup" else set()) <= set(spec.fields), spec.name


@pytest.mark.parametrize("name,args,code", [
    ("find_calls", {"limit": 51}, "invalid_argument"),
    ("find_calls", {"limit": 0}, "invalid_argument"),
    ("find_calls", {"limit": True}, "invalid_argument"),
    ("find_calls", {"day": "2026-11-31"}, "invalid_argument"),
    ("find_calls", {"day": "2026-12-01", "since": "2026-12-01T00:00:00Z"}, "invalid_argument"),
    ("find_calls", {"search": "service", "number": "5555550100"}, "invalid_argument"),
    ("find_calls", {"since": "2026-10-01T00:00:00Z", "until": "2026-12-01T00:00:00Z"}, "invalid_argument"),
    ("find_calls", {"unexpected": 1}, "invalid_argument"),
    ("find_calls", {"search": "x" * 201}, "invalid_argument"),
    ("call", {}, "invalid_argument"),
    ("call", {"call_id": "../companies"}, "invalid_argument"),
    ("caller_history", {"number": "a"}, "invalid_argument"),
    ("open_in_app", {"kind": "user", "id": "x"}, "invalid_argument"),
    ("delete_call", {}, "unknown_tool"),
])
def test_bad_arguments_are_refused_before_any_request(signed_in, name, args, code):
    c = signed_in.connector()
    ok(c.call("whoami"))  # sign-in and the checks happen first; then count only the tool's own requests
    before = len(signed_in.api.requests)
    e = err(c.call(name, args))
    assert e["code"] == code
    assert len(signed_in.api.requests) == before


def test_limit_cap_is_fifty():
    for t in tools_for(False):
        if "limit" in t.params and t.kind == registry.CONTENT:
            assert t.params["limit"]["maximum"] == policy.MAX_LIST == 50


def test_transcript_names_and_speakers_are_masked(signed_in):
    from intelligence_cloud.connector.reads import ReadOnlyConversations
    c = signed_in.connector(strict=False)
    reads = c._signed_in()
    segs = [{"time": 0.0, "speaker": "555/123/4567", "name": "Cell 555_123_4567", "text": "call me on 5551234567"}]
    object.__setattr__(reads, "_transcript", lambda call_id: segs)
    assert isinstance(reads, ReadOnlyConversations)
    tr = ok(c.call("transcript", {"call_id": signed_in.call_ids[0]}))
    seg = tr["segments"][0]
    assert (seg["speaker"], seg["name"]) == ("***4567", "Cell ***4567")
    assert seg["text"] == "call me on 5551234567"  # numbers spoken in the text are not masked (documented)


@pytest.mark.parametrize("name,sdk,connector", [
    ("555/123/4567", "***4567", "***4567"), ("555_123_4567", "***4567", "***4567"),
    ("555\u2013123\u20134567", "***4567", "***4567"), ("555\u2014123\u20144567", "***4567", "***4567"),
    ("555,123,4567", "***4567", "***4567"), ("555\u00a0123\u00a04567", "***4567", "***4567"),
    ("Cell 5551234567", "Cell ***4567", "Cell ***4567"), ("+1 555 867 5309", "***5309", "***5309"),
    ("WIRELESS 555-867-5309", "WIRELESS ***5309", "WIRELESS ***5309"),
    ("\uff15\uff15\uff15\uff11\uff12\uff13\uff14", "***1234", "***1234"),          # fullwidth
    ("\u0665\u0665\u0665\u0661\u0662\u0663\u0664", "***1234", "***1234"),          # Arabic-Indic
    ("\u2460\u2461\u2462\u2463\u2464", "***2345", "***2345"),                        # circled
    ("\u00b9\u00b2\u00b3\u2074\u2075", "***2345", "***2345"),                        # superscript
    ("5\u200d5\u200d5\u200d1\u200d2", "***5512", "***5512"),                          # zero-width joiners
    ("123 Main St Apt 45", "123 Main St Apt 45", "*** Main St Apt ***45"),
    ("Room 101, Building 22", "Room 101, Building 22", "Room ***, Building ***22"),
    ("five5five 1234567", "five5five ***4567", "five***five ***4567"),
    ("Bob 1234 Ann 5", "Bob 1234 Ann 5", "Bob *** Ann ***5"),
    ("Suite 1200 Desk", "Suite 1200 Desk", "Suite 1200 Desk"), ("Desk 2101", "Desk 2101", "Desk 2101"),
    ("", "", ""),
])
def test_masking_sdk_rule_and_connector_rule(name, sdk, connector):
    from intelligence_cloud.connector.tools.common import mask_label
    from intelligence_cloud.conversations import mask_name
    assert mask_name(name) == sdk
    assert mask_label(mask_name(name)) == connector


def test_masking_is_linear_on_long_inputs():
    import time
    from intelligence_cloud.conversations import mask_name
    for s in ("1" + " -" * 200_000 + "x", "1" * 400_000, "1-" * 200_000 + "a"):
        t = time.perf_counter()
        mask_name(s)
        assert time.perf_counter() - t < 2.0


def test_connector_masks_names_in_results_with_the_stricter_rule(signed_in):
    for row in signed_in.api._call_rows:
        row["caller_name"] = "Room 101 Building 22"
    data = ok(signed_in.connector().call("find_calls"))
    assert all(c["caller_name"] == "Room *** Building ***22" for c in data["calls"])
