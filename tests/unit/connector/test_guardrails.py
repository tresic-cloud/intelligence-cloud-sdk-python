"""Each guardrail and its refusal: read-only, caps and budgets, device check, health check."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest

from intelligence_cloud.connector import checks, policy
from intelligence_cloud.connector.budget import Budget, user_key
from intelligence_cloud.connector.errors import ReadOnlyViolation
from intelligence_cloud.connector.guard import ReadOnlyTransport
from intelligence_cloud.connector.reads import READS, ReadOnlyConversations
from intelligence_cloud.connector.tools import tools_for

from .conftest import BASE


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    return data["error"]


# ---------------------------------------------------------------------------------------------- 1. read-only

def all_tool_calls(world, c):
    cid = world.call_ids[0]
    aid = ok(c.call("alerts"))["alerts"][0]["id"]
    return {"whoami": {}, "find_calls": {"search": "service"}, "call": {"call_id": cid},
            "caller_history": {"number": "5555550100"}, "open_tasks": {}, "alerts": {}, "alert": {"alert_id": aid},
            "transcript": {"call_id": cid}, "recording_link": {"call_id": cid}, "topics": {},
            "open_in_app": {"kind": "alert", "id": aid}}


def test_every_tool_sends_only_reads(signed_in):
    c = signed_in.connector(strict=False)
    signed_in.api.reset_log()
    calls = all_tool_calls(signed_in, c)
    for t in tools_for(False):
        ok(c.call(t.name, calls[t.name]))
    signed_in.api.expire_access_tokens()  # a renewal is the one POST allowed besides sign-in
    ok(c.call("whoami"))
    methods = {r.method for r in signed_in.api.requests}
    assert methods == {"GET"}
    assert signed_in.api.writes == []
    assert {kind for kind, _ in signed_in.api.auth_log} <= {"login", "refresh"}


@pytest.mark.parametrize("method,path", [
    ("POST", "/companies/x/users"), ("PUT", "/locations/x/connector-mappings"), ("PATCH", "/companies/x"),
    ("DELETE", "/locations/x/first-alert/rules/y"), ("POST", "/auth/logout"), ("POST", "/auth/revoke"),
    ("GET", "/calls"), ("POST", "/auth/login"), ("POST", "/auth/refresh"), ("POST", "/auth/mfa/verify"),
])
def test_transport_guard(method, path):
    sent = []
    inner = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
    guard = ReadOnlyTransport(BASE, inner)
    with httpx.Client(transport=guard) as http:
        allowed = method == "GET" or path in policy.AUTH_POSTS
        if allowed:
            http.request(method, BASE + path)
            assert len(sent) == 1
        else:
            with pytest.raises(ReadOnlyViolation):
                http.request(method, BASE + path)
            assert sent == []


def test_transport_guard_refuses_sign_in_posts_to_another_host():
    guard = ReadOnlyTransport(BASE, httpx.MockTransport(lambda r: httpx.Response(200)))
    with httpx.Client(transport=guard) as http, pytest.raises(ReadOnlyViolation):
        http.post("https://elsewhere.example.com/api/v1/auth/login", json={})


def test_a_write_through_the_connector_client_never_leaves(signed_in):
    c = signed_in.connector()
    reads = c._signed_in()
    client = reads._me.__self__._c  # only reachable by digging; tools never get it
    before = len(signed_in.api.requests)
    with pytest.raises(ReadOnlyViolation):
        client.companies.update_company("0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02", {"company_name": "x"})
    assert len(signed_in.api.requests) == before


def test_read_wrapper_exposes_reads_only(signed_in):
    reads = signed_in.connector()._signed_in()
    public = {n for n in dir(reads) if not n.startswith("_")}
    assert public == set(READS) | {"visible_locations", "masked"}
    with pytest.raises(AttributeError):
        reads.accounts = object()
    with pytest.raises(ValueError):
        ReadOnlyConversations(signed_in.api.client(role="user", mask_numbers=False))


# ---------------------------------------------------------------------------------------------- 2. caps and budgets

def test_content_budget_counts_items_and_refuses_when_used_up(signed_in):
    c = signed_in.connector(strict=False)
    data = ok(c.call("find_calls", {"limit": 3}))
    assert data["budget_left_today"] == {"kind": "call items", "left": policy.DAILY_CONTENT_ITEMS - 3,
                                         "limit": policy.DAILY_CONTENT_ITEMS}
    ok(c.call("transcript", {"call_id": signed_in.call_ids[0]}))
    me = ok(c.call("whoami"))
    uid = c._me.user_id
    assert c.budget.usage(uid, "content").used == 3 + policy.TRANSCRIPT_COST
    c.budget.spend(uid, "content", policy.DAILY_CONTENT_ITEMS - 3 - policy.TRANSCRIPT_COST - 2)
    clipped = ok(c.call("find_calls", {"limit": 10}))
    assert clipped["count"] == 2  # only what is left is returned
    e = err(c.call("find_calls"))
    assert e["code"] == "budget_exhausted" and "resets at midnight" in e["message"] and e["status"] == 429
    assert me["budget_left_today"]["kind"] == "summary requests"


def test_transcript_needs_ten_items_left(signed_in):
    c = signed_in.connector(strict=False)
    ok(c.call("whoami"))
    c.budget.spend(c._me.user_id, "content", policy.DAILY_CONTENT_ITEMS - policy.TRANSCRIPT_COST + 1)
    before = len(signed_in.api.requests)
    assert err(c.call("transcript", {"call_id": signed_in.call_ids[0]}))["code"] == "budget_exhausted"
    assert len(signed_in.api.requests) == before
    assert ok(c.call("call", {"call_id": signed_in.call_ids[0]}))  # 9 left: one call still fits


def test_budget_survives_a_restart_and_holds_no_content(signed_in):
    c = signed_in.connector()
    ok(c.call("find_calls", {"limit": 4}))
    uid = c._me.user_id
    again = signed_in.connector()  # a new process, same folder
    ok(again.call("whoami"))
    assert again.budget.usage(uid, "content").used == 4
    raw = json.loads((signed_in.folder / "budget.json").read_text())
    assert set(raw) == {"date", "users"}
    assert list(raw["users"]) == [user_key(uid)] and uid not in json.dumps(raw)
    assert set(raw["users"][user_key(uid)]) <= {"content", "aggregate"}


def test_budget_resets_on_a_new_day(tmp_path):
    now = [datetime(2026, 12, 1, 23, 30)]
    b = Budget(tmp_path, clock=lambda: now[0])
    b.spend("u1", "content", policy.DAILY_CONTENT_ITEMS)
    with pytest.raises(Exception) as e:
        b.available("u1", "content")
    assert "in about 1 hour" in str(e.value)
    now[0] += timedelta(hours=1)
    assert b.available("u1", "content") == policy.DAILY_CONTENT_ITEMS
    assert b.usage("u2", "content").used == 0  # budgets are per user


def test_aggregate_budget_is_separate(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    c.budget.spend(uid, "aggregate", policy.DAILY_AGGREGATE_REQUESTS)
    assert err(c.call("topics"))["code"] == "budget_exhausted"
    assert err(c.call("whoami"))["code"] == "budget_exhausted"
    assert ok(c.call("find_calls", {"limit": 1}))["count"] == 1  # the content budget is untouched


def test_a_corrupt_counter_file_fails_closed(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    from datetime import date
    (signed_in.folder / "budget.json").write_text(json.dumps(
        {"date": date.today().isoformat(), "users": {user_key(uid): {"content": "lots"}}}))
    assert err(c.call("find_calls"))["code"] == "budget_exhausted"


# ---------------------------------------------------------------------------------------------- 5. device check

def runner(output):
    calls = []

    def run(argv):
        calls.append(list(argv))
        return output
    run.calls = calls
    return run


@pytest.mark.parametrize("out,state", [
    ("FileVault is On.\n", "on"),
    ("FileVault is Off.\n", "off"),
    ("FileVault is On.\nEncryption in progress: Percent completed = 40\n", "off"),
    (None, "unreadable"),
    ("something else\n", "unreadable"),
])
def test_device_check_macos(out, state):
    run = runner(out)
    r = checks.disk_encryption("darwin", run)
    assert r.state == state and r.ok is (state == "on")
    assert run.calls == [["/usr/bin/fdesetup", "status"]]
    if state == "off":
        assert "FileVault" in r.message


@pytest.mark.parametrize("out,state", [("1\r\n", "on"), ("6", "on"), ("2", "off"), ("3", "off"), ("5", "off"),
                                       ("", "unreadable"), (None, "unreadable"), ("Access denied", "unreadable")])
def test_device_check_windows(out, state):
    run = runner(out)
    r = checks.disk_encryption("win32", run, env={"SystemDrive": "D:"})
    assert r.state == state and r.ok is (state == "on")
    assert run.calls[0][0] == "powershell.exe" and "'D:\\')" in run.calls[0][-1]
    if state == "off":
        assert "BitLocker" in r.message


@pytest.mark.parametrize("platform", ["linux", "freebsd14", "aix"])
def test_device_check_other_systems_refuse(platform):
    run = runner("FileVault is On.")
    r = checks.disk_encryption(platform, run)
    assert r.state == "unsupported" and not r.ok and run.calls == []


def test_device_check_refuses_an_odd_system_drive():
    assert checks.disk_encryption("win32", runner("1"), env={"SystemDrive": "C:'; rm -rf"}).state == "unreadable"


@pytest.mark.parametrize("state", ["off", "unreadable", "unsupported"])
def test_device_check_runs_before_any_content(signed_in, state):
    signed_in.device = checks.CheckResult(False, state, "switch it on")
    c = signed_in.connector()
    signed_in.api.reset_log()
    for name, args in (("whoami", {}), ("find_calls", {}), ("call", {"call_id": signed_in.call_ids[0]})):
        e = err(c.call(name, args))
        assert e["code"] == ("device_not_encrypted" if state == "off" else "device_unverified")
        assert e["message"] == "switch it on"
    assert signed_in.api.requests == [] and signed_in.api.auth_log == []


def test_device_check_result_is_cached_once_it_passes(signed_in):
    n = []

    def check():
        n.append(1)
        return checks.CheckResult(True, "on", "on")
    c = signed_in.connector(device_check=check)
    ok(c.call("whoami"))
    ok(c.call("find_calls"))
    assert len(n) == 1


# ---------------------------------------------------------------------------------------------- 6. health check

def test_visible_industries_reads_the_published_location_field(signed_in):
    reads = signed_in.connector()._signed_in()
    assert checks.visible_industries(reads) == ["Service providers", "Service providers"]


@pytest.mark.parametrize("industries,state", [
    (["Service providers", "Auto dealers"], "ok"),
    (["Service providers", "Outpatient healthcare"], "healthcare"),
    (["Dental practices"], "healthcare"),
    (["Medical clinics"], "healthcare"),
    (["Service providers", None], "unknown"),
    ([], "unknown"),
])
def test_health_rule(industries, state):
    r = checks.health(industries)
    assert r.state == state and r.ok is (state == "ok")


@pytest.mark.parametrize("industry,code", [("Outpatient healthcare", "healthcare"), (None, "industry_unknown")])
def test_health_check_refuses_every_tool(signed_in, industry, code):
    signed_in.set_industry(industry)
    c = signed_in.connector()
    for name, args in (("whoami", {}), ("find_calls", {}), ("topics", {})):
        e = err(c.call(name, args))
        assert e["code"] == code and e["status"] == 403
    assert all(r.path in ("/me", "/locations") for r in signed_in.api.requests)


def test_health_check_is_injectable_and_fails_closed_on_errors(signed_in):
    def broken(reads):
        raise RuntimeError("cannot read")
    c = signed_in.connector(industries=broken)
    assert err(c.call("find_calls"))["code"] == "internal"
    c2 = signed_in.connector(industries=lambda reads: ["Physical therapy"])
    assert err(c2.call("find_calls"))["code"] == "healthcare"
    c3 = signed_in.connector(industries=lambda reads: ["Retail"])
    assert ok(c3.call("find_calls"))


@pytest.mark.parametrize("industry", ["Outpatient healthcare", None])
def test_login_refuses_and_stores_nothing_for_healthcare_or_unknown(world, industry):
    world.set_industry(industry)
    assert world.login() == 1
    assert world.keyring.items == {}
    assert "Nothing was stored" in world.output()
