"""The account layer against the in-memory fake API."""
from __future__ import annotations

import logging
import re
import warnings

import pytest

import intelligence_cloud as ic
from intelligence_cloud.accounts import TEAM_GROUPS

from .fake_api import RESELLER, FakeAPI, new_id

COMPANY = "Riverbend Auto Group"
MGMT = COMPANY + " - Management"
TEAM = ic.TeamSpec(name="Riverbend - Main", street="1 River Rd", city="Springfield", state="IL",
                   country="US", zipcode="62701", vertical="service-providers")
EAST = ic.TeamSpec(name="Riverbend - East", street="9 Lake St", city="Springfield", state="IL",
                   country="US", zipcode="62702", vertical="service-providers")
CONN = ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend.example.com", "test-key-123")
EAST_CONN = ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend-east.example.com", "test-key-456")
THREAT = ["example threat one", "example threat two"]
UPSET = ["example upset one"]
ALERTS = ic.AlertSettings(customer_threat=ic.AlertSetting(phrases=THREAT),
                          upset_customer=ic.AlertSetting(phrases=UPSET))
ALERT_GROUPS = ("Customer Threats", "Upset Customers", "Low Sentiment Calls")


def spec(**kw):
    base = dict(company_name=COMPANY,
                admin=ic.PersonSpec("pat@example.com", "Pat", "Lee", phone_number="+15555550100"),
                team=TEAM, connector=CONN, alerts=ALERTS, mfa_off=True, sso_domain="riverbend.example.com")
    base.update(kw)
    return ic.CustomerSpec(**base)


def person(n):
    return ic.PersonSpec(email=f"user{n}@example.com", first_name="U", last_name=str(n))


def rule(api, lid, name):
    return next(r for r in api._rules.values() if r["location_id"] == lid and r["name"] == name)


def invariants(api):
    """Monitor-all off everywhere, no alert email on for anyone, no rules at Management."""
    assert not any(api._ih_config.values())
    assert all(p["masterEnabled"] is False for p in api._email_prefs.values())
    mgmt = [lid for lid, loc in api._locations.items() if loc["location_name"].endswith(" - Management")]
    assert not [r for r in api._rules.values() if r["location_id"] in mgmt]


@pytest.fixture
def api():
    return FakeAPI()


@pytest.fixture
def client(api):
    return api.client()


@pytest.fixture
def customer(client):
    return client.accounts.create_customer(spec())


# ---------------------------------------------------------------------- create


def test_create_follows_the_setup_flow(api, client):
    cust = client.accounts.create_customer(spec())
    order = [("POST", r"/resellers/[^/]+/companies"), ("PATCH", r"/companies/[^/]+"),
             ("POST", r"/companies/[^/]+/domains"), ("POST", r"/companies/[^/]+/locations"),
             ("POST", r"/locations/[^/]+/connectors"), ("POST", r"/locations/[^/]+/user-groups"),
             ("POST", r"/locations/[^/]+/first-alert/rules"), ("POST", r"/locations/[^/]+/insights-hub/setup")]
    seq = api.writes_since()
    pos = -1
    for m, pat in order:
        pos = next(i for i, (mm, pp) in enumerate(seq) if mm == m and re.match("^" + pat + "$", pp) and i > pos)
    company = api._companies[cust.company_id]
    assert company["mfa_enforced"] is False
    assert company["enabled_products"] == ["after-call-copilot", "first-alert-copilot", "insights-hub"]
    team, mgmt = cust.teams[0], cust.management
    assert (team.name, team.kind, mgmt.name, mgmt.kind) == ("Riverbend - Main", "team", MGMT, "management")
    assert api.count("POST", r"/companies/[^/]+/locations") == 2
    # five groups on the team, the weekly reports group at Management
    assert sorted(g["group_name"] for g in api._groups.values() if g["location_id"] == team.location_id) == \
        sorted(TEAM_GROUPS.values())
    assert [g["group_name"] for g in api._groups.values() if g["location_id"] == mgmt.location_id] == \
        ["Insights Hub Weekly Reports"]
    # three rules, switched off, each routed to its group, at the documented levels and priorities
    ct, uc, ls = (rule(api, team.location_id, n) for n in ("Customer Threat", "Upset Customer", "Low Sentiment"))
    assert (ct["priority"], uc["priority"], ls["priority"]) == ("high", "medium", "low")
    assert ct["triggers"] == [{"trigger_type": "sentiment", "config": {"operator": "lt", "threshold": -20}},
                              {"trigger_type": "keyword_match", "config": {"keywords": THREAT, "match_logic": "any"}}]
    assert uc["triggers"][0]["config"]["threshold"] == -20 and uc["triggers"][1]["config"]["keywords"] == UPSET
    assert ls["triggers"] == [{"trigger_type": "sentiment", "config": {"operator": "lt", "threshold": -40}}]
    assert ct["match_logic"] == uc["match_logic"] == "all" and ls["match_logic"] == "any"
    assert ct["groups"] == [{"id": team.groups.customer_threats}]
    assert uc["groups"] == [{"id": team.groups.upset_customers}]
    assert ls["groups"] == [{"id": team.groups.low_sentiment_calls}]
    assert not any(r["enabled"] for r in api._rules.values())
    assert (team.rules.customer_threat, team.rules.upset_customer, team.rules.low_sentiment) == (ct["id"], uc["id"], ls["id"])
    assert mgmt.rules == ic.TeamRules()
    # connector on each location, named "<location> phone system"
    names = sorted(c["name"] for c in api._connectors.values())
    assert names == sorted([f"{MGMT} phone system", "Riverbend - Main phone system"])
    assert team.connector_status == mgmt.connector_status == "active" and team.connector_id != mgmt.connector_id
    assert api._ih_setup[team.location_id]["group_access"] == [team.groups.insights_hub_access]
    assert cust.sso_txt_record == {"name": "_ic-verify.riverbend.example.com", "value": "abc"}
    assert cust.pending == [] and "company" in cust.created
    loc_body = next(b for m, p, b in api._bodies if m == "POST" and p.endswith("/locations"))
    assert set(loc_body) == {"location_name", "street", "city", "state", "country", "zipcode", "vertical_id",
                             "enabled_products"}
    invariants(api)


def test_rerun_writes_nothing(api, client, customer):
    start = len(api._calls)
    again = client.accounts.create_customer(spec(company_id=customer.company_id))
    assert api.writes_since(start) == []
    assert again.company_id == customer.company_id and again.teams[0].location_id == customer.teams[0].location_id
    assert again.teams[0].rules == customer.teams[0].rules and again.management.groups == customer.management.groups
    assert not again.created and again.existing


def test_rerun_switches_monitor_all_off(api, client, customer):
    api._ih_config[customer.teams[0].location_id] = True
    api._ih_config[customer.management.location_id] = True
    client.accounts.create_customer(spec())
    assert not any(api._ih_config.values())


def test_create_without_phrases_leaves_them_pending(api, client):
    cust = client.accounts.create_customer(spec(alerts=None))
    team = cust.teams[0]
    assert cust.pending == ["customer_threat", "upset_customer"]
    assert [r["name"] for r in api._rules.values()] == ["Low Sentiment"]
    assert len([g for g in api._groups.values() if g["location_id"] == team.location_id]) == 5
    changed = client.accounts.set_alerts(cust, ALERTS)
    assert len(changed) == 2 and cust.pending == []
    assert rule(api, team.location_id, "Customer Threat")["triggers"][1]["config"]["keywords"] == THREAT
    assert client.accounts.get_customer(cust.company_id).pending == []
    start = len(api._calls)
    assert client.accounts.set_alerts(cust, ALERTS) == [] and api.writes_since(start) == []


def test_alert_levels_and_phrases_change_independently(api, client, customer):
    lid = customer.teams[0].location_id
    client.accounts.set_alerts(customer, ic.AlertSettings(customer_threat=ic.AlertSetting(sentiment_below=-30),
                                                          low_sentiment=ic.AlertSetting(sentiment_below=-55)))
    ct = rule(api, lid, "Customer Threat")
    assert ct["triggers"][0]["config"]["threshold"] == -30 and ct["triggers"][1]["config"]["keywords"] == THREAT
    assert rule(api, lid, "Low Sentiment")["triggers"][0]["config"]["threshold"] == -55
    client.accounts.set_alerts(customer, ic.AlertSettings(customer_threat=ic.AlertSetting(phrases=["example new"])))
    ct = rule(api, lid, "Customer Threat")
    assert ct["triggers"][0]["config"]["threshold"] == -30 and ct["triggers"][1]["config"]["keywords"] == ["example new"]
    assert rule(api, lid, "Upset Customer")["triggers"][1]["config"]["keywords"] == UPSET


@pytest.mark.parametrize("bad", [ic.AlertSetting(sentiment_below=0), ic.AlertSetting(sentiment_below=-101),
                                 ic.AlertSetting(phrases=[]), ic.AlertSetting(phrases="one phrase")])
def test_bad_alert_settings_are_refused_before_any_write(api, client, bad):
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.create_customer(spec(alerts=ic.AlertSettings(customer_threat=bad)))
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.create_customer(spec(alerts=ic.AlertSettings(
            low_sentiment=ic.AlertSetting(phrases=["x"]))))
    assert api.writes_since() == []


def test_set_alerts_keeps_on_off_state(api, client, customer):
    lid = customer.teams[0].location_id
    rule(api, lid, "Customer Threat")["enabled"] = True
    client.accounts.set_alerts(customer, ic.AlertSettings(customer_threat=ic.AlertSetting(sentiment_below=-25)))
    assert rule(api, lid, "Customer Threat")["enabled"] is True
    assert rule(api, lid, "Upset Customer")["enabled"] is False


def test_inactive_company_needs_reactivate(api, client, customer):
    api._companies[customer.company_id]["is_active"] = False
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.create_customer(spec())
    client.accounts.create_customer(spec(reactivate=True))
    assert api._companies[customer.company_id]["is_active"]


def test_management_name_is_reserved(api, client):
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.create_customer(spec(team=ic.TeamSpec(**{**vars(TEAM), "name": MGMT})))
    assert api.writes_since() == []


def test_user_login_is_refused(api):
    api._role = "frontline_user"
    with pytest.raises(ic.WrongLoginError) as e:
        api.client().accounts.create_customer(spec())
    assert "administrator" in str(e.value) and api.writes_since() == []


# ---------------------------------------------------------------------- company matching


def add_company(api, name, email):
    cid = new_id()
    api._companies[cid] = {"id": cid, "company_name": name, "primary_admin_contact_email": email,
                          "reseller_id": RESELLER, "is_active": True, "mfa_enforced": True,
                          "enabled_products": ["after-call-copilot"]}
    return cid


def test_same_name_other_contact_is_refused_before_any_write(api, client):
    add_company(api, COMPANY, "someone.else@example.com")
    with pytest.raises(ic.ConflictError) as e:
        client.accounts.create_customer(spec())
    assert e.value.code == "company_name_conflict" and "company_id" in str(e.value)
    assert api.writes_since() == []


def test_same_name_and_contact_is_reused(api, client):
    cid = add_company(api, COMPANY, "PAT@example.com ")
    cust = client.accounts.create_customer(spec())
    assert cust.company_id == cid and "company" in cust.existing
    assert api.count("POST", r"/resellers/[^/]+/companies") == 0
    assert api._companies[cid]["enabled_products"] == ["after-call-copilot", "first-alert-copilot", "insights-hub"]


def test_explicit_company_id_wins(api, client):
    add_company(api, COMPANY, "other@example.com")
    mine = add_company(api, COMPANY + " (East)", "pat@example.com")
    assert client.accounts.create_customer(spec(company_id=mine)).company_id == mine


# ---------------------------------------------------------------------- connectors


def test_connector_spec_hides_secrets():
    cs = ic.ConnectorSpec(type="examplepbx", config={"host": "pbx.example.com", "client_secret": "S3CRET",
                                                     "API_TOKEN": "T0KEN", "password": "PW"})
    text = repr(cs) + str(cs.config) + repr(CONN)
    for secret in ("S3CRET", "T0KEN", "PW", "test-key-123"):
        assert secret not in text
    assert "pbx.example.com" in text and cs.config["client_secret"] == "S3CRET"


def test_connector_config_is_sent_as_given_and_its_secrets_stay_hidden(caplog):
    api = FakeAPI()
    caplog.set_level(logging.DEBUG)
    spec_with_extra = ic.ConnectorSpec(type="netsapiens", config={
        "api_url": "https://pbx.example.com/ns-api/v2", "domain": "rb.example", "api_key": "T0KEN-SECRET",
        "region": "us-central"})
    c = api.client()
    cust = c.accounts.create_customer(spec(connector=spec_with_extra))
    assert all(x["config"]["region"] == "us-central" for x in api._connectors.values())
    assert api._secrets_sent[0]["api_key"] == "T0KEN-SECRET" and api._secrets_sent[0]["region"] == "us-central"
    assert "T0KEN-SECRET" not in repr(cust) + caplog.text + repr(api.requests)
    start = len(api._calls)
    c.accounts.create_customer(spec(connector=spec_with_extra, company_id=cust.company_id))
    assert api.writes_since(start) == []


def test_a_connector_type_the_spec_does_not_list_still_reaches_the_request():
    # The platform decides which types exist (the API's /connector-types list); the SDK passes any other
    # type through as type plus settings. Only the testing module's strict mode checks the spec's enum.
    api = FakeAPI(strict=False)
    other = ic.ConnectorSpec(type="examplepbx", config={"host": "pbx.example.com", "api_token": "T0KEN-SECRET"})
    cust = api.client().accounts.create_customer(spec(connector=other))
    assert {x["type"] for x in api._connectors.values()} == {"examplepbx"}
    assert api._secrets_sent[0] == {"host": "pbx.example.com", "api_token": "T0KEN-SECRET"}
    assert "T0KEN-SECRET" not in repr(cust) + repr(api.requests)


def test_an_unknown_connector_type_is_refused_by_the_platform_not_the_sdk():
    api = FakeAPI()  # strict mode answers 422 for a type the published spec does not list, as the platform does
    bad = ic.ConnectorSpec(type="nosuchpbx", config={"api_key": "K-SECRET"})
    with pytest.raises(ic.AccountError) as e:
        api.client().accounts.create_customer(spec(connector=bad))
    assert isinstance(e.value.find(ic.ValidationError), ic.ValidationError) and "K-SECRET" not in str(e.value)
    assert api.count("GET", "/connector-types") == 0


def create_with_connector_stop(c, s):
    """create_customer builds everything, then stops at "connectors" when a connector is not active."""
    with pytest.raises(ic.AccountError) as e:
        c.accounts.create_customer(s)
    assert e.value.step == "connectors" and isinstance(e.value.result, ic.Customer)
    return e.value


def test_connector_error_is_recorded_and_a_fixed_key_repairs_it(api):
    api.connector_outcome = "error"
    c = api.client()
    err = create_with_connector_stop(c, spec(sso_domain=None))
    assert isinstance(err.cause, ic.ConnectorError) and err.cause.state_reason == "invalid_permissions"
    assert "test-key-123" not in str(err)
    first = err.result
    assert first.teams[0].connector_status == "error"
    assert first.teams[0].connector_state_reason == "invalid_permissions"
    assert first.teams[0].rules.low_sentiment  # the rest is still built
    api.connector_outcome = "active"
    fixed = ic.ConnectorSpec.netsapiens(CONN.config["api_url"], CONN.config["domain"], "NEW-KEY")
    again = c.accounts.create_customer(spec(connector=fixed, company_id=first.company_id, sso_domain=None))
    assert again.teams[0].connector_id == first.teams[0].connector_id
    assert again.teams[0].connector_status == "active"
    assert api._connectors[first.teams[0].connector_id]["_key"] == "NEW-KEY"
    assert api.count("POST", r"/locations/[^/]+/connectors") == 2  # never a second one per location


def test_same_domain_under_another_name_is_reused(api, client, customer):
    renamed = ic.ConnectorSpec.netsapiens(CONN.config["api_url"], CONN.config["domain"].upper(), "KEY", name="Phones")
    again = client.accounts.create_customer(spec(connector=renamed, company_id=customer.company_id))
    assert again.teams[0].connector_id == customer.teams[0].connector_id
    assert api.count("POST", r"/locations/[^/]+/connectors") == 2
    assert api._connectors[customer.teams[0].connector_id]["name"] == "Phones"


def test_set_connector_attaches_one_later_and_refuses_an_active_one(api, client):
    cust = client.accounts.create_customer(spec(connector=None, sso_domain=None))
    assert cust.teams[0].connector_id is None and api._connectors == {}
    teams = client.accounts.set_connector(cust, CONN)
    assert [t.kind for t in teams] == ["team", "management"] and all(t.connector_status == "active" for t in teams)
    start = len(api._calls)
    client.accounts.set_connector(cust, CONN)
    assert api.writes_since(start) == []
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.set_connector(cust, EAST_CONN)
    assert api.writes_since(start) == []


# ---------------------------------------------------------------------- teams


def test_add_team_copies_the_first_teams_alerts(api, client, customer):
    client.accounts.set_alerts(customer, ic.AlertSettings(upset_customer=ic.AlertSetting(sentiment_below=-35)))
    east = client.accounts.add_team(customer, EAST, EAST_CONN)
    assert east.kind == "team" and east.connector_status == "active" and len(customer.teams) == 2
    assert rule(api, east.location_id, "Customer Threat")["triggers"][1]["config"]["keywords"] == THREAT
    assert rule(api, east.location_id, "Upset Customer")["triggers"][0]["config"]["threshold"] == -35
    assert not any(r["enabled"] for r in api._rules.values() if r["location_id"] == east.location_id)
    assert len([g for g in api._groups.values() if g["location_id"] == east.location_id]) == 5
    start = len(api._calls)
    again = client.accounts.add_team(customer.company_id, EAST, EAST_CONN)
    assert again.location_id == east.location_id and api.writes_since(start) == []
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.add_team(customer, EAST, None)  # type: ignore[arg-type]
    other = client.accounts.add_team(customer, ic.TeamSpec(**{**vars(EAST), "name": "Riverbend - West"}),
                                     EAST_CONN, alerts=ic.AlertSettings(low_sentiment=ic.AlertSetting(sentiment_below=-60)))
    assert rule(api, other.location_id, "Low Sentiment")["triggers"][0]["config"]["threshold"] == -60
    invariants(api)


def test_get_customer_reads_the_layout(api, client, customer):
    client.accounts.add_team(customer, EAST, EAST_CONN)
    got = client.accounts.get_customer(customer.company_id)
    assert got.management == customer.management
    assert [t.location_id for t in got.teams] == [t.location_id for t in customer.teams]
    assert got.teams[0].groups == customer.teams[0].groups and got.teams[0].rules == customer.teams[0].rules
    assert got.pending == [] and got.sso_domain_id == "dom-1"


def test_an_old_layout_is_reported_with_what_is_missing(api, client):
    cid = add_company(api, COMPANY, "pat@example.com")
    lid = new_id()
    api._locations[lid] = {"id": lid, "company_id": cid, "location_name": "Riverbend - Main", "is_active": True,
                          "created_at": api._tick()}
    gid = new_id()
    api._groups[gid] = {"id": gid, "location_id": lid, "group_name": "Manager Alerts", "members": []}
    got = client.accounts.get_customer(cid)
    assert "management location" in got.pending and "customer_threat" in got.pending
    assert "Riverbend - Main: group Customer Threats" in got.pending
    assert "Riverbend - Main: rule Low Sentiment" in got.pending


# ---------------------------------------------------------------------- people


def test_add_base_user(api, client, customer):
    team = customer.teams[0]
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], line="2001", invite=False)
    start = len(api._calls)
    bu = client.accounts.add_base_user(customer, person(1), team=team, line="2101")
    writes = api.writes_since(start)
    assert writes[0][1].endswith("/users") and writes[-1][1].endswith(f"/{bu.user_id}/resend-invitation")
    create = next(b for m, p, b in api._bodies if m == "POST" and p.endswith("/users") and b["email"] == "user1@example.com")
    assert create["send_invitation"] is False and create["location_ids"] == [team.location_id]
    assert api.products(bu.user_id, team.location_id) == {"after-call-copilot", "first-alert-copilot"}
    assert api._mappings[bu.user_id] == [{"connector_id": team.connector_id, "monitored_numbers": ["2101"]}]
    assert api.fa_numbers(team.location_id) == ["2101"] and api.ih_numbers(team.location_id) == ["2101"]
    assert api.numbers(mgr.user_id, team.connector_id) == ["2101"]
    assert api._email_prefs[(team.location_id, bu.user_id)]["masterEnabled"] is False
    assert bu.created and bu.invited and bu.license == "base_user" and api._invitations == [bu.user_id]
    start = len(api._calls)
    again = client.accounts.add_base_user(customer, person(1), team=team, line="2101")
    assert again.user_id == bu.user_id and not again.created and not again.invited
    assert api.writes_since(start) == []
    invariants(api)


def test_add_base_manager(api, client, customer):
    team, mgmt = customer.teams[0], customer.management
    client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    client.accounts.add_base_user(customer, person(3), team=team, line="2103", invite=False)
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], line="2001", company_reports=True)
    assert sorted(mgr.lines) == ["2001", "2101", "2103"] and mgr.license == "base_manager" and mgr.invited
    assert api.numbers(mgr.user_id, mgmt.connector_id) == ["2001"]
    assert sorted(api.numbers(mgr.user_id, team.connector_id)) == ["2101", "2103"]
    for lid in (team.location_id, mgmt.location_id):
        assert api.products(mgr.user_id, lid) == {"after-call-copilot", "first-alert-copilot", "insights-hub"}
    for name in TEAM_GROUPS.values():
        assert mgr.user_id in api.group_members(team.location_id, name)
    assert mgr.user_id in api.group_members(mgmt.location_id, "Insights Hub Weekly Reports")
    assert "2001" not in api.fa_numbers(team.location_id) + api.ih_numbers(team.location_id)
    assert api._email_prefs[(team.location_id, mgr.user_id)]["masterEnabled"] is False
    other = client.accounts.add_base_manager(customer, person(4), teams=[team])
    assert other.user_id not in api.group_members(mgmt.location_id, "Insights Hub Weekly Reports")
    with pytest.raises(TypeError):
        client.accounts.add_base_manager(customer, person(5), [team])  # type: ignore[misc]
    invariants(api)


def test_activate_alerts_does_not_need_a_manager(api, client, customer):
    team = customer.teams[0]
    out = client.accounts.activate_alerts(customer)  # a team with no manager: alerts go on, and it is reported
    assert len(out["switched_on"]) == 3 and out["no_manager"][0]["missing"] == list(ALERT_GROUPS)
    assert all(r["enabled"] for r in api._rules.values())
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], invite=False)
    api._groups[team.groups.upset_customers]["members"].remove(mgr.user_id)
    out = client.accounts.activate_alerts(customer)
    assert out["switched_on"] == [] and out["no_manager"][0]["missing"] == ["Upset Customers"]
    api._groups[team.groups.upset_customers]["members"].append(mgr.user_id)
    out = client.accounts.activate_alerts(customer)
    assert out == {"switched_on": [], "no_manager": []}
    start = len(api._calls)
    assert client.accounts.activate_alerts(customer)["switched_on"] == [] and api.writes_since(start) == []


def test_mapping_failure_raises_account_error_and_rerun_continues(api):
    api.connector_outcome = "error"
    c = api.client()
    cust = create_with_connector_stop(c, spec(sso_domain=None)).result
    with pytest.raises(ic.AccountError) as e:
        c.accounts.add_base_user(cust, person(1), team=cust.teams[0], line="2101")
    err = e.value
    assert err.step == "line" and isinstance(err.cause, ic.ExtensionMappingError)
    assert err.result.user_id in api._users and api._invitations == []
    assert not api._fa_config.get(cust.teams[0].location_id)
    api._connectors[cust.teams[0].connector_id]["status"] = "active"  # the connector is fixed
    again = c.accounts.add_base_user(cust, person(1), team=cust.teams[0], line="2101")
    assert again.user_id == err.result.user_id and not again.created and again.invited


def test_integration_user(api, client, customer):
    team = customer.teams[0]
    a = client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], invite=False)
    integ = client.accounts.add_integration_user(customer, person(9), invite=False)
    assert api._users[integ.user_id]["department"] == "integration" and integ.lines == ["2101"]
    assert api._email_prefs[(team.location_id, integ.user_id)]["masterEnabled"] is False
    client.accounts.add_base_user(customer, person(3), team=team, line="2103", invite=False)
    assert sorted(api.numbers(integ.user_id)) == ["2101", "2103"]
    by = client.accounts.license_report(customer)
    assert (by["base_user"], by["base_manager"], by["integration"], by["other"], by["teams"]) == (2, 1, 1, 0, 1)
    out = client.accounts.remove_user(customer, integ.user_id)
    assert out["license"] == "integration" and out["released_lines"] == []
    assert sorted(api.numbers(mgr.user_id, team.connector_id)) == ["2101", "2103"]
    assert a.user_id
    u = person(8)
    u.auth_method = "sso"
    with pytest.raises(ic.InvalidRequestError):
        client.accounts.add_integration_user(customer, u)


def test_remove_user_releases_only_a_line_no_one_else_holds(api, client, customer):
    team = customer.teams[0]
    a = client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    client.accounts.add_base_user(customer, person(3), team=team, line="2103", invite=False)
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], line="2001", invite=False)
    out = client.accounts.remove_user(customer, a.user_id)
    assert out["released_lines"] == ["2101"] and out["deactivated"]
    assert api._users[a.user_id]["status"] == "deactivated" and api._mappings[a.user_id] == []
    assert api.numbers(mgr.user_id, team.connector_id) == ["2103"]
    assert api.fa_numbers(team.location_id) == ["2103"] and api.ih_numbers(team.location_id) == ["2103"]
    start = len(api._calls)
    client.accounts.remove_user(customer, a.user_id)
    assert api.writes_since(start) == []
    out = client.accounts.remove_user(customer, mgr.user_id)
    assert out["license"] == "base_manager" and out["released_lines"] == []
    assert api.fa_numbers(team.location_id) == ["2103"]
    assert all(mgr.user_id not in g["members"] for g in api._groups.values())


def test_remove_user_keep_lines(api, client, customer):
    team = customer.teams[0]
    a = client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    client.accounts.remove_user(customer, a.user_id, keep_lines=True)
    assert api.fa_numbers(team.location_id) == ["2101"]


def test_sync_lines(api, client, customer):
    team = customer.teams[0]
    client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], line="2001", invite=False)
    client.first_alert.set_monitored_numbers(team.location_id, team.connector_id, ["2199"])
    client.users.set_numbers(customer.company_id, mgr.user_id, team.connector_id, ["2199"])
    start = len(api._calls)
    diff = client.accounts.sync_lines(customer, dry_run=True)
    assert api.writes_since(start) == [] and not diff["applied"]
    d = diff["teams"][team.location_id]
    assert d["first_alert"] == {"add": ["2101"], "remove": ["2199"]} and d["insights_hub"] == {"add": [], "remove": []}
    assert d["holders"][mgr.user_id] == {"add": ["2101"], "remove": ["2199"]}
    assert client.accounts.sync_lines(customer)["applied"]
    assert api.fa_numbers(team.location_id) == ["2101"]
    assert api.numbers(mgr.user_id, team.connector_id) == ["2101"]
    assert api.numbers(mgr.user_id, customer.management.connector_id) == ["2001"]  # own line kept
    start = len(api._calls)
    client.accounts.sync_lines(customer)
    assert api.writes_since(start) == []


def test_send_invitations(api, client, customer):
    team = customer.teams[0]
    a = client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    b = client.accounts.add_base_user(customer, person(3), team=team, line="2103")
    assert api._invitations == [b.user_id]
    assert client.accounts.send_invitations(customer) == [a.user_id]
    assert client.accounts.send_invitations(customer) == []
    assert client.accounts.send_invitations(customer, user_ids=[b.user_id]) == [b.user_id]


def test_offboard_customer(api, client, customer):
    team = customer.teams[0]
    client.accounts.add_base_user(customer, person(1), team=team, line="2101", invite=False)
    mgr = client.accounts.add_base_manager(customer, person(2), teams=[team], invite=False)
    integ = client.accounts.add_integration_user(customer, person(9), invite=False)
    client.intelligence.set_after_call_webhook(team.location_id, "https://hooks.example.com/ic/" + "x" * 32)
    client.intelligence.set_first_alert_webhook(team.location_id, "https://hooks.example.com/fa/" + "y" * 32)
    start = len(api._calls)
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)   # the helper's own use of the After Call routes is quiet
        out = client.accounts.offboard_customer(customer)
    kinds = [("automation" in p and "hook") or ("first-alert/config" in p and "fa") or
             ("/connectors/" in p and "conn") or ("/users/" in p and "user") or ("/deactivate" in p and "company")
             for _, p in api.writes_since(start)]
    assert kinds == ["hook", "fa", "conn", "conn", "user", "company"]
    assert api._after_call_hooks[team.location_id]["enabled"] is False
    assert api._fa_config[team.location_id]["webhook_url"] is None and api.fa_numbers(team.location_id) == ["2101"]
    assert all(c["status"] == "inactive" for c in api._connectors.values())
    assert out["integration_users_deactivated"] == [integ.user_id]
    assert api._users[mgr.user_id]["status"] != "deactivated" and not api._companies[customer.company_id]["is_active"]
    start = len(api._calls)
    again = client.accounts.offboard_customer(customer)
    assert not again["company_deactivated"] and again["connectors_deactivated"] == [] and api.writes_since(start) == []


# ---------------------------------------------------------------------- the acceptance scenario


def test_acceptance_scenario(api, client):
    """create, re-run (no writes), add team, add people, change license both ways, move, change line,
    remove, activate, report, offboard."""
    acc = client.accounts
    # create
    cust = acc.create_customer(spec())
    main, mgmt = cust.teams[0], cust.management
    invariants(api)
    # re-run: no writes
    start = len(api._calls)
    acc.create_customer(spec(company_id=cust.company_id))
    assert api.writes_since(start) == []
    # add team
    east = acc.add_team(cust, EAST, EAST_CONN)
    assert [t.name for t in cust.teams] == ["Riverbend - Main", "Riverbend - East"]
    invariants(api)
    # add people
    ana = acc.add_base_user(cust, person(1), team=main, line="2101")
    ben = acc.add_base_user(cust, person(3), team=main, line="2103")
    cy = acc.add_base_user(cust, person(5), team=east, line="3101")
    dee = acc.add_base_manager(cust, person(2), teams=[main, east], line="2001", company_reports=True)
    assert sorted(api.numbers(dee.user_id)) == ["2001", "2101", "2103", "3101"]
    invariants(api)
    # change license: Base User -> Base Manager (own line moves to Management)
    up = acc.change_license(cust, ben.user_id, "base_manager", teams=[main])
    assert up.license == "base_manager"
    assert api.numbers(ben.user_id, mgmt.connector_id) == ["2103"]
    assert api.numbers(ben.user_id, main.connector_id) == ["2101"]
    assert "2103" not in api.fa_numbers(main.location_id) + api.ih_numbers(main.location_id)
    assert api.numbers(dee.user_id, main.connector_id) == ["2101"]
    assert ben.user_id in api.group_members(main.location_id, "Customer Threats")
    start = len(api._calls)
    acc.change_license(cust, ben.user_id, "base_manager", teams=[main])
    assert api.writes_since(start) == []
    # change license: Base Manager -> Base User (keeps one team and their own line)
    down = acc.change_license(cust, ben.user_id, "base_user", teams=[main])
    assert down.license == "base_user" and down.lines == ["2103"]
    assert api._mappings[ben.user_id] == [{"connector_id": main.connector_id, "monitored_numbers": ["2103"]}]
    assert api.products(ben.user_id, main.location_id) == {"after-call-copilot", "first-alert-copilot"}
    assert mgmt.location_id not in api._users[ben.user_id]["_locations"]
    assert all(ben.user_id not in g["members"] for g in api._groups.values())
    assert sorted(api.fa_numbers(main.location_id)) == ["2101", "2103"]
    assert sorted(api.numbers(dee.user_id, main.connector_id)) == ["2101", "2103"]
    invariants(api)
    # move a Base User to another team
    moved = acc.move_user(cust, ana.user_id, from_team=main, to_team=east)
    assert moved.teams == [east.location_id] and "Call history stays with Riverbend - Main" in moved.notes[0]
    assert api._mappings[ana.user_id] == [{"connector_id": east.connector_id, "monitored_numbers": ["2101"]}]
    assert api.fa_numbers(main.location_id) == ["2103"] and sorted(api.fa_numbers(east.location_id)) == ["2101", "3101"]
    assert sorted(api.numbers(dee.user_id, east.connector_id)) == ["2101", "3101"]
    start = len(api._calls)
    acc.move_user(cust, ana.user_id, from_team=main, to_team=east)
    assert api.writes_since(start) == []
    # move: swap one of a Base Manager's teams
    eve = acc.add_base_manager(cust, person(6), teams=[main], invite=False)
    acc.move_user(cust, eve.user_id, from_team=main, to_team=east)
    assert eve.user_id in api.group_members(east.location_id, "Upset Customers")
    assert eve.user_id not in api.group_members(main.location_id, "Upset Customers")
    assert api.numbers(eve.user_id, main.connector_id) == [] and sorted(api.numbers(eve.user_id, east.connector_id)) == ["2101", "3101"]
    # change line
    acc.change_line(cust, cy.user_id, "3101", "3109")
    assert api.numbers(cy.user_id) == ["3109"] and "3101" not in api.fa_numbers(east.location_id)
    assert "3109" in api.fa_numbers(east.location_id) and "3109" in api.ih_numbers(east.location_id)
    assert "3109" in api.numbers(dee.user_id, east.connector_id) and "3101" not in api.numbers(dee.user_id)
    start = len(api._calls)
    acc.change_line(cust, cy.user_id, "3101", "3109")
    assert api.writes_since(start) == []
    # remove
    out = acc.remove_user(cust, cy.user_id)
    assert out["released_lines"] == ["3109"] and "3109" not in api.numbers(dee.user_id)
    # activate
    act = acc.activate_alerts(cust)
    assert len(act["switched_on"]) == 6 and act["no_manager"] == []
    assert all(r["enabled"] for r in api._rules.values())
    # report
    rep = acc.license_report(cust)
    assert (rep["base_user"], rep["base_manager"], rep["integration"], rep["other"], rep["teams"]) == (2, 2, 0, 0, 2)
    assert {m.user_id for m in acc.list_members(cust, license="base_manager")} == {dee.user_id, eve.user_id}
    assert {m.user_id for m in acc.list_members(cust, team=east)} == {ana.user_id, dee.user_id, eve.user_id}
    # nothing drifted along the way
    assert all(not d["holders"] and not d["first_alert"]["add"] and not d["first_alert"]["remove"]
               for d in acc.sync_lines(cust, dry_run=True)["teams"].values())
    invariants(api)
    # offboard
    off = acc.offboard_customer(cust.company_id)
    assert off["company_deactivated"] and len(off["connectors_deactivated"]) == 3
    invariants(api)
