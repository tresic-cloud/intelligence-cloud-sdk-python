"""A frontline user's own API key (IDB-3186): the key acts exactly as that person, conversation data
included, in the SDK's conversation and intelligence layers and in the testing fake. An admin key still
gets no conversation data, as before."""
from __future__ import annotations

import pytest

import intelligence_cloud as ic
from intelligence_cloud import _apikey
from intelligence_cloud.testing import FAKE_API_KEY, FAKE_REVOKED_API_KEY, FakeAPI


@pytest.fixture
def world():
    """A seeded customer with three calls at its first team, each reaching a Base User's line in turn."""
    api = FakeAPI()
    seeded = api.seed_customer()
    ids = api.seed_calls(3, location_id=seeded.customer.teams[0].location_id)
    return api, seeded, ids


REUSED = r"^This API key already belongs to another login in this fake; use api\.new_api_key\(\) for a second one\.$"


def _base_user(seeded):
    return next(p for p in seeded.people if p.license == "base_user")


# ---------------------------------------------------------------------- the fake's key per person

def test_new_api_key_is_a_valid_fictional_key_each_time():
    api = FakeAPI()
    keys = {api.new_api_key() for _ in range(20)}
    assert len(keys) == 20
    for key in keys:
        assert _apikey.is_api_key(key) and key.startswith("icl_live_")
        assert key not in (FAKE_API_KEY, FAKE_REVOKED_API_KEY)
        ic.Client(api_key=key)  # the client's own check accepts it


def test_frontline_key_reads_the_persons_own_calls_like_their_password_login(world):
    api, seeded, ids = world
    person = _base_user(seeded)
    by_key = api.client(role="user", as_user=person.email, api_key=api.new_api_key())
    by_password = api.client(role="user", as_user=person.email)
    assert by_key.auth_method == "api_key"
    mine = [b.id for b in by_key.conversations.calls()]
    assert mine and set(mine) < set(ids)  # their own lines only, not the whole team
    assert mine == [b.id for b in by_password.conversations.calls()]
    assert [r for r in api.auth_log if r[1] == person.email] == [("login", person.email)]  # the password client only


def test_frontline_key_runs_the_intelligence_layer(world):
    api, seeded, ids = world
    person = _base_user(seeded)
    c = api.client(role="user", as_user=person.user_id, api_key=api.new_api_key())
    me = c.intelligence.require_frontline()
    assert me["role"] == "frontline_user" and me["email"] == person.email and me["id"] == person.user_id
    mine = [call["id"] for call in c.intelligence.iter_calls()]
    assert mine and set(mine) < set(ids)
    assert c.intelligence.get_call(mine[0])["id"] == mine[0]
    other = next(i for i in ids if i not in mine)
    with pytest.raises(ic.NotFoundError):
        c.intelligence.get_call(other)  # another person's call is not theirs to read
    assert api.auth_log == []
    assert all(r.answer == 200 for r in api.requests if r.path != f"/calls/{other}")


def test_manager_key_sees_the_team(world):
    api, seeded, ids = world
    manager = next(p for p in seeded.people if p.license == "base_manager")
    c = api.client(role="user", as_user=manager.email, api_key=api.new_api_key())
    assert sorted(b.id for b in c.conversations.calls()) == sorted(ids)
    assert c.conversations.alerts()  # a manager is in the team's alert groups


def test_frontline_key_needs_role_user_even_when_it_is_the_fakes_default():
    api = FakeAPI(role="user")
    seeded = api.seed_customer()
    api.seed_calls(2)
    person = _base_user(seeded)
    with pytest.raises(ic.InvalidRequestError) as e:
        api.client(as_user=person.email, api_key=api.new_api_key())
    assert str(e.value) == "as_user needs role='user'"
    c = api.client(role="user", as_user=person.email, api_key=api.new_api_key())
    assert c.conversations.me().email == person.email


def test_generic_frontline_key_sees_every_seeded_call():
    api = FakeAPI()
    ids = api.seed_calls(3)
    c = api.client(role="user", api_key=FAKE_API_KEY)
    assert [b.id for b in c.conversations.calls()] == ids
    assert c.intelligence.whoami()["role"] == "frontline_user"


def test_frontline_key_cannot_run_the_account_layer(world):
    api, seeded, _ = world
    c = api.client(role="user", as_user=_base_user(seeded).email, api_key=api.new_api_key())
    with pytest.raises(ic.WrongLoginError) as e:
        c.accounts.add_base_user(seeded.customer, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                 team=seeded.customer.teams[0], line="2109")
    assert str(e.value) == ("This login has role 'frontline_user'. Account helpers need an administrator login: "
                            "create the client with an administrator's API key.")
    assert api.writes == []


def test_frontline_key_gets_the_same_key_refusals():
    api = FakeAPI()
    c = api.client(role="user", api_key=FAKE_API_KEY)
    with pytest.raises(ic.ApiKeyNotAllowedError):
        c.products.list_products()
    assert [r.answer for r in api.requests] == [403]


def test_revoked_frontline_key_is_refused(world):
    api, seeded, _ = world
    c = api.client(role="user", as_user=_base_user(seeded).email, api_key=FAKE_REVOKED_API_KEY)
    with pytest.raises(ic.AuthError) as e:
        c.conversations.calls()
    assert e.value.code == "API_KEY_INVALID" and FAKE_REVOKED_API_KEY not in str(e.value)


def test_deactivated_persons_key_stops_working(world):
    api, seeded, _ = world
    person = _base_user(seeded)
    c = api.client(role="user", as_user=person.email, api_key=api.new_api_key())
    assert c.conversations.calls()
    admin = api.client(api_key=FAKE_API_KEY)
    admin.users.deactivate_company_user(seeded.company_id, person.user_id)
    with pytest.raises(ic.AuthError) as e:
        c.conversations.calls()
    assert e.value.code == "API_KEY_INVALID"


def test_deactivation_revokes_the_key_for_good(world):
    """As on the platform: deactivating a person revokes their keys (owner_deactivated); reactivating them
    does not bring the keys back."""
    api, seeded, _ = world
    person = _base_user(seeded)
    key = api.new_api_key()
    c = api.client(role="user", as_user=person.email, api_key=key)
    admin = api.client(api_key=FAKE_API_KEY)
    admin.users.deactivate_company_user(seeded.company_id, person.user_id)
    admin.users.reactivate_company_user(seeded.company_id, person.user_id)
    with pytest.raises(ic.AuthError) as e:
        c.conversations.calls()
    assert e.value.code == "API_KEY_INVALID"
    again = api.client(role="user", as_user=person.email, api_key=key)  # the same revoked key, a new client
    with pytest.raises(ic.AuthError):
        again.intelligence.whoami()
    fresh = api.client(role="user", as_user=person.email, api_key=api.new_api_key())  # a new key works
    assert fresh.conversations.calls()


def test_company_deactivation_revokes_every_key_of_the_company(world):
    """As on the platform: deactivating a company revokes all its keys (company_deactivated), for good."""
    api, seeded, _ = world
    first, second = [p for p in seeded.people if p.license == "base_user"][:2]
    clients = [api.client(role="user", as_user=p.email, api_key=api.new_api_key()) for p in (first, second)]
    other = FakeAPI().new_api_key()
    outsider = api.client(role="user", api_key=other)  # a generic frontline login: no company in the fake
    admin = api.client(api_key=FAKE_API_KEY)
    admin.companies.deactivate_company(seeded.company_id)
    admin.companies.reactivate_company(seeded.company_id)
    for c in clients:
        with pytest.raises(ic.AuthError) as e:
            c.conversations.calls()
        assert e.value.code == "API_KEY_INVALID"
    assert admin.intelligence.whoami()["role"] == "reseller_admin"  # the reseller's own key is not the company's
    assert outsider.intelligence.whoami()["role"] == "frontline_user"


def test_one_key_belongs_to_one_login(world):
    api, seeded, _ = world
    first, second = [p for p in seeded.people if p.license == "base_user"][:2]
    key = api.new_api_key()
    api.client(role="user", as_user=first.email, api_key=key)
    api.client(role="user", as_user=first.user_id, api_key=key)  # the same person again: fine
    with pytest.raises(ic.InvalidRequestError, match=REUSED):
        api.client(role="user", as_user=second.email, api_key=key)
    with pytest.raises(ic.InvalidRequestError, match=REUSED):
        api.client(api_key=key)  # the reseller admin
    with pytest.raises(ic.InvalidRequestError, match=REUSED):
        api.client(role="user", api_key=key)  # a generic frontline login
    api.client(api_key=FAKE_API_KEY)
    with pytest.raises(ic.InvalidRequestError, match=REUSED):
        api.client(role="user", as_user=first.email, api_key=FAKE_API_KEY)  # already the reseller admin's


def test_key_client_argument_checks(world):
    api, seeded, _ = world
    person = _base_user(seeded)
    with pytest.raises(ic.InvalidRequestError, match="as_user needs role='user'"):
        api.client(role="admin", as_user=person.email, api_key=api.new_api_key())
    with pytest.raises(ic.InvalidRequestError, match="as_user needs role='user'"):
        api.client(as_user=person.email, api_key=api.new_api_key())  # the fake's default role is admin
    with pytest.raises(ic.InvalidRequestError, match="as_user: the user id or email"):
        api.client(role="user", as_user="nobody@example.com", api_key=api.new_api_key())


# ---------------------------------------------------------------------- admin keys: unchanged

def test_reseller_admin_key_still_gets_no_conversation_data(world):
    api, _, _ = world
    admin = api.client(api_key=FAKE_API_KEY)
    assert admin.intelligence.whoami()["role"] == "reseller_admin"
    with pytest.raises(ic.WrongLoginError) as wrong:
        admin.conversations.calls()
    assert str(wrong.value) == ("This login has role 'reseller_admin'. Conversation helpers need a user login: a "
                                "frontline user's own API key (the person whose calls, tasks and alerts you want), "
                                "or their sign-in.")
    with pytest.raises(ic.FrontlineRequiredError) as frontline:
        admin.intelligence.search_calls()
    assert str(frontline.value) == ("This login has role 'reseller_admin'. Conversation data (calls, alerts, tasks, "
                                    "insights) needs a frontline_user login, such as a frontline user's own API key; "
                                    "admin logins get empty lists.")
    assert admin.calls.list_calls().items == []  # the API's own answer: an empty list


def test_unbound_key_on_a_plain_client_still_acts_as_the_reseller_admin():
    import httpx
    api = FakeAPI()
    c = ic.Client(api_key=api.new_api_key(), transport=httpx.MockTransport(api), sleep=lambda s: None)
    assert c.intelligence.whoami()["role"] == "reseller_admin"
