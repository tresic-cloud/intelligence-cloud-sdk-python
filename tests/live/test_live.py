"""Live suite against the real API. Opt-in: IC_LIVE=1. Point it at a test reseller, never at a customer.

Everything comes from the environment; nothing about the test tenant is written here.
  IC_API_KEY                                  full-access API key of a reseller admin (preferred: the admin
                                              tests run with it when it is set)
  IC_RESELLER_USER / IC_RESELLER_PASSWORD     reseller admin integration user (deprecated; used when
                                              IC_API_KEY is not set)
  IC_FRONTLINE_USER / IC_FRONTLINE_PASSWORD   frontline integration user, READ ONLY (shapes and counts only)
  SBX_NS_API_URL / SBX_NS_DOMAIN / SBX_NS_API_KEY   phone-system connector settings for the test company
  IC_LIVE_COMPANY_NAME        the test company this suite creates (or finds) and deactivates at the end
  IC_LIVE_COMPANY_CODE        its company code (optional)
  IC_LIVE_LOCATION_NAME       its first team (default "SDK Test - Main"); Management is "<company> - Management"
  IC_LIVE_COMPANY_SEARCH      a company-name prefix with at least one match, for the paging check
                              (default: IC_LIVE_COMPANY_NAME)
  IC_LIVE_EMAIL_PREFIX / IC_LIVE_EMAIL_DOMAIN   test users are <prefix>-<n>@<domain>
                              (n = 0 is the company's primary contact, who is always emailed an invitation)
  IC_LIVE_SSO_DOMAIN          a domain to claim and release (optional; the SSO step is skipped without it)
  IC_LIVE_THREAT_PHRASES_FILE Customer Threat phrases, one per line (optional: the alert is left pending)
  IC_LIVE_UPSET_PHRASES_FILE  Upset Customer phrases, one per line (optional: the alert is left pending)
  IC_LIVE_MANAGER_EXTENSION   the manager's own extension, captured at Management (optional)
  IC_LIVE_EXPECT_CONNECTOR    the connector status the test key reaches: "active" or "error" (default "error")
  IC_LIVE_FREE_EXTENSION      an extension no other location monitors
  IC_LIVE_CONFLICT_EXTENSION  an extension another location monitors (optional; the 409 check is skipped)
  IC_LIVE_VERTICAL            vertical key for the location (default "csps-msps")

Safety:
- Each credential signs in once per run. Logout is never called.
- Writes go only to IC_LIVE_COMPANY_NAME and are deactivated at the end.
- Users are created with send_invitation=False.
- Nothing from conversation data is printed or stored; assertions compare key names and counts only.
- Optional: IC_LIVE_REPORT=<path> writes the key names the server sent beyond the published schema.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import intelligence_cloud as ic
from intelligence_cloud import _spec
from intelligence_cloud._base import unwrap

pytestmark = pytest.mark.skipif(os.environ.get("IC_LIVE") != "1", reason="live suite: set IC_LIVE=1")

LIVE = os.environ.get("IC_LIVE") == "1"
COMPANY = os.environ.get("IC_LIVE_COMPANY_NAME", "")
LOCATION = os.environ.get("IC_LIVE_LOCATION_NAME", "SDK Test - Main")
SSO_DOMAIN = os.environ.get("IC_LIVE_SSO_DOMAIN", "")
EXPECT_CONNECTOR = os.environ.get("IC_LIVE_EXPECT_CONNECTOR", "error")
FREE_EXT = os.environ.get("IC_LIVE_FREE_EXTENSION", "")
CONFLICT_EXT = os.environ.get("IC_LIVE_CONFLICT_EXTENSION", "")
if LIVE and not (COMPANY and FREE_EXT and os.environ.get("IC_LIVE_EMAIL_PREFIX") and os.environ.get("IC_LIVE_EMAIL_DOMAIN")):
    pytest.exit("Set IC_LIVE_COMPANY_NAME, IC_LIVE_FREE_EXTENSION, IC_LIVE_EMAIL_PREFIX and IC_LIVE_EMAIL_DOMAIN", 2)


def email(n: int) -> str:
    return f"{os.environ['IC_LIVE_EMAIL_PREFIX']}-{n}@{os.environ['IC_LIVE_EMAIL_DOMAIN']}"

STATE: dict = {}
REPORT: dict = {}
NOW = datetime.now(timezone.utc)


def env(name):
    v = os.environ.get(name)
    if not v:
        pytest.skip(f"{name} not set")
    return v


KEY = os.environ.get("IC_API_KEY") or None


@pytest.fixture(scope="module")
def admin():
    if KEY:
        c = ic.Client(api_key=KEY, user_agent="sdk-live-tests")
    else:
        c = ic.Client(email=env("IC_RESELLER_USER"), password=env("IC_RESELLER_PASSWORD"), user_agent="sdk-live-tests")
        c.login()
    yield c
    c.close()  # never logout: it would end every session of this user


@pytest.fixture(scope="module")
def frontline():
    c = ic.Client(email=env("IC_FRONTLINE_USER"), password=env("IC_FRONTLINE_PASSWORD"), user_agent="sdk-live-tests")
    c.login()
    yield c
    c.close()
    if os.environ.get("IC_LIVE_REPORT"):
        REPORT["_outcomes"] = {k: STATE.get(k) for k in ("conflict_status", "recording", "ac_test", "fa_test")}
        with open(os.environ["IC_LIVE_REPORT"], "w") as fh:
            json.dump(REPORT, fh, indent=1, sort_keys=True)


def raw_keys(client, op_id, path, query=None):
    """Key names the server sent that the published schema does not list (names only, no values)."""
    op, url_path, params = client._build(op_id, path, query or {}, None)
    resp = client._send_with_retries(op["method"], url_path, op_id=op_id, params=params)
    body = client._json(resp)
    projected = _spec.project_response(op_id, resp.status_code, body)
    extra = sorted(_key_paths(body) - _key_paths(projected))
    REPORT[op_id] = {"status": resp.status_code, "dropped_keys": extra}
    return extra


def _key_paths(x, prefix=""):
    out = set()
    if isinstance(x, dict):
        for k, v in x.items():
            p = f"{prefix}.{k}" if prefix else k
            out.add(p)
            out |= _key_paths(v, p)
    elif isinstance(x, list):
        for v in x[:20]:
            out |= _key_paths(v, prefix + "[]")
    return out


# ====================================================================== admin: reads and checks

def test_admin_identity(admin):
    me = admin.intelligence.whoami()
    assert me["role"] == "reseller_admin" and me.get("reseller_id")
    STATE["reseller_id"] = me["reseller_id"]
    with pytest.raises(ic.FrontlineRequiredError):
        admin.intelligence.search_calls()


def test_admin_catalogue_reads(admin):
    verticals = unwrap(admin.locations.list_verticals())
    vid = next(v["id"] for v in verticals if v.get("key") == os.environ.get("IC_LIVE_VERTICAL", "csps-msps"))
    STATE["vertical"] = vid
    if KEY:
        # Sent to the platform, which decides: refused today (403 API_KEY_NOT_ALLOWED), read normally once
        # the platform opens these routes to keys. Either answer passes; the result is reported.
        for name, call in (("products", admin.products.list_products),
                           ("connector_types", admin.connectors.list_connector_types)):
            try:
                call()
                REPORT.setdefault("key_catalogue_reads", {})[name] = "allowed"
            except ic.ApiKeyNotAllowedError:
                REPORT.setdefault("key_catalogue_reads", {})[name] = "refused"
        return
    keys = {p["key"] for p in unwrap(admin.products.list_products())}
    assert {"after-call-copilot", "first-alert-copilot", "insights-hub"} <= keys
    types = {t["key"] for t in unwrap(admin.connectors.list_connector_types())}
    assert "netsapiens" in types


def test_admin_list_and_page(admin):
    rid = STATE["reseller_id"]
    search = os.environ.get("IC_LIVE_COMPANY_SEARCH") or COMPANY
    page = admin.companies.list_companies(rid, search=search, limit=1)
    if not page.total:
        pytest.skip("no company matches IC_LIVE_COMPANY_SEARCH yet")
    assert len(page.items) == 1
    names = [c["company_name"] for c in admin.companies.iter_companies(rid, search=search)]
    assert len(names) == page.total


def test_admin_errors(admin):
    with pytest.raises(ic.NotFoundError):
        admin.companies.get_company(str(uuid.uuid4()))
    with pytest.raises(ic.InvalidRequestError):
        admin.users.list_company_users(str(uuid.uuid4()), status="everyone")
    with pytest.raises(TypeError):
        admin.users.list_company_users(str(uuid.uuid4()), product="insights-hub")  # type: ignore[call-arg]


# ====================================================================== admin: account layer

def _phrases(name):
    path = os.environ.get(name)
    if not path:
        return None
    with open(path) as fh:
        return [line.strip() for line in fh if line.strip()] or None


def _alerts():
    threat, upset = _phrases("IC_LIVE_THREAT_PHRASES_FILE"), _phrases("IC_LIVE_UPSET_PHRASES_FILE")
    return ic.AlertSettings(customer_threat=ic.AlertSetting(phrases=threat) if threat else None,
                            upset_customer=ic.AlertSetting(phrases=upset) if upset else None)


def _connector():
    return ic.ConnectorSpec.netsapiens(env("SBX_NS_API_URL"), env("SBX_NS_DOMAIN"), env("SBX_NS_API_KEY"), timeout=90)


def _spec_for(admin, **kw):
    base = dict(
        company_name=COMPANY, company_code=os.environ.get("IC_LIVE_COMPANY_CODE") or None,
        admin=ic.PersonSpec(email(0), "SDK Test", "Admin", phone_number="+15555550100"),
        team=ic.TeamSpec(name=LOCATION, street="1 Example Way", city="Springfield", state="IL",
                         country="US", zipcode="62701", vertical=STATE["vertical"]),
        connector=_connector(), alerts=_alerts(), mfa_off=not KEY, reactivate=True,
        sso_domain=SSO_DOMAIN or None, company_id=STATE.get("company_id"),
    )
    base.update(kw)
    return ic.CustomerSpec(**base)


@pytest.fixture(scope="module")
def customer(admin):
    cust = admin.accounts.create_customer(_spec_for(admin))
    STATE["customer"] = cust
    STATE["company_id"] = cust.company_id
    yield cust
    _cleanup(admin, cust)


def _cleanup(admin, cust):
    """Deactivate everything this run created or reactivated."""
    errors = []

    def attempt(fn, *a, **kw):
        try:
            fn(*a, **kw)
        except ic.ConflictError:
            pass  # already inactive
        except Exception as exc:  # keep cleaning up
            errors.append(f"{fn.__name__}: {type(exc).__name__}")
    for uid in STATE.get("users", []):
        attempt(admin.users.deactivate_company_user, cust.company_id, uid)
    for t in [cust.management] + cust.teams:
        if t is None:
            continue
        if t.connector_id:
            attempt(admin.connectors.deactivate_connector, t.location_id, t.connector_id, timeout=60)
        attempt(admin.intelligence.set_first_alert_webhook, t.location_id, None)
        attempt(admin.locations.deactivate_location, cust.company_id, t.location_id)
    if cust.sso_domain_id:
        attempt(admin.sso.remove_company_domain, cust.company_id, cust.sso_domain_id)
    attempt(admin.companies.deactivate_company, cust.company_id)
    assert not errors, errors


def _no_monitor_all_no_rules_at_management(admin, cust):
    for t in [cust.management] + cust.teams:
        assert unwrap(admin.insights_hub.get_insights_hub_config(t.location_id))["monitor_all_numbers"] is False
    assert list(admin.first_alert.iter_alert_rules(cust.management.location_id)) == []


def test_create_customer(admin, customer):
    team, mgmt = customer.teams[0], customer.management
    assert customer.company_id and team.location_id and mgmt.location_id and mgmt.kind == "management"
    assert all(getattr(team.groups, f) for f in ("customer_threats", "upset_customers", "low_sentiment_calls",
                                                 "insights_hub_access", "weekly_reports"))
    assert mgmt.groups.weekly_reports and team.rules.low_sentiment
    company = unwrap(admin.companies.get_company(customer.company_id))
    assert company["is_active"] and (KEY or company["mfa_enforced"] is False)
    assert team.connector_status in (("active", "connected") if EXPECT_CONNECTOR == "active" else ("error",))
    if EXPECT_CONNECTOR == "error":
        assert team.connector_state_reason == "invalid_permissions"
    if SSO_DOMAIN:
        assert customer.sso_txt_record and customer.sso_txt_record["name"] == "_ic-verify." + SSO_DOMAIN
    low = unwrap(admin.first_alert.get_alert_rule(team.location_id, team.rules.low_sentiment))
    assert [g["id"] for g in low["groups"]] == [team.groups.low_sentiment_calls]
    if f"rule:{team.name}:Low Sentiment" in customer.created:  # a company kept from an earlier run has its rules on
        assert low["enabled"] is False
    setup = unwrap(admin.insights_hub.get_insights_hub_setup(team.location_id))
    assert team.groups.insights_hub_access in setup["group_access"]
    _no_monitor_all_no_rules_at_management(admin, customer)
    raw_keys(admin, "getConnector", {"locationId": team.location_id, "connectorId": team.connector_id})
    raw_keys(admin, "getCompany", {"companyId": customer.company_id})


def test_key_refusals_on_the_platform(admin, customer):
    """With a key: the platform itself refuses mfa_enforced (sent past the client's own check) and the
    client refuses mfa_off before any request."""
    if not KEY:
        pytest.skip("IC_API_KEY not set")
    current = unwrap(admin.companies.get_company(customer.company_id))["mfa_enforced"]
    resp = admin._send_with_retries("PATCH", f"/companies/{customer.company_id}", op_id="updateCompany",
                                    json_body={"mfa_enforced": current})  # unchanged value: harmless if accepted
    assert resp.status_code == 403 and (resp.json().get("error") or {}).get("code") == "API_KEY_NOT_ALLOWED"
    with pytest.raises(ic.ApiKeyNotAllowedError):
        admin.companies.update_company(customer.company_id, {"mfa_enforced": current})
    with pytest.raises(ic.ApiKeyNotAllowedError):
        admin.accounts.create_customer(_spec_for(admin, mfa_off=True))


def test_create_customer_is_idempotent(admin, customer):
    start = admin._writes
    again = admin.accounts.create_customer(_spec_for(admin))
    if EXPECT_CONNECTOR == "active":
        assert admin._writes == start  # a re-run writes nothing
    assert again.teams[0].location_id == customer.teams[0].location_id
    assert again.teams[0].rules == customer.teams[0].rules
    got = admin.accounts.get_customer(customer.company_id)
    assert got.management.location_id == customer.management.location_id
    assert got.teams[0].groups == customer.teams[0].groups


def test_alert_levels_change_without_touching_phrases(admin, customer):
    team = customer.teams[0]
    admin.accounts.set_alerts(customer, ic.AlertSettings(low_sentiment=ic.AlertSetting(sentiment_below=-45)))
    low = unwrap(admin.first_alert.get_alert_rule(team.location_id, team.rules.low_sentiment))
    assert low["triggers"][0]["config"]["threshold"] == -45
    admin.accounts.set_alerts(customer, ic.AlertSettings(low_sentiment=ic.AlertSetting(sentiment_below=-40)))


def test_connector_polling_to_error(admin, customer):
    if EXPECT_CONNECTOR != "error":
        pytest.skip("the test key connects")
    team = customer.teams[0]
    out = unwrap(admin.connectors.deactivate_connector(team.location_id, team.connector_id, timeout=60))
    assert out["status"] == "inactive"
    with pytest.raises(ic.ConnectorError) as e:
        admin.connectors.reactivate_connector(team.location_id, team.connector_id, timeout=90)
    assert e.value.state_reason == "invalid_permissions"
    ok = unwrap(admin.connectors.test_connector(team.location_id, {"type": "netsapiens", "config": {
        "api_url": env("SBX_NS_API_URL"), "domain": env("SBX_NS_DOMAIN"), "api_key": env("SBX_NS_API_KEY")}}))
    assert set(ok) == {"success"}


def test_add_base_manager(admin, customer):
    team, mgmt = customer.teams[0], customer.management
    own = os.environ.get("IC_LIVE_MANAGER_EXTENSION") if EXPECT_CONNECTOR == "active" else None
    mgr = admin.accounts.add_base_manager(customer, ic.PersonSpec(email(2), "SDK", "Manager"),
                                          teams=[team], line=own, invite=False)
    assert not mgr.invited and mgr.license == "base_manager"
    STATE.setdefault("users", []).append(mgr.user_id)
    STATE["manager"] = mgr.user_id
    for lid in (team.location_id, mgmt.location_id):
        row = unwrap(admin.users.get_location_user(lid, mgr.user_id))
        assert set(row["enabled_products"]) == {"after-call-copilot", "first-alert-copilot", "insights-hub"}
    prefs = admin.first_alert.get_alert_notification_preferences(team.location_id, mgr.user_id)
    assert prefs["emailNotifications"]["masterEnabled"] is False  # alert email off for managers too
    raw_keys(admin, "getAlertNotificationPreferences", {"locationId": team.location_id, "userId": mgr.user_id})


def test_add_base_user_mapping_422(admin, customer):
    # the connector is not active: the person is created (not invited), the mapping is refused
    if EXPECT_CONNECTOR != "error":
        pytest.skip("the test key connects")
    with pytest.raises(ic.AccountError) as e:
        admin.accounts.add_base_user(customer, ic.PersonSpec(email(1), "SDK", "Agent"),
                                     team=customer.teams[0], line=FREE_EXT, invite=False)
    assert isinstance(e.value.cause, ic.ExtensionMappingError) and e.value.cause.cause.status == 422
    uid = e.value.result.user_id
    STATE.setdefault("users", []).append(uid)
    STATE["base_user"] = uid
    row = unwrap(admin.users.get_location_user(customer.teams[0].location_id, uid))
    assert set(row["enabled_products"]) == {"after-call-copilot", "first-alert-copilot"}
    raw_keys(admin, "getCompanyUser", {"companyId": customer.company_id, "userId": uid})


def test_add_base_user_mapping_success(admin, customer):
    """With an active connector: the line maps, and reaches the manager, First Alert and Insights Hub."""
    if EXPECT_CONNECTOR != "active":
        pytest.skip("needs a read/write phone-system key (IC_LIVE_EXPECT_CONNECTOR=active)")
    team = customer.teams[0]
    user = admin.accounts.add_base_user(customer, ic.PersonSpec(email(1), "SDK", "Agent"),
                                        team=team, line=FREE_EXT, invite=False)
    STATE.setdefault("users", []).append(user.user_id)
    STATE["base_user"] = user.user_id
    assert admin.users.user_numbers(customer.company_id, user.user_id, team.connector_id) == [FREE_EXT]
    assert FREE_EXT in admin.users.user_numbers(customer.company_id, STATE["manager"], team.connector_id)
    assert FREE_EXT in admin.accounts._fa_numbers(team) and FREE_EXT in admin.accounts._ih_numbers(team)
    out = admin.accounts.activate_alerts(customer)
    assert out["no_manager"] == []


def test_license_report(admin, customer):
    rep = admin.accounts.license_report(customer)
    assert rep["base_manager"] == 1 and rep["teams"] == 1
    if EXPECT_CONNECTOR == "active":
        assert rep["base_user"] == 1


def test_extension_conflict_409_is_sanitised(admin, customer):
    if not CONFLICT_EXT:
        pytest.skip("IC_LIVE_CONFLICT_EXTENSION not set")
    team = customer.teams[0]
    with pytest.raises((ic.ConflictError, ic.ValidationError)) as e:
        admin.after_call_settings.update_user_after_call_settings(
            team.location_id, STATE["manager"],
            {"connector_mappings": [{"connector_id": team.connector_id, "monitored_numbers": [CONFLICT_EXT]}]})
    STATE["conflict_status"] = e.value.status
    if isinstance(e.value, ic.ConflictError):
        assert e.value.message == "Extension is already monitored at another location."
        assert e.value.extensions == [CONFLICT_EXT]


def test_sync_lines(admin, customer):
    diff = admin.accounts.sync_lines(customer, dry_run=True)
    assert not diff["applied"]
    assert admin.accounts.sync_lines(customer)["applied"]


def test_webhook_configuration(admin, customer):
    lid = customer.teams[0].location_id
    token = uuid.uuid4().hex
    out = admin.intelligence.set_after_call_webhook(lid, f"https://example.com/ic-sdk/{token}", enabled=False)
    assert out["enabled"] is False
    got = admin.intelligence.get_after_call_webhook(lid)
    assert got["webhook_url"].endswith(token)
    res = admin.intelligence.test_after_call_webhook(lid)
    assert isinstance(res.success, bool)
    STATE["ac_test"] = (res.success, res.http_status)
    fa_url = f"https://example.com/ic-sdk-fa/{token}"
    admin.intelligence.set_first_alert_webhook(lid, fa_url)
    assert admin.intelligence.get_first_alert_webhook(lid) == fa_url
    res = admin.intelligence.test_first_alert_webhook(lid)
    STATE["fa_test"] = (res.success, res.http_status)
    admin.intelligence.set_first_alert_webhook(lid, None)
    assert admin.intelligence.get_first_alert_webhook(lid) is None
    raw_keys(admin, "getAfterCallWebhook", {"locationId": lid})


def test_remove_users(admin, customer):
    out = admin.accounts.remove_user(customer, STATE["manager"])
    assert out["license"] == "base_manager"
    admin.accounts.remove_user(customer, STATE["base_user"])
    for uid in (STATE["base_user"], STATE["manager"]):
        assert unwrap(admin.users.get_company_user(customer.company_id, uid))["status"] == "deactivated"
        assert not admin.groups.user_group_ids(customer.teams[0].location_id, uid)
    assert admin.accounts.list_members(customer, license="base_manager") == []
    _no_monitor_all_no_rules_at_management(admin, customer)


# ====================================================================== frontline: read only

def test_frontline_identity(frontline):
    me = frontline.intelligence.require_frontline()
    assert me["role"] == "frontline_user"
    raw_keys(frontline, "getMe", {})
    assert frontline.conversations.me().user_id == me["id"]


def test_conversation_layer(frontline, admin):
    with pytest.raises(ic.WrongLoginError):
        admin.conversations.calls()
    briefs = frontline.conversations.calls(since=NOW - timedelta(days=2), limit=5)
    assert len(briefs) <= 5
    for b in briefs:
        assert b.caller_number is None or len(b.caller_number) <= 7  # masked to the last four digits
        assert repr(b).startswith("CallBrief(id=")


APP = "https://app.intelligence.cloud"
_LONG_DIGITS = re.compile(r"\d{5,}")


def _masked(*values):
    """No run of five or more digits is left in a name or number field."""
    return all(v is None or not _LONG_DIGITS.search(v) for v in values)


def _brief_ok(b):
    assert isinstance(b, ic.conversations.CallBrief) and b.id
    assert _masked(b.caller_number, b.callee_number, b.caller_name, b.callee_name)
    assert b.link == f"{APP}/after-call-copilot/calls/{b.id}"
    assert repr(b).startswith("CallBrief(id=") and (b.summary is None or b.summary not in repr(b))
    assert all(isinstance(x, str) for x in b.key_points + b.topics + b.alerts)
    assert all(isinstance(t, ic.conversations.TaskBrief) for t in b.tasks)


def _alert_ok(a):
    assert isinstance(a, ic.conversations.AlertBrief) and a.id
    assert _masked(a.caller_number, a.callee_number, a.caller_name, a.callee_name)
    assert a.link == f"{APP}/first-alert-copilot/alerts/{a.id}"
    assert all(isinstance(x, str) for x in a.alerts + a.topics) and a.holder is None


def test_conversation_layer_on_real_data(frontline):
    """Every conversation helper against the login's own data. Compares types, counts, masking and links only."""
    conv = frontline.conversations
    steps = {}  # step name -> a count or "ran": printed at the end, never any content
    me, teams = conv.me(), conv.teams()
    assert me.user_id and me.lines is None and all(t.location_id and t.name for t in teams)

    briefs = conv.calls(since=NOW - timedelta(days=7), limit=10)
    assert len(briefs) <= 10
    for b in briefs:
        _brief_ok(b)
        assert b.key_points == [] and b.tasks == []  # list results carry the summary fields only
    steps["teams"], steps["calls"] = len(teams), len(briefs)
    if not briefs:
        pytest.skip("no calls in the last 7 days for this login")
    whens = [b.when for b in briefs if b.when]
    assert whens == sorted(whens, reverse=True)  # newest first

    # Open the call most likely to exercise the detail fields: one the list says has tasks, else one with a summary.
    with_tasks = next((b for b in briefs if (b.task_count or 0) > 0), None)
    with_summary = next((b for b in briefs if b.summary), None)
    chosen = with_tasks or with_summary or briefs[0]
    steps["brief chosen"] = "with tasks" if with_tasks else "with summary" if with_summary else "first"
    first = conv.brief(chosen.id)
    _brief_ok(first)
    assert first.id == chosen.id
    if with_tasks:
        assert len(first.tasks) >= 1  # the list said this call has tasks: the detail must carry them
    ref = conv.reference(first)
    assert (ref.kind, ref.id, ref.link) == ("call", first.id, first.link)
    transcript = conv.transcript(first.id)
    assert isinstance(transcript, list) and all(set(seg) <= {"time", "speaker", "name", "text"} for seg in transcript)
    link = conv.recording_link(first.id)
    assert link is None or (link.url.startswith("https://") and link.url not in repr(link))
    steps["brief"] = "ran"
    steps["brief key points"], steps["brief tasks"] = len(first.key_points), len(first.tasks)
    steps["brief topics"], steps["brief alerts"] = len(first.topics), len(first.alerts)
    steps["transcript segments"] = len(transcript)
    steps["recording link"] = "none" if link is None else "ran"

    # caller history needs a full number: read one with the lower-level helper and keep it in memory only
    raw = frontline.intelligence.search_calls(date_from=NOW - timedelta(days=7), limit=10).items
    number = next((c.get("caller_number") for c in raw if _LONG_DIGITS.search(c.get("caller_number") or "")), None)
    if number:
        history = conv.caller_history(number, limit=3)
        assert len(history) <= 3
        for b in history:
            _brief_ok(b)
    steps["caller history"] = len(history) if number else "no full number found"

    alerts = conv.alerts(since=NOW - timedelta(days=14), limit=10)
    assert len(alerts) <= 10
    for a in alerts:
        _alert_ok(a)
    if alerts:
        one = conv.alert(alerts[0].id)
        assert one is not None and one.id == alerts[0].id
        _alert_ok(one)
        if one.call is not None:
            _brief_ok(one.call)
        ref = conv.reference(one)
        assert (ref.kind, ref.id, ref.link) == ("alert", one.id, one.link)
    steps["alerts"] = len(alerts)
    steps["alert by id"] = ("ran, with call" if one.call is not None else "ran, no call") if alerts else "no alerts"
    with pytest.raises(ic.InvalidRequestError):
        conv.alerts(status="open")  # the API has no status filter

    tasks = conv.open_tasks()
    assert len(tasks) <= 200 and all(isinstance(t, ic.conversations.TaskBrief) and t.id for t in tasks)
    steps["open tasks"] = len(tasks)

    real_teams = [t for t in teams if t.kind == "team"][:5]
    if real_teams:
        tried = 0
        for t in real_teams:  # up to five teams, stopping at the first with calls in the window
            tried += 1
            view = conv.team_view(t, since=NOW - timedelta(days=2))
            assert view.team == t.location_id and all(isinstance(v, int) for v in view.counts.values())
            for b in view.briefs:
                _brief_ok(b)
            for a in view.alerts:
                _alert_ok(a)
            if view.briefs:
                break
        steps["team view"] = f"ran, {len(view.briefs)} briefs, {len(view.alerts)} alerts, {tried} tried"
    else:
        steps["team view"] = "no teams"

    try:
        topics = conv.topics(since=NOW - timedelta(days=7))
    except ic.ApiError as exc:  # the login has no Insights Hub access
        assert exc.status in (403, 404)
        steps["topics"] = f"refused ({exc.status})"
    else:
        assert all(isinstance(v, int) for v in topics.calls.values())
        assert all({"name", "call_count"} <= set(t) for t in topics.topics)
        steps["topics"] = f"ran, {len(topics.topics)} topics, {len(topics.rising)} rising"

    for bad in ({"since": NOW - timedelta(days=40)}, {"limit": 201}, {"day": NOW.date(), "since": NOW}):
        with pytest.raises(ic.InvalidRequestError):
            conv.calls(**bad)
    steps["refused inputs"] = 4
    # Counts and step names only. Run pytest with -s to see the line.
    print("\nsteps: " + ", ".join(f"{k}: {v}" for k, v in steps.items()))


def test_frontline_calls(frontline):
    since = NOW - timedelta(days=2)
    page = frontline.intelligence.search_calls(date_from=since, limit=5)
    assert len(page.items) <= 5 and isinstance(page.total, int)
    allowed = set(_spec.schema_by_name("CallListItem")["properties"])
    assert all(set(c) <= allowed for c in page.items)
    ids = []
    for i, call in enumerate(frontline.intelligence.iter_calls(date_from=since)):
        ids.append(call["id"])
        if i >= 149:
            break
    assert len(ids) == len(set(ids))
    if ids:
        STATE["call_id"] = ids[0]
        detail = frontline.intelligence.get_call(ids[0])
        assert detail["id"] == ids[0]
        link = frontline.intelligence.get_recording_url(ids[0])
        if link is not None:
            assert link.url.startswith("https://") and set(vars(link)) == {"url", "expires_at"}
            left = (link.expires_at - datetime.now(timezone.utc)).total_seconds()
            assert 0 < left <= 121 * 60
            STATE["recording"] = True
        assert "vcon" not in detail or set(detail["vcon"]) <= {"recording_url", "recording_url_expires_at"}
        transcript = frontline.intelligence.get_transcript(ids[0])
        assert isinstance(transcript, list)
        assert all(set(seg) <= {"time", "speaker", "name", "text"} for seg in transcript)
        raw_keys(frontline, "getCall", {"callId": ids[0]})
        raw_keys(frontline, "getCallTranscript", {"callId": ids[0]})
    raw_keys(frontline, "listCalls", {}, {"date_from": since, "limit": 5})


def test_frontline_alerts(frontline):
    since = NOW - timedelta(days=30)
    page = frontline.intelligence.search_alerts(date_from=since, limit=3)
    assert len(page.items) <= 3
    if page.items:
        first = page.items[0]
        again = frontline.intelligence.get_alert(first["id"])
        assert again is not None and again["id"] == first["id"]
        if first.get("keywords"):
            named = frontline.intelligence.search_alerts(alert_name=first["keywords"][0], date_from=since, limit=1)
            assert named.total and named.total >= 1
    dash = frontline.intelligence.get_alerts_dashboard(date_from=since)
    assert set(dash) <= {"kpis", "top_triggered", "recent_alerts"}
    raw_keys(frontline, "listAlerts", {}, {"date_from": since, "limit": 3})


def test_frontline_tasks_and_insights(frontline):
    tasks = frontline.intelligence.list_tasks(status="open", limit=3)
    assert len(tasks.items) <= 3
    dash = frontline.intelligence.get_insights_dashboard(start=NOW - timedelta(days=7), end=NOW, trending_limit=3)
    assert set(dash) <= {"stats", "trending_topics", "topic_call_volumes"}
    vols = dash.get("topic_call_volumes") or []
    if vols:
        topic = frontline.intelligence.list_topic_calls(vols[0]["slug"], limit=2)
        assert len(topic.items) <= 2
    raw_keys(frontline, "listTasks", {}, {"limit": 3})


def test_frontline_filter_guards(frontline):
    with pytest.raises(ic.InvalidRequestError):
        frontline.intelligence.search_calls(date_from="2026-11-01")
    with pytest.raises(ic.InvalidRequestError):
        frontline.intelligence.search_calls(text="a")
    with pytest.raises(ic.InvalidRequestError):
        frontline.intelligence.search_alerts(numbers=[str(5550100 + i) for i in range(26)])


def test_frontline_token_refresh(frontline):
    store = frontline._store
    tokens = store.get()
    store.set(ic.Tokens("not-a-valid-token", tokens.refresh_token, tokens.expires_at))
    frontline.intelligence.whoami()  # 401 -> refresh (rotates) -> retry
    after = store.get()
    assert after.refresh_token != tokens.refresh_token
    assert after.access_token != "not-a-valid-token"
