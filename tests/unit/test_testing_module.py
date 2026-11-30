"""intelligence_cloud.testing: the README examples run end to end, the knobs work, and the fake refuses
requests the published spec does not define."""
from __future__ import annotations

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import CONNECTOR_OUTCOMES, FakeAPI, FakeRequest, SeededCustomer


# ---------------------------------------------------------------------- the README examples


def test_readme_account_example():
    api = FakeAPI()
    seeded = api.seed_customer()
    admin = api.client(role="admin")
    team = seeded.customer.teams[0]
    member = admin.accounts.add_base_user(seeded.customer, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                          team=team, line="2109")
    assert member.license == "base_user"
    assert ("POST", f"/companies/{seeded.company_id}/users") in api.writes
    assert api.fa_numbers(team.location_id)[-1] == "2109"
    start = len(api.requests)
    admin.accounts.add_base_user(seeded.customer, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                 team=team, line="2109")
    assert api.writes_since(start) == []  # safe to re-run


def test_readme_conversation_example():
    api = FakeAPI()
    ids = api.seed_calls(3)
    me = api.client(role="user")
    briefs = me.conversations.calls()
    assert [b.id for b in briefs] == ids
    assert briefs[0].caller_number.startswith("***")
    assert me.conversations.brief(ids[0]).key_points == ["Asked about an appointment"]
    assert len(me.conversations.open_tasks()) == 3 and len(me.conversations.alerts()) == 2
    with pytest.raises(ic.WrongLoginError):
        api.client(role="admin").conversations.calls()


def test_readme_failed_then_resumed_example():
    api = FakeAPI()
    seeded = api.seed_customer()
    admin = api.client(role="admin")
    api.fail_write(2)  # the second write of the next call fails
    with pytest.raises(ic.AccountError) as e:
        admin.accounts.add_base_user(seeded.customer, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                     team=seeded.customer.teams[0], line="2109")
    assert e.value.find(ic.ValidationError) is not None
    again = admin.accounts.add_base_user(seeded.customer, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                         team=seeded.customer.teams[0], line="2109")
    assert again.user_id == e.value.result.user_id


# ---------------------------------------------------------------------- seed data and knobs


def test_seed_customer_is_fictional_and_complete():
    api = FakeAPI()
    seeded = api.seed_customer(teams=2)
    assert isinstance(seeded, SeededCustomer) and len(seeded.customer.teams) == 2
    assert all(e.endswith("@example.com") for e in list(seeded.base_users) + list(seeded.managers))
    assert len(seeded.base_users) == 4 and len(seeded.managers) == 1
    assert api.requests == [] and api.writes == []  # the log starts clean
    report = api.client(role="admin").accounts.license_report(seeded.company_id)
    assert (report["base_user"], report["base_manager"], report["teams"]) == (4, 1, 2)


@pytest.mark.parametrize("outcome", CONNECTOR_OUTCOMES)
def test_connector_outcomes(outcome):
    api = FakeAPI(connector_outcome=outcome)
    seeded = api.seed_customer(people=False)  # seeding always succeeds
    admin = api.client(role="admin")
    team = ic.TeamSpec("Riverbend - East", "9 Lake St", "Springfield", "IL", "US", "62702", "service-providers")
    conn = ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend-east.example.com", "example-key",
                                       timeout=60)
    if outcome in ("active", "connected"):
        assert admin.accounts.add_team(seeded.customer, team, conn).connector_status == outcome
    else:
        with pytest.raises(ic.AccountError) as e:
            admin.accounts.add_team(seeded.customer, team, conn)
        expected = ic.ConnectorTimeoutError if outcome == "stuck" else ic.ConnectorError
        assert isinstance(e.value.cause, expected)


def test_network_down_and_rate_limited():
    api = FakeAPI()
    me = api.client(role="user", max_retries=1)
    api.network_down()
    with pytest.raises(ic.NetworkError):
        me.conversations.calls()
    api.network_down(False)
    api.rate_limit(count=5, retry_after=120)
    with pytest.raises(ic.RateLimitError) as e:
        me.conversations.calls()
    assert e.value.retry_after == 120
    api.rate_limit(0)
    assert me.conversations.calls() == []


def test_request_log():
    api = FakeAPI()
    api.seed_calls(1)
    api.client(role="user").conversations.calls()
    last = api.requests[-1]
    assert isinstance(last, FakeRequest) and last.method == "GET" and last.path == "/calls"
    assert last.operation == "listCalls" and "date_from" in last.query
    assert api.count("GET", r"/calls") == 1


# ---------------------------------------------------------------------- strictness


def raw(api):
    return httpx.Client(base_url="https://app.intelligence.cloud/api/v1", transport=httpx.MockTransport(api))


def test_unknown_path_is_refused():
    api = FakeAPI()
    r = raw(api).get("/calls/export/all")
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    assert raw(api).delete("/companies/x").status_code == 404  # a method the path does not have


def test_unknown_query_parameter_is_refused():
    api = FakeAPI()
    r = raw(api).get("/calls", params={"page_size": 10})
    assert r.status_code == 400 and "page_size" in r.json()["error"]["message"]


def test_missing_required_body_field_is_refused():
    api = FakeAPI()
    r = raw(api).post("/locations/l1/user-groups", json={"member_ids": []})
    assert r.status_code == 422 and "group_name" in r.json()["error"]["message"]
    assert raw(api).post("/auth/login", json={"email": "a@example.com"}).status_code == 422


def test_strictness_can_be_switched_off():
    api = FakeAPI(strict=False)
    assert raw(api).get("/nothing/here").status_code == 501


def test_the_readme_testing_section_runs_as_written():
    import re
    from pathlib import Path
    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    section = readme[readme.index("## Testing your code"):readme.index("## Running helpers from more than one process")]
    code = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    ns: dict = {}
    exec(compile(code, "README.md", "exec"), ns)
    tests = [v for k, v in ns.items() if k.startswith("test_")]
    assert len(tests) == 3
    for t in tests:
        t()
