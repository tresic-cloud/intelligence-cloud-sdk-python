"""The developer-review round: the testing module models what a developer needs, results are typed,
lines are checked, messages name the caller's parameters, Member.teams is complete, teams() puts
Management last, and older deliveries never overwrite newer ones."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FakeAPI

from .behaviour_runner import check

FIX = Path(__file__).resolve().parent / "fixtures"
SAMPLE = json.loads((Path(__file__).resolve().parents[2] / "examples" / "after-call-sample.json").read_text())
EAST = ic.TeamSpec("Riverbend - East", "9 Lake St", "Springfield", "IL", "US", "62702", "service-providers")


# ---------------------------------------------------------------------- shared behaviour scenarios


@pytest.mark.parametrize("scenario", json.loads((FIX / "fake_behaviour_vectors.json").read_text()),
                         ids=lambda s: s["name"])
def test_fake_behaviour_vectors(scenario):
    check(scenario)


@pytest.mark.parametrize("v", json.loads((FIX / "line_vectors.json").read_text()), ids=lambda v: repr(v["value"]))
def test_line_vectors(v):
    from intelligence_cloud.accounts import _line
    if v["accepted"]:
        assert _line(v["value"]) == v["value"]
    else:
        with pytest.raises(ic.InvalidRequestError):
            _line(v["value"])


# ---------------------------------------------------------------------- A: the testing module


def test_non_strict_lets_an_unlisted_connector_type_through():
    api = FakeAPI(strict=False)
    s = api.seed_customer(people=False)
    team = api.client(role="admin").accounts.add_team(
        s.customer, EAST, ic.ConnectorSpec(type="nosuchpbx", config={"host": "pbx.example.com"}, timeout=60))
    assert team.connector_status == "active"


def test_every_request_is_logged_with_what_answered_it():
    api = FakeAPI()
    me = api.client(role="user", max_retries=3)
    me.account.get_me()
    api.reset_log()
    for _ in range(4):
        api.fail_next(503, path="/me")
    with pytest.raises(ic.ApiError):
        me.account.get_me()
    assert api.count("GET", "/me") == 4 and [r.answer for r in api.requests] == [503] * 4
    api.reset_log()
    api.network_down()
    with pytest.raises(ic.NetworkError):
        me.account.get_me()
    assert {r.answer for r in api.requests} == {"network:connect"} and len(api.requests) == 4
    api.network_down(False)
    api.reset_log()
    api.rate_limit(1, retry_after=1)
    me.account.get_me()
    assert [r.answer for r in api.requests] == [429, 200]
    api.reset_log()
    api.fail_write(1)
    with pytest.raises(ic.ValidationError):
        api.client(role="admin").groups.create_user_group("0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02", {"group_name": "x"})
    assert api.requests[-1].answer == 400


# ---------------------------------------------------------------------- B: modelling people, recordings, topics


def test_signing_in_as_a_seeded_person_follows_their_license():
    api = FakeAPI()
    s = api.seed_customer()
    licenses = {p.email: p.license for p in s.people}
    assert licenses["dana.cho@example.com"] == "base_manager" and licenses["base.user11@example.com"] == "base_user"
    api.seed_calls(4, location_id=s.customer.teams[0].location_id, recording=True, topics=True)
    user = api.client(role="user", as_user="base.user11@example.com")
    manager = api.client(role="user", as_user=s.managers["dana.cho@example.com"])
    assert len(user.conversations.calls()) == 2 and len(manager.conversations.calls()) == 4
    assert user.conversations.alerts() == [] and len(manager.conversations.alerts()) == 2
    assert user.conversations.me().email == "base.user11@example.com"
    with pytest.raises(ic.ApiError) as e:
        user.conversations.topics()  # no Insights Hub for a Base User
    assert e.value.status == 403
    topics = manager.conversations.topics()
    assert topics.rising and topics.rising[0]["slug"] == "service"
    brief = manager.conversations.calls()[0]
    link = manager.conversations.recording_link(brief.id)
    assert link.url.startswith("https://media.example.com/") and link.expires_at is not None
    view = manager.conversations.team_view(next(t for t in manager.conversations.teams() if t.kind == "team"))
    assert len(view.briefs) == 4 and view.open_tasks
    with pytest.raises(ic.InvalidRequestError):
        api.client(role="user", as_user="nobody@example.com")
    with pytest.raises(ic.InvalidRequestError):
        api.client(role="admin", as_user="base.user11@example.com")


@pytest.mark.parametrize("outcome,error", [("mfa_required", ic.MfaRequiredError),
                                           ("password_expired", ic.PasswordExpiredError),
                                           ("invalid_credentials", ic.AuthError)])
def test_sign_in_outcomes(outcome, error):
    api = FakeAPI()
    api.fail_next(sign_in=outcome)
    with pytest.raises(error):
        api.client(role="user").login()


# ---------------------------------------------------------------------- C8: typed results


def test_results_are_typed_and_read_like_dicts():
    api = FakeAPI()
    s = api.seed_customer()
    acc = api.client(role="admin").accounts
    act = acc.activate_alerts(s.customer)
    rep = acc.license_report(s.customer)
    sync = acc.sync_lines(s.customer, dry_run=True)
    rem = acc.remove_user(s.customer, s.base_users["base.user12@example.com"])
    off = acc.offboard_customer(s.customer)
    for value, cls in ((act, ic.AlertActivation), (rep, ic.LicenseReport), (sync, ic.LineSyncReport),
                       (rem, ic.RemovalSummary), (off, ic.OffboardSummary)):
        assert isinstance(value, cls) and dataclasses.is_dataclass(value)
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, value.keys()[0], None)
    assert act["switched_on"] == act.switched_on and "no_manager" in act and "skipped" not in act
    assert rep.base_user == rep["base_user"] == 2 and rep.get("missing", 7) == 7
    team = sync.teams[s.customer.teams[0].location_id]
    assert isinstance(team, ic.TeamLines) and team["first_alert"] == {"add": [], "remove": []}
    assert rem["released_lines"] == rem.released_lines and off.company_deactivated is True
    assert rem.to_dict()["user_id"] == rem.user_id


# ---------------------------------------------------------------------- C9 / C10 / C11 / C12


class Count:
    def __init__(self):
        self.n = 0

    def __call__(self, r):
        self.n += 1
        raise httpx.ConnectError("down", request=r)


@pytest.mark.parametrize("bad", ["21 10", " 2101", "21-10", "x2101", "", "1" * 33, 2101])
def test_lines_must_be_digits_star_hash(bad):
    t = Count()
    c = ic.Client("a@example.com", "pw", transport=httpx.MockTransport(t), sleep=lambda s: None, max_retries=0)
    person = ic.PersonSpec("x@example.com", "A", "B")
    for call in (lambda: c.accounts.add_base_user("c1", person, team="t", line=bad),
                 lambda: c.accounts.add_base_manager("c1", person, teams=["t"], line=bad),
                 lambda: c.accounts.change_line("c1", "u1", bad, "2102"),
                 lambda: c.accounts.change_line("c1", "u1", "2101", bad),
                 lambda: c.accounts.change_license("c1", "u1", "base_user", line=bad)):
        with pytest.raises(ic.InvalidRequestError):
            call()
    assert t.n == 0


def test_messages_name_the_callers_parameters():
    c = ic.Client("a@example.com", "pw")
    with pytest.raises(ic.InvalidRequestError) as e:
        c.conversations.calls(number="5555550142", search="billing")
    assert "number" in str(e.value) and "search" in str(e.value) and "phone" not in str(e.value)
    with pytest.raises(ic.InvalidRequestError) as e:
        c.conversations.calls(search="x")
    assert str(e.value).startswith("search:")
    with pytest.raises(ic.InvalidRequestError) as e:
        c.intelligence.search_calls(phone="5555550142", text="billing")
    assert "phone" in str(e.value) and "text" in str(e.value)


def test_member_teams_lists_every_team_of_the_person():
    api = FakeAPI()
    s = api.seed_customer(people=False)
    acc = api.client(role="admin").accounts
    east = acc.add_team(s.customer, EAST, ic.ConnectorSpec.netsapiens(
        "https://pbx.example.com/ns-api/v2", "east.example.com", "example-key"))
    first = acc.add_base_manager(s.customer, ic.PersonSpec("lee.park@example.com", "Lee", "Park"),
                                 teams=[s.customer.teams[0]], invite=False)
    assert first.teams == [s.customer.teams[0].location_id]
    again = acc.add_base_manager(s.customer, ic.PersonSpec("lee.park@example.com", "Lee", "Park"),
                                 teams=[east], invite=False)
    listed = next(m for m in acc.list_members(s.customer) if m.user_id == again.user_id)
    assert sorted(again.teams) == sorted(listed.teams) == sorted([s.customer.teams[0].location_id, east.location_id])


def test_teams_lists_teams_first_and_management_last():
    api = FakeAPI()
    s = api.seed_customer(teams=2)
    teams = api.client(role="user", as_user="dana.cho@example.com").conversations.teams()
    assert [t.kind for t in teams] == ["team", "team", "management"]
    assert [t.name for t in teams[:2]] == sorted(t.name for t in teams[:2])


# ---------------------------------------------------------------------- C13: out-of-order deliveries


def test_an_older_retry_never_overwrites_newer_data():
    dedup, store = ic.Deduplicator(), {}
    fail = {"next": True}

    def receive(body: dict) -> int:
        ev = ic.parse_after_call_event(json.dumps(body))
        if dedup.seen(ev):
            return 204
        try:
            if fail["next"]:
                fail["next"] = False
                raise OSError("store down")
            key = ic.upsert_key(ev)
            if key in store and ic.is_older(ev, store[key]):
                dedup.remember(ev)
                return 204
            store[key] = ev
        except OSError:
            return 503
        dedup.remember(ev)
        return 204

    v1 = json.loads(json.dumps(SAMPLE))
    v1["summary"]["text"], v1["timestamp"] = "first summary", "2026-11-02T16:46:12Z"
    v2 = json.loads(json.dumps(SAMPLE))
    v2["summary"]["text"], v2["timestamp"] = "newer summary", "2026-11-02T16:50:00Z"
    assert receive(v1) == 503  # v1 fails to store
    assert receive(v2) == 204  # v2 is stored
    assert receive(v1) == 204  # the sender retries v1: older, so not stored
    assert next(iter(store.values())).summary.text == "newer summary"
    same_time = json.loads(json.dumps(v2))
    same_time["summary"]["text"] = "same timestamp, later arrival"
    assert receive(same_time) == 204 and next(iter(store.values())).summary.text == "same timestamp, later arrival"
    assert ic.is_older(v1, None) is False and ic.is_older({"alert_id": "fa-1"}, v2) is False
