"""Pins how many requests the common helpers make, measured against the fake (sign-in not counted).
The README's "How many requests" table quotes these numbers: change both together."""
from __future__ import annotations

import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FakeAPI

# helper -> (1-team customer, 10-team customer); each measured with a fresh client, so GET /me is included
EXPECTED = {
    "create_customer": (34, 34),
    "add_team (2nd team)": (None, 23),
    "add_team (10th team)": (None, 23),
    "create_customer, re-run": (18, 18),
    "add_base_user": (36, 90),
    "add_base_manager (every team)": (32, 158),
    "activate_alerts (Customer)": (15, 105),
    "set_alerts (both phrase alerts, Customer)": (8, 62),
    "activate_alerts (company id)": (21, 120),
    "sync_lines (Customer)": (11, 65),
    "sync_lines (company id)": (19, 100),
    "license_report (Customer)": (8, 35),
    "license_report (company id)": (16, 70),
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

    for label, call in (
            # each on a freshly seeded customer: two Base Users per team, one manager, alert rules off
            ("activate_alerts (Customer)", lambda a, sc: a.activate_alerts(sc.customer)),
            ("activate_alerts (company id)", lambda a, sc: a.activate_alerts(sc.company_id)),
            ("set_alerts (both phrase alerts, Customer)", lambda a, sc: a.set_alerts(sc.customer, ic.AlertSettings(
                customer_threat=ic.AlertSetting(phrases=["example phrase one"]),
                upset_customer=ic.AlertSetting(phrases=["example phrase two"])))),
            ("sync_lines (Customer)", lambda a, sc: a.sync_lines(sc.customer)),
            ("sync_lines (company id)", lambda a, sc: a.sync_lines(sc.company_id)),
            ("license_report (Customer)", lambda a, sc: a.license_report(sc.customer)),
            ("license_report (company id)", lambda a, sc: a.license_report(sc.company_id))):
        fresh = FakeAPI()
        sc = fresh.seed_customer(teams=teams)
        start = len(fresh.requests)
        call(fresh.client(role="admin").accounts, sc)
        out[label] = len(fresh.requests) - start

    ids = api.seed_calls(3)
    start = len(api.requests)
    api.client(role="user").conversations.calls()
    out["calls (one page)"] = len(api.requests) - start
    start = len(api.requests)
    api.client(role="user").conversations.brief(ids[0])
    out["brief"] = len(api.requests) - start
    return out


def ten_team_setup() -> int:
    """A ten-team customer end to end with a Customer object: create, nine add_team, both phrase alerts,
    one manager per team, three Base Users per team, activate."""
    api = FakeAPI()
    acc = api.client(role="admin").accounts
    cust = acc.create_customer(_spec())
    for i in range(1, 10):
        acc.add_team(cust, ic.TeamSpec(f"Riverbend - Team {i + 1}", f"{100 + i} River Rd", "Springfield", "IL", "US",
                                       "62701", "service-providers"),
                     ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", f"riverbend{i + 1}.example.com",
                                                 "example-key"))
    acc.set_alerts(cust, ic.AlertSettings(customer_threat=ic.AlertSetting(phrases=["example phrase one"]),
                                          upset_customer=ic.AlertSetting(phrases=["example phrase two"])))
    for i, t in enumerate(cust.teams):
        acc.add_base_manager(cust, ic.PersonSpec(f"manager{i}@example.com", "Team", f"Manager {i}"), teams=[t],
                             line=f"20{i:02d}", invite=False)
        for j in range(3):
            acc.add_base_user(cust, ic.PersonSpec(f"user{i}{j}@example.com", "Base", f"User {i}{j}"), team=t,
                              line=f"3{i:02d}{j}", invite=False)
    acc.activate_alerts(cust)
    return len(api.requests)


TEN_TEAM_SETUP = 2497  # about 8.3 minutes at the published 5 requests a second


def test_ten_team_setup_total():
    assert ten_team_setup() == TEN_TEAM_SETUP


@pytest.mark.parametrize("col,teams", [(0, 1), (1, 10)])
def test_request_counts(col, teams):
    got = measure(teams)
    want = {k: v[col] for k, v in EXPECTED.items()}
    assert got == want
