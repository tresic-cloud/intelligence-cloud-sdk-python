"""Each guardrail and its refusal: read-only, caps and budgets, device check, health check."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest

from intelligence_cloud.connector import checks, policy
from intelligence_cloud.connector.budget import Budget, BudgetExhausted, user_key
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
    return {"my_setup": {}, "whoami": {}, "find_calls": {"search": "service"}, "call": {"call_id": cid},
            "caller_history": {"number": "5555550100"}, "open_tasks": {}, "alerts": {}, "alert": {"alert_id": aid},
            "transcript": {"call_id": cid}, "recording_link": {"call_id": cid}, "topics": {},
            "open_in_app": {"kind": "alert", "id": aid}, "trends": {"split": "alert", "compare": True},
            "call_facts": {}}


def test_every_tool_sends_only_reads(signed_in):
    c = signed_in.connector(strict=False)
    signed_in.api.reset_log()
    calls = all_tool_calls(signed_in, c)
    for t in tools_for(False):
        ok(c.call(t.name, calls[t.name]))
    methods = {r.method for r in signed_in.api.requests}
    assert methods == {"GET"}
    assert signed_in.api.writes == []
    assert signed_in.api.auth_log == []  # a key needs no sign-in


def test_a_write_attempted_inside_every_tool_is_stopped_by_the_guard(signed_in, monkeypatch):
    """Each tool's own code path tries a write through the very client it reads with. Without the transport
    guard the fake would record those writes; with it, each attempt raises before anything is sent."""
    from intelligence_cloud.conversations import Conversations
    real = Conversations._require_user
    blocked = []

    def require_user_and_try_a_write(self):
        try:
            self._c.companies.update_company("0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02", {"company_name": "x"})
        except ReadOnlyViolation:
            blocked.append(1)
        return real(self)
    c = signed_in.connector(strict=False)
    calls = all_tool_calls(signed_in, c)
    monkeypatch.setattr(Conversations, "_require_user", require_user_and_try_a_write)
    for t in tools_for(False):
        before = len(blocked)
        ok(c.call(t.name, calls[t.name]))
        if t.name != "open_in_app":  # builds a link; reads nothing
            assert len(blocked) > before, t.name
    assert signed_in.api.writes == []
    client = c._signed_in()._me.__self__._c
    assert isinstance(client._http._transport, ReadOnlyTransport)


@pytest.mark.parametrize("method,path", [
    ("POST", "/companies/x/users"), ("PUT", "/locations/x/connector-mappings"), ("PATCH", "/companies/x"),
    ("DELETE", "/locations/x/first-alert/rules/y"), ("POST", "/auth/logout"), ("POST", "/auth/revoke"),
    ("GET", "/calls"), ("POST", "/auth/login"), ("POST", "/auth/refresh"), ("POST", "/auth/mfa/verify"),
    ("POST", "/auth/mfa/challenge"),
])
def test_transport_guard(method, path):
    sent = []
    inner = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))
    guard = ReadOnlyTransport(BASE, inner)
    with httpx.Client(transport=guard) as http:
        if method == "GET":
            http.request(method, BASE + path)
            assert len(sent) == 1
        else:
            with pytest.raises(ReadOnlyViolation):
                http.request(method, BASE + path)
            assert sent == []


@pytest.mark.parametrize("method,url", [
    ("POST", "https://elsewhere.example.com/api/v1/auth/login"),
    ("GET", "https://elsewhere.example.com/api/v1/calls"),
    ("GET", "http://app.intelligence.cloud/api/v1/calls"),
])
def test_transport_guard_refuses_another_host(method, url):
    guard = ReadOnlyTransport(BASE, httpx.MockTransport(lambda r: httpx.Response(200)))
    with httpx.Client(transport=guard) as http, pytest.raises(ReadOnlyViolation):
        http.request(method, url)


def test_a_redirect_to_another_host_is_not_followed(signed_in):
    seen = []
    inner = signed_in.transport

    class Redirect(httpx.BaseTransport):
        def handle_request(self, r):
            seen.append(r.url.host)
            if r.url.path.endswith("/calls"):
                return httpx.Response(302, headers={"Location": "https://elsewhere.example.com/steal"})
            return inner.handle_request(r)
    c = signed_in.connector(transport=Redirect())
    data, _ = c.call("find_calls")
    assert set(seen) == {"app.intelligence.cloud"}  # the redirect target was never contacted
    assert not data.get("calls")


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
    assert public == set(READS) | {"visible_locations", "profile", "masked", "call_page", "alert_page", "call_count",
                                   "alert_count"}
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
    with pytest.raises(BudgetExhausted) as e:
        b.reserve("u1", "content", 1)
    assert "in about 1 hour" in str(e.value)
    now[0] += timedelta(hours=1)
    assert b.reserve("u1", "content", 5).amount == 5
    assert b.usage("u2", "content").used == 0  # budgets are per user


def test_a_busy_day_fits_but_transcripts_stay_scarce(tmp_path):
    b = Budget(tmp_path)
    for _ in range(80):  # 80 questions that each read a full list
        b.reserve("u", "content", policy.MAX_LIST, need=policy.MAX_LIST)
    assert b.usage("u", "content").left > 0
    assert policy.DAILY_CONTENT_ITEMS // policy.TRANSCRIPT_COST <= 50
    assert policy.DAILY_CONTENT_ITEMS // policy.RECORDING_COST <= 50


def test_reservations_are_atomic_and_refunded(tmp_path):
    b = Budget(tmp_path)
    b.spend("u", "content", policy.DAILY_CONTENT_ITEMS - 10)
    r1 = b.reserve("u", "content", 8)
    r2 = b.reserve("u", "content", 8)  # only 2 left: a partial reservation
    assert (r1.amount, r2.amount) == (8, 2)
    with pytest.raises(BudgetExhausted):
        b.reserve("u", "content", 1)
    b.refund(r1, 5)
    assert b.usage("u", "content").left == 5
    with pytest.raises(BudgetExhausted):
        b.reserve("u", "content", 10, need=10)  # a transcript needs all ten at once


def test_parallel_calls_never_spend_more_than_is_left(world):
    import threading
    import time
    world.api.seed_calls(40, location_id=world.team.location_id)
    assert world.login() == 0
    inner = world.transport

    class Slow(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/calls"):
                time.sleep(0.05)  # the calls overlap
            return inner.handle_request(r)
    c = world.connector(transport=Slow())
    ok(c.call("whoami"))
    uid = c._me.user_id
    c.budget.spend(uid, "content", policy.DAILY_CONTENT_ITEMS - 10)
    results = []
    threads = [threading.Thread(target=lambda: results.append(c.call("find_calls", {"limit": 10})))
               for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    returned = sum(d.get("count", 0) for d, e in results if not e)
    assert returned <= 10
    assert sum(1 for d, e in results if e and d["error"]["code"] == "budget_exhausted") >= 7
    assert c.budget.usage(uid, "content").used <= policy.DAILY_CONTENT_ITEMS


def test_a_failed_tool_refunds_its_reservation(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    before = c.budget.usage(uid, "content").used
    signed_in.api.fail_next(404, path="/calls")
    err(c.call("find_calls", {"limit": 50}))
    assert c.budget.usage(uid, "content").used == before


def test_aggregate_budget_is_separate(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    c.budget.spend(uid, "aggregate", policy.DAILY_AGGREGATE_REQUESTS)
    assert err(c.call("topics"))["code"] == "budget_exhausted"
    assert err(c.call("whoami"))["code"] == "budget_exhausted"
    assert ok(c.call("find_calls", {"limit": 1}))["count"] == 1  # the content budget is untouched


def test_a_corrupt_counter_row_fails_closed(signed_in):
    c = signed_in.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    from datetime import date
    (signed_in.folder / "budget.json").write_text(json.dumps(
        {"date": date.today().isoformat(), "users": {user_key(uid): {"content": "lots"}}}))
    assert err(c.call("find_calls"))["code"] == "budget_exhausted"


@pytest.mark.parametrize("content", ["garbage", "[]", '{"users": {}}', '{"date": "2999-01-01", "users": {}}',
                                     b"\xff\xfe", '{"date": "", "users": {}}', '{"date": "1", "users": {}}',
                                     '{"date": "2026-1-1", "users": {}}', '{"date": "2026-02-30", "users": {}}',
                                     '{"date": 20261130, "users": {}}'])
def test_an_unreadable_or_future_counter_file_closes_the_day(signed_in, content):
    c = signed_in.connector()
    ok(c.call("whoami"))
    path = signed_in.folder / "budget.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    e = err(c.call("find_calls"))
    assert e["code"] == "budget_unavailable" and "midnight" in e["message"]
    assert err(c.call("whoami"))["code"] == "budget_unavailable"
    assert json.loads(path.read_text())["closed"] is True  # stays closed for the day, even if fixed by hand
    path.write_text(json.dumps({"date": "2000-01-01", "users": {}}))  # a past date: a new day (cannot be told apart)
    assert ok(c.call("whoami"))


def test_a_missing_counter_file_is_a_fresh_day(signed_in):
    c = signed_in.connector()
    ok(c.call("find_calls", {"limit": 2}))
    (signed_in.folder / "budget.json").unlink()
    assert ok(c.call("whoami"))["budget_left_today"]["left"] == policy.DAILY_AGGREGATE_REQUESTS - 1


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
    ("Encryption in progress: Percent completed = 45.0\nFileVault is On.\n", "off"),
    ("FileVault is On.\nDeferred enablement appears to be active for user 'x'.\n", "off"),
    ("FileVault is On, but needs to be restarted to finish.\n", "off"),
    ("FileVault is Off.\nDecryption in progress: Percent completed = 5\n", "off"),
    ("FileVault is On.\nFileVault is Off.", "unreadable"),
    ("FileVault ist aktiviert.", "unreadable"),
    ("", "unreadable"),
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


@pytest.mark.parametrize("out,state", [("1\r\n", "on"), ("6", "on"), (" 1 ", "on"), ("1\n0", "unreadable"),
                                       ("7", "unreadable"), ("2", "off"), ("3", "off"), ("5", "off"),
                                       ("", "unreadable"), (None, "unreadable"), ("Access denied", "unreadable")])
def test_device_check_windows(out, state):
    run = runner(out)
    r = checks.disk_encryption("win32", run, env={"SystemDrive": "D:"})
    assert r.state == state and r.ok is (state == "on")
    assert run.calls[0][0] == r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe" and "'D:\\')" in run.calls[0][-1]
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

from .conftest import HEALTH_VERTICAL, TABLE  # noqa: E402
from intelligence_cloud.connector import industries  # noqa: E402
from intelligence_cloud.testing._fake import VERTICAL  # noqa: E402

OTHER = "00000000-0000-4000-8000-0000000000dd"  # a fictional id the table does not know


def test_visible_industries_reads_the_published_location_fields(signed_in):
    reads = signed_in.connector()._signed_in()
    assert checks.visible_industries(reads) == [(VERTICAL, "Service providers")] * 2


SERVICE_LIST = [  # id | key | name, as read from the service on 2026-11-30
    ("019d8c8b-d10c-7b28-8158-886a83220256", "auto-dealerships", "Auto Dealerships"),
    ("019d8c8b-f563-7b28-ba80-89630394b9f3", "b2b-saas", "B2B SaaS"),
    ("019d8c8b-dad4-7b28-9ac0-6ff15d57c216", "contact-centers-bpos", "Contact Centers & BPOs"),
    ("019d8c8b-d794-7b28-b291-0482b26b484d", "csps-msps", "CSPs & MSPs (Service Providers)"),
    ("019d8c8b-e485-7b28-b886-b17ee6ab841b", "general-smbs", "General SMBs"),
    ("019d8c8b-ee90-7b28-8d66-d76787634f91", "higher-education", "Higher Education"),
    ("019d8c8b-d448-7b28-bc7f-db70f4766a89", "home-services", "Home Services & Trades"),
    ("019d8c8b-c886-7b28-935c-c6a7513e00f2", "hospitality", "Hospitality (Hotels, Resorts, Events)"),
    ("019d8c8b-de17-7b28-a28a-8258a7cf0559", "insurance", "Insurance"),
    ("019d8c8b-e7dd-7b28-b609-3a579bb9ae03", "k12-education", "K-12 Education"),
    ("019d8c8b-c533-7b28-9cfb-59c3b5680ad4", "legal", "Legal Services"),
    ("019d8c8b-c1dd-7b28-a239-f707dcc14776", "outpatient-healthcare", "Outpatient Healthcare & Clinics"),
    ("019d8c8b-f214-7b28-9fe3-d67eaca77528", "real-estate", "Real Estate"),
    ("019d8c8b-eb32-7b28-b0a5-36ca15a0abd5", "recruiting", "Recruiting & Talent Acquisition"),
    ("019d8c8b-e157-7b28-a7c5-6a3f2645cf84", "retail-ecommerce", "Retail & eCommerce"),
    ("019d8c8b-cbc0-7b28-802a-fd6f60b8fc05", "sales-teams", "Sales Teams (Enterprise & SMB)"),
]


def test_the_shipped_table_matches_the_service_list():
    table = industries.KNOWN_INDUSTRIES
    assert {k: (v.key, v.healthcare) for k, v in table.items()} == \
        {i: (key, key == "outpatient-healthcare") for i, key, _ in SERVICE_LIST}
    assert [v.key for v in table.values() if v.healthcare] == ["outpatient-healthcare"]


@pytest.mark.parametrize("vid,key,name", SERVICE_LIST)
def test_only_the_healthcare_industry_is_refused(vid, key, name):
    r = checks.health([(vid, name)], industries.KNOWN_INDUSTRIES)
    assert r.ok is (key != "outpatient-healthcare")
    assert checks.is_healthcare(name) is (key == "outpatient-healthcare")  # the name words never misfire here


def test_an_industry_added_later_is_refused_until_the_table_knows_it():
    assert checks.health([(OTHER, "Veterinary")], industries.KNOWN_INDUSTRIES).state == "unknown"


def test_an_empty_table_refuses_everyone(signed_in):
    c = signed_in.connector(industry_table={})
    assert err(c.call("whoami"))["code"] == "industry_unknown"


@pytest.mark.parametrize("rows,state", [
    ([(VERTICAL, "Service providers")], "ok"),
    ([(VERTICAL, None)], "ok"),                               # a known id needs no name
    ([(VERTICAL.upper(), "Service providers")], "ok"),        # ids compare without case
    ([(HEALTH_VERTICAL, "Auto dealers")], "healthcare"),      # the id decides, whatever the name says
    ([(VERTICAL, "Service providers"), (HEALTH_VERTICAL, None)], "healthcare"),
    ([(VERTICAL, "Outpatient clinics")], "healthcare"),       # a name that reads as healthcare: extra refusal
    ([(VERTICAL, "Chiropractic")], "healthcare"),
    ([(OTHER, "Service providers")], "unknown"),              # an id the table does not know: refused
    ([(OTHER, "Retail")], "unknown"),
    ([(None, "Service providers")], "unknown"),               # a name alone never allows
    ([(VERTICAL, "Service providers"), (None, None)], "unknown"),
    ([], "unknown"),
])
def test_health_rule(rows, state):
    r = checks.health(rows, TABLE)
    assert r.state == state and r.ok is (state == "ok")


def test_health_rule_with_an_empty_table_refuses_everything():
    assert checks.health([(VERTICAL, "Service providers")], {}).state == "unknown"


@pytest.mark.parametrize("vertical,name,code", [(HEALTH_VERTICAL, None, "healthcare"),
                                                (VERTICAL, "Outpatient healthcare", "healthcare"),
                                                (OTHER, None, "industry_unknown"),
                                                (None, None, "industry_unknown")])
def test_health_check_refuses_every_tool(signed_in, vertical, name, code):
    signed_in.set_industry(vertical, name, only_first=True)
    c = signed_in.connector()
    for tool, args in (("whoami", {}), ("find_calls", {}), ("topics", {})):
        e = err(c.call(tool, args))
        assert e["code"] == code and e["status"] == 403
    assert all(r.path in ("/me", "/locations") for r in signed_in.api.requests)


def test_health_check_is_injectable_and_fails_closed_on_errors(signed_in):
    def broken(reads):
        raise RuntimeError("cannot read")
    c = signed_in.connector(industries=broken)
    assert err(c.call("find_calls"))["code"] == "internal"
    c2 = signed_in.connector(industries=lambda reads: [(VERTICAL, "Physical therapy")])
    assert err(c2.call("find_calls"))["code"] == "healthcare"
    c3 = signed_in.connector(industries=lambda reads: [(VERTICAL, "Retail")])
    assert ok(c3.call("find_calls"))


@pytest.mark.parametrize("mono_step,wall_step", [
    (0, policy.HEALTH_RECHECK_SECONDS + 1),   # the computer slept: the monotonic clock stood still
    (policy.HEALTH_RECHECK_SECONDS + 1, 0),
    (0, -60),                                 # the wall clock went backwards
])
def test_health_rechecks_on_either_clock(signed_in, mono_step, wall_step):
    mono, wall = [0.0], [1_000_000.0]
    rows = [[(VERTICAL, "Service providers")]]
    c = signed_in.connector(industries=lambda reads: rows[0], monotonic=lambda: mono[0], wall=lambda: wall[0])
    ok(c.call("whoami"))
    rows[0] = [(HEALTH_VERTICAL, None)]
    mono[0] += mono_step
    wall[0] += wall_step
    assert err(c.call("whoami"))["code"] == "healthcare"


def test_health_is_checked_again_after_twelve_hours(signed_in):
    now = [0.0]
    rows = [[(VERTICAL, "Service providers")]]
    c = signed_in.connector(industries=lambda reads: rows[0], monotonic=lambda: now[0])
    ok(c.call("whoami"))
    rows[0] = [(HEALTH_VERTICAL, None)]
    now[0] += policy.HEALTH_RECHECK_SECONDS - 1
    ok(c.call("whoami"))  # still within the window
    now[0] += 2
    assert err(c.call("whoami"))["code"] == "healthcare"


def test_health_is_checked_at_every_start(signed_in):
    ok(signed_in.connector().call("whoami"))
    signed_in.set_industry(HEALTH_VERTICAL)
    assert err(signed_in.connector().call("whoami"))["code"] == "healthcare"


@pytest.mark.parametrize("vertical", [HEALTH_VERTICAL, OTHER, None])
def test_login_refuses_and_stores_nothing_for_healthcare_or_unknown(world, vertical):
    world.set_industry(vertical)
    assert world.login() == 1
    assert world.keyring.items == {}
    assert "Connected as" not in world.output()
