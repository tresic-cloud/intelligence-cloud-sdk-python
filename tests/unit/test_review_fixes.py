"""Regression tests for the 0.2.0 review findings: existing people, shared lines, resuming after a stop,
secrets, masking, connector stops, time zones, notes, monitor-all and app links."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

import intelligence_cloud as ic

from .fake_api import FakeAPI, new_id
from .test_accounts import CONN, EAST, EAST_CONN, TEAM, person, spec


class Flaky:
    """Fails the write numbered ``fail_at`` (0-based, counted from arming) with a 400, once."""

    def __init__(self, api: FakeAPI):
        self.api = api
        self.fail_at = None
        self.n = 0

    def arm(self, k):
        self.fail_at, self.n = k, 0

    def __call__(self, req):
        if self.fail_at is not None and req.method != "GET" and not req.url.path.endswith("/auth/login"):
            hit = self.n == self.fail_at
            self.n += 1
            if hit:
                self.fail_at = None
                return httpx.Response(400, json={"error": {"code": "X", "message": "boom"}})
        return self.api(req)


def flaky():
    api = FakeAPI()
    f = Flaky(api)
    c = ic.Client(email="a@example.com", password="pw", transport=httpx.MockTransport(f), sleep=lambda s: None)
    return api, f, c


def base():
    api = FakeAPI()
    c = api.client()
    return api, c, c.accounts.create_customer(spec())


# ---------------------------------------------------------------------- B1: existing people


def test_add_base_user_refuses_an_existing_manager_before_any_write():
    api, c, cust = base()
    t = cust.teams[0]
    c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    c.accounts.add_base_user(cust, person(2), team=t, line="202", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
    start = len(api._calls)
    with pytest.raises(ic.InvalidRequestError) as e:
        c.accounts.add_base_user(cust, person(9), team=t, line="299")
    assert "change_license" in str(e.value) and api.writes_since(start) == []
    assert sorted(api.numbers(m.user_id)) == ["201", "202", "900"]


def test_add_base_manager_refuses_an_existing_base_user_and_integration_refuses_both():
    api, c, cust = base()
    t = cust.teams[0]
    u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    start = len(api._calls)
    with pytest.raises(ic.InvalidRequestError):
        c.accounts.add_base_manager(cust, person(1), teams=[t], line="901")
    with pytest.raises(ic.InvalidRequestError):
        c.accounts.add_integration_user(cust, person(1))
    assert api.writes_since(start) == [] and api.numbers(u.user_id) == ["201"]
    assert api.fa_numbers(t.location_id) == ["201"]


def test_add_base_user_resumes_a_person_it_left_part_way():
    api, f, c = flaky()
    cust = c.accounts.create_customer(spec())
    f.arm(3)  # create, After Call, alert email, then the line mapping fails
    with pytest.raises(ic.AccountError):
        c.accounts.add_base_user(cust, person(1), team=cust.teams[0], line="201", invite=False)
    again = c.accounts.add_base_user(cust, person(1), team=cust.teams[0], line="201", invite=False)
    assert api.numbers(again.user_id) == ["201"] and api.fa_numbers(cust.teams[0].location_id) == ["201"]


# ---------------------------------------------------------------------- B2: change_line


def test_change_line_keeps_a_line_another_base_user_still_holds():
    api, c, cust = base()
    t = cust.teams[0]
    u1 = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    u2 = c.accounts.add_base_user(cust, person(2), team=t, line="201", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
    c.accounts.change_line(cust, u1.user_id, "201", "211")
    assert api.numbers(u1.user_id) == ["211"] and api.numbers(u2.user_id) == ["201"]
    assert sorted(api.fa_numbers(t.location_id)) == sorted(api.ih_numbers(t.location_id)) == ["201", "211"]
    assert sorted(api.numbers(m.user_id, t.connector_id)) == ["201", "211"]
    start = len(api._calls)
    c.accounts.change_line(cust, u1.user_id, "201", "211")
    assert api.writes_since(start) == []
    c.accounts.change_line(cust, u2.user_id, "201", "212")  # the last holder: 201 is released now
    assert sorted(api.fa_numbers(t.location_id)) == ["211", "212"]
    assert sorted(api.numbers(m.user_id, t.connector_id)) == ["211", "212"]


def test_change_line_for_a_manager_touches_only_their_own_line():
    api, c, cust = base()
    t = cust.teams[0]
    u1 = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
    m2 = c.accounts.add_base_manager(cust, person(8), teams=[t], line="800", invite=False)
    start = len(api._calls)
    with pytest.raises(ic.InvalidRequestError):
        c.accounts.change_line(cust, m.user_id, "201", "777")
    assert api.writes_since(start) == []
    c.accounts.change_line(cust, m.user_id, "900", "901")
    assert api.numbers(m.user_id, cust.management.connector_id) == ["901"]
    assert api.numbers(m.user_id, t.connector_id) == ["201"] and api.numbers(m2.user_id, t.connector_id) == ["201"]
    assert api.fa_numbers(t.location_id) == ["201"] and api.numbers(u1.user_id) == ["201"]


# ---------------------------------------------------------------------- B3: resume after a stop


def _writes_of(setup, action):
    api, f, c = flaky()
    ctx = setup(c)
    start = len(api._calls)
    action(c, ctx)
    return len(api.writes_since(start))


def _resume_every_step(setup, action, check):
    """Fail each write of ``action`` in turn; the re-run must finish the job, and a third run writes nothing."""
    total = _writes_of(setup, action)
    assert total > 0
    for k in range(total):
        api, f, c = flaky()
        ctx = setup(c)
        f.arm(k)
        with pytest.raises(ic.AccountError) as e:
            action(c, ctx)
        ctx["error"] = e.value
        action(c, ctx)
        check(api, ctx)
        start = len(api._calls)
        action(c, ctx)
        assert api.writes_since(start) == [], f"write {k}: the third run wrote"


def test_change_license_to_base_user_resumes_after_any_step():
    def setup(c):
        cust = c.accounts.create_customer(spec())
        t = cust.teams[0]
        u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
        m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
        return {"cust": cust, "t": t, "u": u, "m": m}

    def action(c, x):
        return c.accounts.change_license(x["cust"], x["m"].user_id, "base_user")

    def check(api, x):
        t, m = x["t"], x["m"]
        assert x["error"].result.lines == ["201", "900"] or sorted(x["error"].result.lines) == ["201", "900"]
        assert api._mappings[m.user_id] == [{"connector_id": t.connector_id, "monitored_numbers": ["900"]}]
        assert sorted(api.fa_numbers(t.location_id)) == ["201", "900"]
        assert api.products(m.user_id, t.location_id) == {"after-call-copilot", "first-alert-copilot"}
        assert api._users[m.user_id]["_locations"] == [t.location_id]
        assert all(m.user_id not in g["members"] for g in api._groups.values())
        assert api.numbers(x["u"].user_id) == ["201"]
    _resume_every_step(setup, action, check)


def test_change_license_to_base_manager_resumes_after_any_step():
    def setup(c):
        cust = c.accounts.create_customer(spec())
        t = cust.teams[0]
        u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
        u2 = c.accounts.add_base_user(cust, person(2), team=t, line="202", invite=False)
        return {"cust": cust, "t": t, "u": u, "u2": u2}

    def action(c, x):
        return c.accounts.change_license(x["cust"], x["u"].user_id, "base_manager")

    def check(api, x):
        t, u, mg = x["t"], x["u"], x["cust"].management
        assert x["error"].result.lines == ["201"] and x["error"].result.teams == [t.location_id]
        assert api.numbers(u.user_id, mg.connector_id) == ["201"]
        assert api.numbers(u.user_id, t.connector_id) == ["202"]
        assert api.fa_numbers(t.location_id) == ["202"] and api.ih_numbers(t.location_id) == ["202"]
        assert u.user_id in api.group_members(t.location_id, "Customer Threats")
        assert api.products(u.user_id, mg.location_id) == {"after-call-copilot", "first-alert-copilot", "insights-hub"}
    _resume_every_step(setup, action, check)


def test_move_base_user_resumes_after_any_step():
    def setup(c):
        cust = c.accounts.create_customer(spec())
        t = cust.teams[0]
        east = c.accounts.add_team(cust, EAST, EAST_CONN)
        u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
        m = c.accounts.add_base_manager(cust, person(9), teams=[t, east], line="900", invite=False)
        return {"cust": cust, "t": t, "east": east, "u": u, "m": m}

    def action(c, x):
        return c.accounts.move_user(x["cust"], x["u"].user_id, from_team=x["t"], to_team=x["east"])

    def check(api, x):
        t, east, u, m = x["t"], x["east"], x["u"], x["m"]
        assert api._mappings[u.user_id] == [{"connector_id": east.connector_id, "monitored_numbers": ["201"]}]
        assert api.fa_numbers(t.location_id) == [] and api.fa_numbers(east.location_id) == ["201"]
        assert api.numbers(m.user_id, t.connector_id) == [] and api.numbers(m.user_id, east.connector_id) == ["201"]
        assert api._users[u.user_id]["_locations"] == [east.location_id]
    _resume_every_step(setup, action, check)


def test_move_manager_resumes_after_any_step():
    def setup(c):
        cust = c.accounts.create_customer(spec())
        t = cust.teams[0]
        east = c.accounts.add_team(cust, EAST, EAST_CONN)
        c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
        c.accounts.add_base_user(cust, person(3), team=east, line="301", invite=False)
        m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
        return {"cust": cust, "t": t, "east": east, "m": m}

    def action(c, x):
        return c.accounts.move_user(x["cust"], x["m"].user_id, from_team=x["t"], to_team=x["east"])

    def check(api, x):
        t, east, m, mg = x["t"], x["east"], x["m"], x["cust"].management
        assert api.numbers(m.user_id, mg.connector_id) == ["900"] and api.numbers(m.user_id, t.connector_id) == []
        assert api.numbers(m.user_id, east.connector_id) == ["301"]
        assert m.user_id in api.group_members(east.location_id, "Upset Customers")
        assert m.user_id not in api.group_members(t.location_id, "Upset Customers")
        assert sorted(api._users[m.user_id]["_locations"]) == sorted([east.location_id, mg.location_id])
    _resume_every_step(setup, action, check)


# ---------------------------------------------------------------------- N4: focused people cases


def test_promoting_onto_another_team_leaves_the_old_one():
    api, c, cust = base()
    t = cust.teams[0]
    east = c.accounts.add_team(cust, EAST, EAST_CONN)
    u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    c.accounts.add_base_user(cust, person(2), team=t, line="202", invite=False)
    r = c.accounts.change_license(cust, u.user_id, "base_manager", teams=[east])
    assert r.teams == [east.location_id]
    assert t.location_id not in api._users[u.user_id]["_locations"]
    assert api.numbers(u.user_id) == ["201"] and api.fa_numbers(t.location_id) == ["202"]
    c.accounts.add_base_user(cust, person(3), team=t, line="203", invite=False)
    assert api.numbers(u.user_id) == ["201"]  # not a holder of the old team's lines


def test_demoting_a_manager_of_several_teams_keeps_one_and_notes_empty_groups():
    api, c, cust = base()
    t = cust.teams[0]
    east = c.accounts.add_team(cust, EAST, EAST_CONN)
    c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    c.accounts.add_base_user(cust, person(3), team=east, line="301", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t, east], line="900", invite=False)
    other = c.accounts.add_base_manager(cust, person(8), teams=[t], invite=False)
    r = c.accounts.change_license(cust, m.user_id, "base_user", teams=[east])
    assert r.license == "base_user" and r.lines == ["900"] and r.teams == [east.location_id]
    assert sorted(api.fa_numbers(east.location_id)) == ["301", "900"] and api.fa_numbers(t.location_id) == ["201"]
    assert api._users[m.user_id]["_locations"] == [east.location_id]
    assert len(r.notes) == 1 and "Riverbend - East" in r.notes[0] and "Customer Threats" in r.notes[0]
    out = c.accounts.remove_user(cust, other.user_id)
    assert "Riverbend - Main has no Base Manager left in Customer Threats, Upset Customers, Low Sentiment Calls" \
        in out["notes"][0]


def test_moving_the_last_manager_off_a_team_is_noted():
    api, c, cust = base()
    t = cust.teams[0]
    east = c.accounts.add_team(cust, EAST, EAST_CONN)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t], invite=False)
    r = c.accounts.move_user(cust, m.user_id, from_team=t, to_team=east)
    assert any("Riverbend - Main has no Base Manager left" in n for n in r.notes)


def test_the_last_base_user_leaving_a_team_empties_its_lists():
    api, c, cust = base()
    t = cust.teams[0]
    east = c.accounts.add_team(cust, EAST, EAST_CONN)
    u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t, east], line="900", invite=False)
    c.accounts.move_user(cust, u.user_id, from_team=t, to_team=east)
    c.accounts.remove_user(cust, u.user_id)
    assert api.fa_numbers(t.location_id) == api.fa_numbers(east.location_id) == []
    assert api.numbers(m.user_id) == ["900"]


def test_re_running_every_people_helper_writes_nothing():
    api, c, cust = base()
    t = cust.teams[0]
    east = c.accounts.add_team(cust, EAST, EAST_CONN)

    def everyone():
        c.accounts.add_base_user(cust, person(1), team=t, line="201")
        c.accounts.add_base_user(cust, person(2), team=east, line="301")
        c.accounts.add_base_manager(cust, person(9), teams=[t, east], line="900", company_reports=True)
        c.accounts.add_integration_user(cust, person(7))
        c.accounts.sync_lines(cust)
        c.accounts.activate_alerts(cust)
    everyone()
    start = len(api._calls)
    everyone()
    assert api.writes_since(start) == []


# ---------------------------------------------------------------------- S1: nested secrets


def test_nested_secrets_are_hidden_and_assignment_wraps():
    cs = ic.ConnectorSpec(type="examplepbx", config={"auth": {"api_key": "NESTED-1"}, "Credentials": "CRED-2",
                                                     "pwd": "PWD-3", "hosts": [{"name": "a", "token": "TOK-4"}],
                                                     "host": "pbx.example.com"})
    cust = ic.CustomerSpec(company_name="x", admin=person(1), team=EAST, connector=cs)
    text = repr(cs) + repr(cust) + str(cs.config) + repr(cs.config["hosts"])
    for secret in ("NESTED-1", "CRED-2", "PWD-3", "TOK-4"):
        assert secret not in text
    assert "pbx.example.com" in text
    cs.config = {"nested": {"client_secret": "LATER-5"}}
    cs.config["extra"] = {"password": "LATER-6"}
    assert "LATER-5" not in repr(cs) and "LATER-6" not in repr(cs)
    assert cs.config["nested"]["client_secret"] == "LATER-5"  # sent as given
    with pytest.raises(ic.InvalidRequestError):
        cs.config = "not a mapping"  # type: ignore[assignment]


# ---------------------------------------------------------------------- S4: sync_lines and "other"


def test_sync_lines_never_strips_a_line_whose_owner_reads_as_other():
    api, c, cust = base()
    t = cust.teams[0]
    u = c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    m = c.accounts.add_base_manager(cust, person(9), teams=[t], line="900", invite=False)
    api._groups[t.groups.customer_threats]["members"].append(u.user_id)  # put in an alert group in the app
    assert [x.license for x in c.accounts.list_members(cust) if x.user_id == u.user_id] == ["other"]
    plan = c.accounts.sync_lines(cust, dry_run=True)["teams"][t.location_id]
    assert plan["other"] == [u.user_id] and plan["first_alert"] == {"add": [], "remove": []} and plan["holders"] == {}
    c.accounts.sync_lines(cust)
    assert api.fa_numbers(t.location_id) == ["201"] and api.numbers(m.user_id, t.connector_id) == ["201"]


# ---------------------------------------------------------------------- S5: connector stops


def test_connector_timeout_stops_at_the_end_and_a_rerun_completes():
    api = FakeAPI(connector_outcome="connecting")
    c = api.client()
    slow = ic.ConnectorSpec.netsapiens(CONN.config["api_url"], CONN.config["domain"], "test-key-123", timeout=0)
    with pytest.raises(ic.AccountError) as e:
        c.accounts.create_customer(spec(connector=slow))
    err = e.value
    assert err.step == "connectors" and isinstance(err.cause, ic.ConnectorTimeoutError)
    assert err.result.teams[0].rules.low_sentiment and err.result.management.groups.weekly_reports
    assert err.result.teams[0].connector_status == "connecting"
    api.connector_outcome = "active"  # applies to new connection attempts, not to the waiting ones
    normal = ic.ConnectorSpec.netsapiens(CONN.config["api_url"], CONN.config["domain"], "test-key-123", timeout=60)
    done = c.accounts.create_customer(spec(connector=normal, company_id=err.result.company_id))
    assert done.teams[0].connector_status == "active" and done.management.connector_status == "active"
    assert api.count("POST", r"/locations/[^/]+/connectors/[^/]+/reactivate") == 2  # each waiting one restarted once


def test_connector_outcome_applies_to_new_connectors_and_settle_connector_settles_one():
    api = FakeAPI(connector_outcome="stuck")
    c = api.client()
    with pytest.raises(ic.AccountError):
        c.accounts.create_customer(spec(connector=ic.ConnectorSpec.netsapiens(
            CONN.config["api_url"], CONN.config["domain"], "test-key-123", timeout=30)))
    api.connector_outcome = "active"
    waiting = [x for x in api._connectors.values()]
    assert all(x["status"] == "connecting" for x in waiting)  # not flipped by the knob
    assert api.settle_connector(waiting[0]["id"]) == 1 and api.settle_connector(waiting[1]["location_id"], "error") == 1
    assert [x["status"] for x in waiting] == ["active", "error"]


def test_add_team_and_set_connector_stop_on_a_connector_error():
    api, c, cust = base()
    api.connector_outcome = "error"
    with pytest.raises(ic.AccountError) as e:
        c.accounts.add_team(cust, EAST, EAST_CONN)
    assert isinstance(e.value.cause, ic.ConnectorError) and isinstance(e.value.result, ic.Team)
    assert e.value.result.rules.low_sentiment
    api2 = FakeAPI(connector_outcome="error")
    c2 = api2.client()
    bare = c2.accounts.create_customer(spec(connector=None, sso_domain=None))
    with pytest.raises(ic.AccountError) as e2:
        c2.accounts.set_connector(bare, CONN)
    assert e2.value.step == "connectors" and e2.value.cause.state_reason == "invalid_permissions"


# ---------------------------------------------------------------------- N2: monitor-all


def test_people_helpers_switch_monitor_all_off_on_teams_they_touch():
    api, c, cust = base()
    t = cust.teams[0]
    api._ih_config[t.location_id] = True
    c.accounts.add_base_user(cust, person(1), team=t, line="201", invite=False)
    assert api._ih_config[t.location_id] is False
    api._ih_config[t.location_id] = True
    c.accounts.sync_lines(cust, dry_run=True)
    assert api._ih_config[t.location_id] is True  # a dry run writes nothing
    c.accounts.sync_lines(cust)
    assert api._ih_config[t.location_id] is False


# ---------------------------------------------------------------------- N5: the fake follows the API


def test_fake_refuses_a_duplicate_email():
    api, c, cust = base()
    body = {"email": "dup@example.com", "first_name": "A", "last_name": "B", "role": "frontline_user"}
    c.users.create_company_user(cust.company_id, body)
    with pytest.raises(ic.ConflictError):
        c.users.create_company_user(cust.company_id, body)


# ---------------------------------------------------------------------- conversation layer


@pytest.fixture
def user_api():
    a = FakeAPI(role="frontline_user")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cid, aid = new_id(), new_id()
    a._call_rows = [{"id": cid, "call_date": now, "caller_name": "+1 555 867 5309", "caller_number": "+15558675309",
                    "callee_name": "WIRELESS 5558675309", "callee_number": "5558675309"}]
    a._alert_rows = [{"id": aid, "call_id": cid, "call_date": now, "caller_name": "CALLER 555-867-5309",
                     "caller_number": "+15558675309", "summary": "billing question", "keywords": ["Upset Customer"]}]
    a._call_details[cid] = dict(a._call_rows[0])
    a.ids = (cid, aid)
    return a


def test_numbers_inside_names_are_masked(user_api):
    b = user_api.client().conversations.calls()[0]
    assert (b.caller_name, b.callee_name, b.callee_number) == ("***5309", "WIRELESS ***5309", "***5309")
    a = user_api.client().conversations.alerts()[0]
    assert a.caller_name == "CALLER ***5309"
    assert ic.conversations.mask_name("Suite 1200 Desk") == "Suite 1200 Desk"  # four digits are kept
    full = user_api.client(mask_numbers=False).conversations.calls()[0]
    assert full.caller_name == "+1 555 867 5309"


def test_alert_search_matches_text_and_an_exact_id(user_api):
    conv = user_api.client().conversations
    cid, aid = user_api.ids
    assert conv.alert(aid).id == aid  # the spec: search matches an exact lowercase alert id
    assert len(user_api.client().alerts.list_alerts(search="billing").items) == 1


def test_app_links(user_api):
    cid, aid = user_api.ids
    conv = user_api.client().conversations
    b, a = conv.calls()[0], conv.alerts()[0]
    assert b.link == f"https://app.intelligence.cloud/after-call-copilot/calls/{cid}"
    assert a.link == f"https://app.intelligence.cloud/first-alert-copilot/alerts/{aid}"
    assert conv.reference(b).link == b.link and conv.reference(a).link == a.link
    assert conv.reference(cid).kind == "call"
    custom = user_api.client(app_url="https://portal.example.com/").conversations
    assert custom.reference(cid).link == f"https://portal.example.com/after-call-copilot/calls/{cid}"
    assert custom.calls()[0].link.startswith("https://portal.example.com/after-call-copilot/calls/")
    for bad in ("http://portal.example.com", "portal.example.com", ""):
        with pytest.raises(ic.InvalidRequestError):
            ic.Client(email="x@example.com", password="pw", app_url=bad)
    assert "5309" not in repr(b) and "billing" not in repr(a)


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize("day,offset", [(date(2026, 7, 1), -4), (date(2026, 1, 15), -5)])
def test_day_window_uses_that_dates_offset(new_york, day, offset):
    conv = FakeAPI(role="frontline_user").client().conversations
    start, end = conv._window(day, None, None)
    assert start.utcoffset() == timedelta(hours=offset) and (start.hour, start.minute) == (0, 0)
    assert end == start + timedelta(days=1) - timedelta(seconds=1)


def test_day_window_across_a_clock_change(new_york):
    conv = FakeAPI(role="frontline_user").client().conversations
    start, end = conv._window(date(2026, 3, 8), None, None)  # clocks go forward: a 23-hour day
    assert (end.hour, end.minute, end.second) == (23, 59, 59)
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=23, seconds=-1)


# ---------------------------------------------------------------------- a running connector may report "connected"


def test_a_connector_that_reports_connected_is_running():
    api = FakeAPI(connector_outcome="connected")
    c = api.client()
    cust = c.accounts.create_customer(spec(connector=CONN))
    assert cust.teams[0].connector_status == "connected" and cust.management.connector_status == "connected"
    before = len([x for x in api._calls if x[0] != "GET"])
    again = c.accounts.create_customer(spec(connector=CONN, company_id=cust.company_id))
    assert len([x for x in api._calls if x[0] != "GET"]) == before  # nothing written on the re-run
    user = c.accounts.add_base_user(again, person(1), team=again.teams[0], line="201", invite=False)
    assert user.lines == ["201"]


# ---------------------------------------------------------------------- network failures carry no request


def _chain(exc):
    seen = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__ or getattr(exc, "cause", None)
    return seen


@pytest.mark.parametrize("failure, kind, code", [
    (httpx.ConnectError, "transport", "network_error"),
    (httpx.ReadTimeout, "timeout", "timeout"),
])
def test_a_network_failure_at_sign_in_keeps_no_request(failure, kind, code):
    def down(request):
        raise failure("no route", request=request)

    c = ic.Client(email="admin@example.com", password="pw-do-not-keep", transport=httpx.MockTransport(down),
                  max_retries=0)
    with pytest.raises(ic.NetworkError) as e:
        c.login()
    assert e.value.kind == kind and e.value.code == code and e.value.status == 0
    for x in _chain(e.value):
        assert not isinstance(x, httpx.HTTPError) and not hasattr(x, "request")
    assert "pw-do-not-keep" not in repr(e.value) + str(e.value)


def test_a_network_failure_on_a_connector_keeps_no_key():
    api = FakeAPI()

    def down(request):
        if request.method == "POST" and request.url.path.endswith("/connectors"):
            raise httpx.ConnectError("no route", request=request)
        return api(request)

    c = ic.Client(email="integration@example.com", password="pw", transport=httpx.MockTransport(down), max_retries=0)
    with pytest.raises(ic.AccountError) as e:
        c.accounts.create_customer(spec(connector=CONN))
    chain = _chain(e.value)
    assert any(isinstance(x, ic.NetworkError) for x in chain)
    for x in chain:
        assert not isinstance(x, httpx.HTTPError) and not hasattr(x, "request")
        assert "test-key" not in repr(x) + str(x)
