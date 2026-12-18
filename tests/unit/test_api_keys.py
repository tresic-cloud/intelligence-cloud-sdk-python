"""API key sign-in (0.4.0): the shared vectors, the header, no sign-in, final 401s, refusals, redaction,
the deprecation of password sign-in and of mfa_off, and the fake's key support."""
from __future__ import annotations

import json
import pathlib
import warnings

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud import _apikey, client as client_mod
from intelligence_cloud.testing import FAKE_API_KEY, FAKE_REVOKED_API_KEY, FakeAPI

VECTORS = json.loads((pathlib.Path(__file__).parent / "fixtures" / "api_key_vectors.json").read_text())
KEY = VECTORS["valid"][0]


class Recorder:
    """A transport that answers from a list and records every request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return r() if callable(r) else r


def key_client(*responses, **kw):
    t = Recorder(*responses)
    kw.setdefault("sleep", lambda s: None)
    return ic.Client(api_key=KEY, transport=httpx.MockTransport(t), **kw), t


ME = httpx.Response(200, json={"data": {"id": "u1", "role": "reseller_admin", "reseller_id": "r1"}})


@pytest.mark.parametrize("key", VECTORS["valid"])
def test_valid_vectors_pass(key):
    assert _apikey.is_api_key(key)
    ic.Client(api_key=key)


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_vectors_refused_without_echo(case):
    assert not _apikey.is_api_key(case["key"])
    with pytest.raises(ic.InvalidRequestError) as e:
        ic.Client(api_key=case["key"])
    assert "copied whole" in str(e.value)
    if case["key"]:
        assert case["key"].strip() not in str(e.value)


def test_header_on_every_request_and_no_sign_in():
    c, t = key_client(ME)
    c.intelligence.whoami()
    c.intelligence.whoami()
    assert [r.url.path for r in t.requests] == ["/api/v1/me", "/api/v1/me"]
    assert all(r.headers["Authorization"] == f"Bearer {KEY}" for r in t.requests)
    assert c.auth_method == "api_key"


def test_401_is_final_and_not_retried():
    bad = httpx.Response(401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
                         json={"error": {"code": "API_KEY_INVALID", "message": "The API key cannot be used."}})
    c, t = key_client(bad)
    with pytest.raises(ic.AuthError) as e:
        c.intelligence.whoami()
    assert e.value.code == "API_KEY_INVALID" and len(t.requests) == 1
    assert "cannot be used" in str(e.value)


def test_403_maps_to_not_allowed_with_template():
    refused = httpx.Response(403, json={"error": {"code": "API_KEY_NOT_ALLOWED",
                                                  "message": "API keys cannot be used for this request."}})
    c, _ = key_client(refused)
    with pytest.raises(ic.ApiKeyNotAllowedError) as e:
        c.companies.get_company("00000000-0000-4000-8000-000000000001")
    assert e.value.operation == "GET /companies/{companyId}"
    assert "00000000-0000-4000-8000-000000000001" not in str(e.value)
    assert e.value.status == 403 and e.value.code == "API_KEY_NOT_ALLOWED"


def test_503_is_retried():
    down = httpx.Response(503, json={"error": {"code": "SERVICE_UNAVAILABLE", "message": "x"}})
    c, t = key_client(down, ME)
    assert c.intelligence.whoami()["role"] == "reseller_admin"
    assert len(t.requests) == 2


@pytest.mark.parametrize("call", [
    lambda c: c.companies.get_companies_mfa_summary("r1"),
    lambda c: c.companies.update_company("00000000-0000-4000-8000-000000000001", {"mfa_enforced": False}),
])
def test_known_refusals_raise_before_sending(call):
    c, t = key_client(ME)
    with pytest.raises(ic.ApiKeyNotAllowedError):
        call(c)
    assert t.requests == []


@pytest.mark.parametrize("call,operation", [
    (lambda c: c.products.list_products(), "GET /products"),
    (lambda c: c.connectors.list_connector_types(), "GET /connector-types"),
])
def test_catalogue_reads_are_sent_and_the_platform_decides(call, operation):
    refused = httpx.Response(403, json={"error": {"code": "API_KEY_NOT_ALLOWED",
                                                  "message": "API keys cannot be used for this request."}})
    c, t = key_client(refused)
    with pytest.raises(ic.ApiKeyNotAllowedError) as e:
        call(c)
    assert len(t.requests) == 1 and e.value.operation == operation
    ok, t2 = key_client(httpx.Response(200, json={"data": []}))
    call(ok)  # once the platform opens the route, the same call succeeds
    assert len(t2.requests) == 1


def test_fake_refuses_catalogue_reads_to_a_key():
    api = FakeAPI()
    c = api.client(api_key=FAKE_API_KEY)
    for call in (c.products.list_products, c.connectors.list_connector_types):
        with pytest.raises(ic.ApiKeyNotAllowedError):
            call()
    assert [r.answer for r in api.requests] == [403, 403]


def test_login_and_logout_not_for_keys():
    c, t = key_client(ME)
    for fn in (c.login, c.logout):
        with pytest.raises(ic.InvalidRequestError):
            fn()
    assert t.requests == []


def test_exclusive_options_and_env(monkeypatch):
    with pytest.raises(ic.InvalidRequestError, match="not both"):
        ic.Client("a@example.com", "pw", api_key=KEY)
    with pytest.raises(ic.InvalidRequestError, match="token_store"):
        ic.Client(api_key=KEY, token_store=ic.MemoryTokenStore())
    monkeypatch.setenv("IC_API_KEY", KEY)
    assert ic.Client().auth_method == "api_key"
    monkeypatch.setattr(client_mod, "_password_warned", True)
    assert ic.Client("a@example.com", "pw").auth_method == "password"  # explicit arguments win
    monkeypatch.setenv("IC_API_KEY", "icl_live_nope")
    with pytest.raises(ic.InvalidRequestError):
        ic.Client()
    monkeypatch.delenv("IC_API_KEY")
    for args in ((), ("a@example.com",), ("a@example.com", ""), (None, "pw")):
        with pytest.raises(ic.InvalidRequestError, match="Give api_key"):  # fails when built, as in every SDK
            ic.Client(*args)


def test_key_never_printed():
    c, _ = key_client(ME)
    assert KEY not in repr(c) and "api_key" in repr(c)
    lookup = KEY.split("_")[2]
    e = ic.ApiError(500, "X", f"echo {KEY} and icl_live_garbage", public_message=f"ours {KEY}")
    for text in (str(e), e.server_message, e.message, repr(e)):
        assert KEY not in text
    assert f"icl_live_{lookup}_[REDACTED]" in e.server_message
    assert _apikey.redact_keys("x icl_live_garbage y") == "x icl_[REDACTED] y"
    nested = ic.AccountError("company", None, ic.ApiError(400, None, KEY, public_message=KEY))
    assert KEY not in str(nested) and KEY not in str(nested.cause)


def test_password_warning_once(monkeypatch):
    monkeypatch.setattr(client_mod, "_password_warned", False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ic.Client("a@example.com", "pw")
        ic.Client("a@example.com", "pw")
        ic.Client(api_key=KEY)
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 1 and "31 March 2027" in str(dep[0].message)


def _spec(**kw):
    base = dict(company_name="Riverbend Auto Group",
                admin=ic.PersonSpec("pat.lee@example.com", "Pat", "Lee", phone_number="+15555550100"),
                team=ic.TeamSpec(name="Riverbend - Main", street="100 River Rd", city="Springfield", state="IL",
                                 country="US", zipcode="62701", vertical="service-providers"))
    base.update(kw)
    return ic.CustomerSpec(**base)


def test_mfa_off_with_key_refused_before_any_request():
    api = FakeAPI()
    c = api.client(api_key=FAKE_API_KEY)
    with pytest.raises(ic.ApiKeyNotAllowedError, match="sign-in codes off"):
        c.accounts.create_customer(_spec(mfa_off=True))
    assert api.requests == []


def test_mfa_off_with_password_warns():
    api = FakeAPI()
    c = api.client(role="admin")
    with pytest.warns(DeprecationWarning, match="mfa_off is deprecated"):
        c.accounts.create_customer(_spec(mfa_off=True))


def test_fake_key_client_runs_the_account_layer():
    api = FakeAPI()
    c = api.client(api_key=FAKE_API_KEY)
    conn = ic.ConnectorSpec.netsapiens("https://pbx.example.com/ns-api/v2", "riverbend1.example.com", "example-key")
    cust = c.accounts.create_customer(_spec(connector=conn))
    assert cust.company_id and api.auth_log == []
    member = c.accounts.add_base_user(cust, ic.PersonSpec("sam.ortiz@example.com", "Sam", "Ortiz"),
                                      team=cust.teams[0], line="2109")
    assert member.user_id
    assert all(r.answer < 400 for r in api.requests)


def test_fake_models_refusals_and_revocation():
    api = FakeAPI()
    with pytest.raises(ic.AuthError) as e:
        api.client(api_key=FAKE_REVOKED_API_KEY).intelligence.whoami()
    assert e.value.code == "API_KEY_INVALID"
    c = api.client(api_key=FAKE_API_KEY)
    resp = c._send_with_retries("GET", "/products", op_id="listProducts")  # past the client's own check
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "API_KEY_NOT_ALLOWED"
    with pytest.raises(ic.InvalidRequestError):  # a frontline key needs role="user" (test_frontline_keys.py)
        api.client(role="admin", as_user="nobody@example.com", api_key=FAKE_API_KEY)
