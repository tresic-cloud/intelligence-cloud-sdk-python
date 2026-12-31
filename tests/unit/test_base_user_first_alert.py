"""0.5.1: Base Users have First Alert for the alerts assigned to them, and every published operation has a method."""
from __future__ import annotations

import json

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FAKE_API_KEY, FakeAPI


def _seeded():
    api = FakeAPI()
    sc = api.seed_customer(teams=1)
    c = api.client(role="admin")
    return api, c, sc.customer, sc.customer.teams[0], next(iter(sc.base_users.values()))


def _license(c, cust, uid):
    return next(m.license for m in c.accounts.list_members(cust) if m.user_id == uid)


def test_a_base_user_has_first_alert_and_joins_no_group():
    api, c, cust, team, uid = _seeded()
    row = api._users[uid]["_products"][team.location_id]
    assert row == {"after-call-copilot", "first-alert-copilot"}
    assert all(uid not in g["members"] for g in api._groups.values())
    assert _license(c, cust, uid) == "base_user"


def test_after_call_alone_is_still_a_base_user():
    api, c, cust, team, uid = _seeded()
    api._users[uid]["_products"][team.location_id] = {"after-call-copilot"}
    assert _license(c, cust, uid) == "base_user"


def test_in_an_alert_group_they_are_other():
    api, c, cust, team, uid = _seeded()
    api._groups[team.groups.upset_customers]["members"].append(uid)
    assert _license(c, cust, uid) == "other"


def test_remove_user_releases_the_line_of_a_base_user_with_first_alert():
    api, c, cust, team, uid = _seeded()
    line = api._mappings[uid][0]["monitored_numbers"][0]
    c.accounts.remove_user(cust, uid)
    config = c.first_alert.get_first_alert_config(team.location_id)
    assert line not in json.dumps(config)


A, B = "0193a000-0000-7000-8000-00000000000a", "0193a000-0000-7000-8000-00000000000b"
CASES = [
    ("GET", f"/resellers/{A}", lambda c: c.resellers.get_reseller(A)),
    ("POST", f"/companies/{A}/users/{B}/products/first-alert-copilot/enable",
     lambda c: c.products.enable_company_user_product(A, B, "first-alert-copilot")),
    ("POST", f"/companies/{A}/users/{B}/products/first-alert-copilot/disable",
     lambda c: c.products.disable_company_user_product(A, B, "first-alert-copilot")),
    ("GET", "/alerts/assignees", lambda c: c.alerts.list_alert_holders()),
    ("PATCH", f"/alerts/{A}", lambda c: c.alerts.assign_alert(A, {"assignee_user_id": B, "expected_assignee_user_id": None})),
    ("GET", f"/alerts/{A}/assignees", lambda c: c.alerts.list_alert_assignees(A)),
    ("POST", f"/alerts/{A}/status-changes", lambda c: c.alerts.change_alert_status(
        A, {"status": "resolved", "expected_status": "new", "expected_assignee_user_id": None})),
    ("GET", f"/alerts/{A}/status-changes", lambda c: c.alerts.list_alert_status_changes(A)),
    ("GET", f"/alerts/{A}/status-changes/{B}", lambda c: c.alerts.get_alert_status_change(A, B)),
    ("GET", f"/alerts/{A}/activity", lambda c: c.alerts.list_alert_activity(A)),
]


@pytest.mark.parametrize("method,path,call", CASES, ids=[f"{m} {p}" for m, p, _ in CASES])
def test_new_operations_send_the_published_request(method, path, call):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"data": {}, "meta": {"has_more": False, "next_cursor": None}})

    call(ic.Client(api_key=FAKE_API_KEY, transport=httpx.MockTransport(handler)))
    assert [(r.method, r.url.path) for r in seen] == [(method, "/api/v1" + path)]
    if method == "PATCH":  # a null that clears or expects nobody is sent, not dropped
        assert json.loads(seen[0].content) == {"assignee_user_id": B, "expected_assignee_user_id": None}
