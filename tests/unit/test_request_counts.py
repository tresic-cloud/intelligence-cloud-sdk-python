"""Pins how many requests the common helpers make, measured against the fake (sign-in not counted).
The README's "How many requests" table quotes these numbers: change both together."""
from __future__ import annotations

import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FakeAPI

# helper -> (1-team customer, 10-team customer); each measured with a fresh client, so GET /me is included
EXPECTED = {
    "create_customer": (35, 35),
    "add_team (2nd team)": (None, 25),
    "add_team (10th team)": (None, 25),
    "create_customer, re-run": (19, 19),
    "add_base_user": (36, 90),
    "add_base_manager (every team)": (33, 168),
    "activate_alerts": (18, 117),
    "calls (one page)": (2, 2),
    "brief": (3, 3),
}


def _spec():
    return ic.CustomerSpec(
        company_name="Riverbend Auto Group",
        admin=ic.PersonSpec("pat.lee@example.com", "Pat", "Lee", phone_number="+15555550100"),
        team=ic.TeamSpec("Riverbend - Main", "100 River Rd", "Springfield", "IL", "US", "62701", "service-providers"),
        connector=ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend1.example.com",
                                              "example-key"),
        mfa_off=True)


def measure(teams: int) -> dict:
    out = {}
    api = FakeAPI()
    start = len(api.requests)
    cust = api.client(role="admin").accounts.create_customer(_spec())
    out["create_customer"] = len(api.requests) - start
    out["add_team (2nd team)"] = out["add_team (10th team)"] = None
    for i in range(1, teams):
        start = len(api.requests)
        api.client(role="admin").accounts.add_team(cust, ic.TeamSpec(
            f"Riverbend - Team {i + 1}", f"{100 + i} River Rd", "Springfield", "IL", "US", "62701", "service-providers"),
            ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", f"riverbend{i + 1}.example.com", "example-key"))
        if i == 1:
            out["add_team (2nd team)"] = len(api.requests) - start
        if i == 9:
            out["add_team (10th team)"] = len(api.requests) - start
    start = len(api.requests)
    api.client(role="admin").accounts.create_customer(ic.CustomerSpec(**{**vars(_spec()), "company_id": cust.company_id}))
    out["create_customer, re-run"] = len(api.requests) - start

    api = FakeAPI()
    seeded = api.seed_customer(teams=teams)  # two Base Users per team and one manager on every team
    start = len(api.requests)
    api.client(role="admin").accounts.add_base_user(seeded.company_id, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                                    team=seeded.customer.teams[0].location_id, line="2999")
    # by company id, as most callers store it: the layout is read first
    out["add_base_user"] = len(api.requests) - start
    start = len(api.requests)
    api.client(role="admin").accounts.add_base_manager(seeded.customer, ic.PersonSpec("lee.park@example.com", "Lee", "Park"),
                                                       teams=list(seeded.customer.teams), line="2002")
    out["add_base_manager (every team)"] = len(api.requests) - start
    start = len(api.requests)
    api.client(role="admin").accounts.activate_alerts(seeded.customer)
    out["activate_alerts"] = len(api.requests) - start

    ids = api.seed_calls(3)
    start = len(api.requests)
    api.client(role="user").conversations.calls()
    out["calls (one page)"] = len(api.requests) - start
    start = len(api.requests)
    api.client(role="user").conversations.brief(ids[0])
    out["brief"] = len(api.requests) - start
    return out


@pytest.mark.parametrize("col,teams", [(0, 1), (1, 10)])
def test_request_counts(col, teams):
    got = measure(teams)
    want = {k: v[col] for k, v in EXPECTED.items()}
    assert got == want
