"""The cross-language rules: shared vectors (tests/unit/fixtures/*.json, copied to every SDK), the path
rule, free-text arguments, masked request logs and stale Customer objects."""
from __future__ import annotations

import os
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.client import parse_retry_after
from intelligence_cloud.receiver import canonical_json, delivery_key, loads_ijson
from intelligence_cloud.testing import FakeAPI

FIX = Path(__file__).resolve().parent / "fixtures"
BASE = "https://app.intelligence.cloud/api/v1"


def load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------- shared vectors


@pytest.mark.parametrize("v", load("delivery_key_vectors.json"), ids=lambda v: v["name"])
def test_delivery_key_vectors(v):
    for raw in (v["raw"], v["raw"].encode("utf-8")):
        if v["error"]:
            with pytest.raises(ic.WebhookPayloadError):
                delivery_key(raw)
        else:
            assert delivery_key(raw) == v["key"]


def test_delivery_key_vectors_cover_the_rule():
    vs = load("delivery_key_vectors.json")
    assert len(vs) >= 20 and sum(v["error"] for v in vs) >= 4
    by = {v["name"]: v["key"] for v in vs}
    assert by["duration 9007199254740993 (beyond 2^53)"] == by[
        "duration 9007199254740992 (2^53): collides with the next one by rule, numbers are doubles"]
    assert by["summary.key_points empty array"] != by["summary.key_points empty object"]
    assert by["summary.sentiment null"] != by["summary.sentiment missing"]
    assert by["unknown fields are dropped before hashing"] == by["sample event"]


@pytest.mark.parametrize("v", load("canonical_vectors.json"), ids=lambda v: v["name"])
def test_canonical_vectors(v):
    if v["error"]:
        with pytest.raises((ic.WebhookPayloadError, ValueError)):
            canonical_json(loads_ijson(v["value_json"]))
    else:
        assert canonical_json(loads_ijson(v["value_json"])) == v["canonical"].encode("utf-8")


def test_canonical_refuses_values_that_are_not_i_json():
    for bad in (float("nan"), float("inf"), {"a": "\ud800"}, {1: "x"}, object()):
        with pytest.raises(ic.WebhookPayloadError):
            canonical_json(bad)


@pytest.mark.parametrize("v", load("retry_after_vectors.json"), ids=lambda v: repr(v["header"]))
def test_retry_after_vectors(v):
    got = parse_retry_after(v["header"])
    assert got == v["seconds"] and (got is None or isinstance(got, float))


def test_retry_after_outside_the_pattern_means_backoff():
    def h(r):
        if r.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={"access_token": "A", "refresh_token": "R", "expires_in": 900,
                                             "user": {"id": "u", "role": "frontline_user"}})
        return httpx.Response(429, headers={"Retry-After": "1e2"}, json={})
    sleeps = []
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(h), sleep=sleeps.append, max_retries=2)
    with pytest.raises(ic.RateLimitError) as e:
        c.account.get_me()
    assert e.value.retry_after is None and len(sleeps) == 2 and all(s < 10 for s in sleeps)


@pytest.mark.parametrize("v", load("after_call_parse_vectors.json"), ids=lambda v: v["name"])
def test_after_call_parse_vectors(v):
    if v["result"] == "refused":
        with pytest.raises(ic.WebhookPayloadError):
            ic.parse_after_call_event(v["raw"])
    else:
        ev = ic.parse_after_call_event(v["raw"])
        assert type(ev).__name__ == ("AfterCallEvent" if v["result"] == "ok" else "UnknownEvent")


def test_parse_vectors_are_enough():
    assert len(load("after_call_parse_vectors.json")) >= 15


@pytest.mark.parametrize("v", load("fake_strictness_vectors.json"), ids=lambda v: v["name"])
def test_fake_strictness_vectors(v):
    api = FakeAPI()
    seeded = api.seed_customer(people=False)
    token = api._issue("reseller_admin", "admin.vectors@example.com")["access_token"]
    path = v["path"].format(company_id=seeded.company_id, location_id=seeded.customer.teams[0].location_id)
    raw = httpx.Client(base_url=BASE, transport=httpx.MockTransport(api))
    r = raw.request(v["method"], path, params=v["query"], json=v["body"],
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == v["status"], r.text
    if r.status_code >= 400:
        assert set(r.json()["error"]) >= {"code", "message"}


def test_vector_copies_match_the_shared_folder_when_given():
    """The three SDKs carry identical copies. Set IC_SHARED_VECTORS_DIR to a folder holding the reference copies."""
    folder = os.environ.get("IC_SHARED_VECTORS_DIR")
    if not folder:
        pytest.skip("IC_SHARED_VECTORS_DIR is not set")
    shared = Path(folder)
    for f in FIX.glob("*.json"):
        assert (shared / f.name).read_bytes() == f.read_bytes(), f.name


# ---------------------------------------------------------------------- the path rule


class Count:
    def __init__(self):
        self.n = 0

    def __call__(self, r):
        self.n += 1
        raise httpx.ConnectError("down", request=r)


BAD_IDS = ["..", ".", "", "a/b", "a\\b", "a?b", "a#b", "a%2Fb", "a b", "a\tb", "a\x00b", "x" * 129, None, 5]


@pytest.mark.parametrize("bad", BAD_IDS)
def test_path_arguments_that_could_change_the_url_are_refused(bad):
    t = Count()
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None, max_retries=0)
    for call in (lambda: c.users.deactivate_company_user("cid", bad),      # generated method
                 lambda: c.intelligence.get_call(bad),                     # intelligence helper
                 lambda: c.accounts.remove_user("cid", bad),               # accounts helper
                 lambda: c.accounts.remove_user(bad, "uid"),
                 lambda: c.conversations.brief(bad)):                      # conversations helper
        with pytest.raises(ic.InvalidRequestError):
            call()
    assert t.n == 0


def test_a_plain_id_is_percent_encoded_and_sent():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    admin = api.client(role="admin")
    with pytest.raises(ic.NotFoundError):
        admin.users.get_company_user(s.company_id, "no-such_user.1")
    assert api.requests[-1].path == f"/companies/{s.company_id}/users/no-such_user.1"


# ---------------------------------------------------------------------- free text


@pytest.mark.parametrize("bad", [float("nan"), True, {}, object(), datetime.now(timezone.utc), 5555550142, " ", "y" * 201])
def test_free_text_must_be_a_real_string(bad):
    t = Count()
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None, max_retries=0)
    for call in (lambda: c.conversations.caller_history(bad), lambda: c.conversations.calls(search=bad),
                 lambda: c.conversations.calls(number=bad), lambda: c.intelligence.search_calls(phone=bad),
                 lambda: c.intelligence.search_calls(text=bad), lambda: c.intelligence.search_alerts(numbers=[bad]),
                 lambda: c.intelligence.get_alert(bad)):
        with pytest.raises(ic.InvalidRequestError):
            call()
    assert t.n == 0


# ---------------------------------------------------------------------- masked request log


def test_the_request_log_masks_secrets():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    admin = api.client(role="admin")
    admin.accounts.add_team(s.customer, ic.TeamSpec("Riverbend - East", "9 Lake St", "Springfield", "IL", "US",
                                                    "62702", "service-providers"),
                            ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "east.example.com",
                                                        "KEY-SECRET-123"))
    text = repr(api.requests) + json.dumps([r.body for r in api.requests])
    assert "KEY-SECRET-123" not in text and "fake-password" not in text
    created = next(r for r in api.requests if r.path.endswith("/connectors") and r.method == "POST")
    assert created.body["config"]["api_key"] == "***" and created.body["config"]["domain"] == "east.example.com"


# ---------------------------------------------------------------------- stale Customer objects


def _second_team_behind_the_back(api, s):
    other = api.client(role="admin")
    other.accounts.add_team(s.company_id, ic.TeamSpec("Riverbend - East", "9 Lake St", "Springfield", "IL", "US",
                                                      "62702", "service-providers"),
                            ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "east.example.com",
                                                        "example-key"))
    return other.accounts.get_customer(s.company_id).teams[1]


def test_a_stale_customer_is_refreshed_before_set_alerts():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    stale = s.customer
    east = _second_team_behind_the_back(api, s)
    admin = api.client(role="admin")
    admin.accounts.set_alerts(stale, ic.AlertSettings(customer_threat=ic.AlertSetting(phrases=["example phrase"])))
    assert [t.location_id for t in stale.teams][-1] == east.location_id and stale.refreshed_at
    fresh = admin.accounts.get_customer(s.company_id)
    assert all(t.rules.customer_threat for t in fresh.teams) and "customer_threat" not in fresh.pending


def test_a_stale_customer_is_refreshed_for_activate_sync_and_report():
    api = FakeAPI()
    s = api.seed_customer(people=True)
    stale = s.customer
    east = _second_team_behind_the_back(api, s)
    admin = api.client(role="admin")
    out = admin.accounts.activate_alerts(stale)
    assert any(r["location_id"] == east.location_id for r in api._rules.values() if r["enabled"])
    assert east.location_id in {t["location_id"] for t in out["no_manager"]}
    diff = admin.accounts.sync_lines(stale)
    assert east.location_id in diff["teams"]
    assert admin.accounts.license_report(stale)["teams"] == 2


def test_a_group_removed_behind_the_objects_back_is_noticed():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    team = s.customer.teams[0]
    gid = team.groups.upset_customers
    del api._groups[gid]  # removed elsewhere
    admin = api.client(role="admin")
    start = len(api.requests)
    with pytest.raises(ic.InvalidRequestError) as e:
        admin.accounts.add_base_manager(s.customer, ic.PersonSpec("lee.park@example.com", "Lee", "Park"),
                                        teams=[team], invite=False)
    assert "Upset Customers" in str(e.value) and api.writes_since(start) == []


def test_a_hand_built_customer_with_another_companys_ids_is_refused():
    api = FakeAPI()
    a = api.seed_customer(people=False)
    other = api.client(role="admin").accounts.create_customer(ic.CustomerSpec(
        "Lakeside Auto Group", ic.PersonSpec("sam.lee@example.com", "Sam", "Lee", phone_number="+15555550101"),
        ic.TeamSpec("Lakeside - Main", "1 Lake Rd", "Springfield", "IL", "US", "62703", "service-providers"),
        connector=ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "lakeside.example.com", "example-key")))
    forged = ic.Customer(company_id=a.company_id, management=other.management, teams=list(other.teams))
    start = len(api.requests)
    with pytest.raises(ic.InvalidRequestError):
        api.client(role="admin").accounts.activate_alerts(forged)
    assert api.writes_since(start) == []


@pytest.mark.parametrize("v", load("path_argument_vectors.json"), ids=lambda v: repr(v["value"]))
def test_path_argument_vectors(v):
    from intelligence_cloud._spec import check_path_value
    assert v["trimmed_first"] is False
    if v["accepted"]:
        assert check_path_value(v["value"], "id") == v["value"]
    else:
        with pytest.raises(ic.InvalidRequestError):
            check_path_value(v["value"], "id")
