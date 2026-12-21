"""The outbound webhook routes (IDB-3484; platform IDB-3481 PR #1578 and the delivery queue PR 3b) and the
deprecation of the After Call automation methods."""
from __future__ import annotations

import json
import warnings

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FAKE_API_KEY

LID = "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02"
WID = "0193f1c2-0a1b-7c2d-8e3f-4a5b6c7d8e90"
SID = "0193f1c3-1111-7222-8333-444455556666"
OLD_SID = "0193f1c3-0000-7000-8000-000000000001"
DID = "0193f2a4-5b6c-7d8e-9f00-112233445566"
CALL = "0193f2a3-aaaa-7bbb-8ccc-dddddddddddd"
NEW_SECRET = "whsec_" + "A" * 43 + "="

WEBHOOK = {"id": WID, "owner": {"type": "location", "location_id": LID}, "url": "https://hooks.example.com/ic",
           "events": ["end_of_call_summary"], "enabled": True, "receiver_drops_duplicates": False,
           "signing_secret_last4": "Qx9a", "created_at": "2026-12-18T09:00:00Z",
           "updated_at": "2026-12-18T09:00:00Z"}
DELIVERY = {"id": DID, "webhook_id": WID, "event_type": "end_of_call_summary", "subject_id": CALL,
            "status": "failed", "attempt_count": 8, "last_attempt_at": "2026-12-19T15:02:11Z",
            "next_attempt_at": None, "last_http_status": 503, "last_error_class": "http_5xx",
            "body_cleared": False, "created_at": "2026-12-18T09:00:00Z", "updated_at": "2026-12-19T15:02:11Z"}
ATTEMPT = {"id": "a1", "attempted_at": "2026-12-18T09:00:01Z", "http_status": 503, "duration_ms": 120,
           "error_class": "http_5xx", "resent_by": None}


def api(log, overrides=None):
    """A stand-in for the platform, answering as PR #1578 and PR 3b do (plus one undocumented field each)."""
    overrides = overrides or {}

    def h(r: httpx.Request) -> httpx.Response:
        p = r.url.path.replace("/api/v1", "")
        body = json.loads(r.content) if r.content else None
        log.append((r.method, p, dict(r.url.params), body))
        if (r.method, p) in overrides:
            return overrides[(r.method, p)](r)
        x = {"internal_note": "never passed on"}
        if (r.method, p) == ("GET", f"/locations/{LID}/webhooks"):
            return httpx.Response(200, json={"data": [dict(WEBHOOK, **x)]})
        if (r.method, p) == ("POST", f"/locations/{LID}/webhooks"):
            created = dict(WEBHOOK, **x, url=body["url"], events=body["events"], signing_secret=NEW_SECRET,
                           signing_secret_last4=NEW_SECRET[-4:])
            return httpx.Response(201, json={"data": created}, headers={"Location": f"/api/v1/webhooks/{WID}",
                                                                         "Cache-Control": "no-store"})
        if (r.method, p) == ("GET", f"/webhooks/{WID}"):
            return httpx.Response(200, json={"data": dict(WEBHOOK, **x)})
        if (r.method, p) == ("PATCH", f"/webhooks/{WID}"):
            return httpx.Response(200, json={"data": dict(WEBHOOK, **body, **x)})
        if (r.method, p) == ("DELETE", f"/webhooks/{WID}"):
            return httpx.Response(204)
        if (r.method, p) == ("GET", f"/webhooks/{WID}/signing-secrets"):
            return httpx.Response(200, json={"data": [
                {"id": SID, "last4": "AAA=", "created_via": "rotation", "created_at": "2026-12-18T10:00:00Z",
                 "expires_at": None, **x},
                {"id": OLD_SID, "last4": "Qx9a", "created_via": "webhook_created",
                 "created_at": "2026-12-18T09:00:00Z", "expires_at": "2026-12-19T10:00:00Z"}]})
        if (r.method, p) == ("POST", f"/webhooks/{WID}/signing-secrets"):
            return httpx.Response(201, json={"data": {
                "id": SID, "signing_secret": NEW_SECRET, "last4": "AAA=", "created_via": "rotation",
                "created_at": "2026-12-18T10:00:00Z", "expires_at": None, **x,
                "previous": {"id": OLD_SID, "last4": "Qx9a", "expires_at": "2026-12-19T10:00:00Z", **x}}})
        if (r.method, p) == ("GET", f"/webhooks/{WID}/signing-secrets/{SID}"):
            return httpx.Response(200, json={"data": {
                "id": SID, "signing_secret": NEW_SECRET, "last4": "AAA=", "created_via": "rotation",
                "created_at": "2026-12-18T10:00:00Z", "expires_at": None, **x}})
        if (r.method, p) == ("POST", f"/webhooks/{WID}/test-deliveries"):
            return httpx.Response(200, json={"data": {"status": "failed", "http_status": None, "duration_ms": 245,
                                                      "error_class": "timeout", **x}})
        if (r.method, p) == ("GET", f"/webhooks/{WID}/deliveries"):
            cursor = r.url.params.get("cursor")
            if cursor is None:
                return httpx.Response(200, json={"data": [dict(DELIVERY, **x)],
                                                 "pagination": {"next_cursor": "eyJjIjoi+/=", "has_more": True}})
            return httpx.Response(200, json={"data": [dict(DELIVERY, id="d2", status="delivered")],
                                             "pagination": {"next_cursor": None, "has_more": False}})
        if (r.method, p) == ("GET", f"/webhooks/{WID}/deliveries/{DID}"):
            return httpx.Response(200, json={"data": dict(DELIVERY, **x, attempts=[dict(ATTEMPT, **x)])})
        if (r.method, p) == ("POST", f"/webhooks/{WID}/deliveries/{DID}/attempts"):
            return httpx.Response(202, json={"data": {"id": DID, "status": "waiting"}},
                                  headers={"Location": f"/api/v1/webhooks/{WID}/deliveries/{DID}"})
        if p.endswith("/after-call/automation") and r.method == "GET":
            return httpx.Response(200, json={"data": {"webhook_url": "https://hooks.example.com/x", "enabled": True}},
                                  headers={"Deprecation": "@1799020800", "Sunset": "Mon, 05 Apr 2027 00:00:00 GMT"})
        if p.endswith("/after-call/automation") and r.method == "PUT":
            return httpx.Response(200, json={"data": body})
        if p.endswith("/after-call/automation/test"):
            return httpx.Response(200, json={"data": {"success": True, "http_status": 200}})
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": p}})
    return h


def client(log, overrides=None, **kw):
    return ic.Client(api_key=FAKE_API_KEY, transport=httpx.MockTransport(api(log, overrides)),
                     sleep=lambda s: None, **kw)


@pytest.fixture
def log():
    return []


# ---------------------------------------------------------------------- webhooks


def test_list_location_webhooks(log):
    out = client(log).webhooks.list_location_webhooks(LID)
    assert log[-1][:2] == ("GET", f"/locations/{LID}/webhooks")
    assert ic.unwrap(out) == [WEBHOOK]                     # an undocumented field is dropped


def test_create_location_webhook_returns_the_first_secret_hidden_when_printed(log):
    out = client(log).webhooks.create_location_webhook(
        LID, {"url": "https://hooks.example.com/ic/new", "events": ["end_of_call_summary"],
              "enabled": True, "receiver_drops_duplicates": True})
    assert log[-1] == ("POST", f"/locations/{LID}/webhooks", {}, {
        "url": "https://hooks.example.com/ic/new", "events": ["end_of_call_summary"], "enabled": True,
        "receiver_drops_duplicates": True})
    hook = ic.unwrap(out)
    assert hook["signing_secret"] == NEW_SECRET and hook["url"] == "https://hooks.example.com/ic/new"
    assert "internal_note" not in hook
    for printed in (repr(out), str(out), repr(hook), str(hook)):
        assert NEW_SECRET not in printed and NEW_SECRET[6:] not in printed
        assert "/ic/new" not in printed                  # a webhook address can carry a secret in its path
    assert hook == dict(hook) and isinstance(hook, dict)


def test_create_checks_the_body_before_sending(log):
    c = client(log)
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_location_webhook(LID, {"events": ["end_of_call_summary"]})           # url missing
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_location_webhook(LID, {"url": "https://h.example.com", "events": "end_of_call_summary"})
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_location_webhook(LID, {"url": "https://h.example.com", "events": [], "secret": "x"})
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.create_location_webhook("..", {"url": "https://h.example.com", "events": []})
    assert log == []


def test_get_update_delete_webhook(log):
    c = client(log)
    assert ic.unwrap(c.webhooks.get_webhook(WID)) == WEBHOOK
    out = c.webhooks.update_webhook(WID, {"enabled": False, "receiver_drops_duplicates": True})
    assert log[-1] == ("PATCH", f"/webhooks/{WID}", {}, {"enabled": False, "receiver_drops_duplicates": True})
    assert ic.unwrap(out)["enabled"] is False and "internal_note" not in ic.unwrap(out)
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.update_webhook(WID, {"enabled": "no"})
    assert c.webhooks.delete_webhook(WID) is None
    assert log[-1][:2] == ("DELETE", f"/webhooks/{WID}")


def test_webhook_errors_map_to_the_error_tree(log):
    def answer(status, code, headers=None):
        return lambda r: httpx.Response(status, json={"error": {"code": code, "message": "m", "request_id": "rq"}},
                                        headers=headers)
    c = client(log, {("POST", f"/locations/{LID}/webhooks"): answer(409, "CONFLICT"),
                     ("GET", f"/webhooks/{WID}"): answer(404, "NOT_FOUND"),
                     ("PATCH", f"/webhooks/{WID}"): answer(422, "EVENT_NOT_SUPPORTED"),
                     ("POST", f"/webhooks/{WID}/test-deliveries"): answer(503, "SIGNING_UNAVAILABLE"),
                     ("POST", f"/webhooks/{WID}/signing-secrets"): answer(429, "RATE_LIMITED",
                                                                          {"Retry-After": "3000"})})
    with pytest.raises(ic.ConflictError):
        c.webhooks.create_location_webhook(LID, {"url": "https://h.example.com/a", "events": ["end_of_call_summary"]})
    with pytest.raises(ic.NotFoundError):
        c.webhooks.get_webhook(WID)
    with pytest.raises(ic.ValidationError) as e:
        c.webhooks.update_webhook(WID, {"events": ["first_alert_triggered"]})
    assert e.value.code == "EVENT_NOT_SUPPORTED"
    with pytest.raises(ic.ApiError) as e:
        c.webhooks.test_webhook(WID)
    assert (e.value.status, e.value.code) == (503, "SIGNING_UNAVAILABLE")
    with pytest.raises(ic.RateLimitError) as e:
        c.webhooks.create_webhook_signing_secret(WID)
    assert e.value.retry_after == 3000


# ---------------------------------------------------------------------- signing secrets and test sends


def _secret_create_recorder(replies):
    """POST /signing-secrets answering each reply in turn, recording the Idempotency-Key of every try."""
    keys = []

    def h(r: httpx.Request) -> httpx.Response:
        keys.append(r.headers.get("Idempotency-Key"))
        return replies[min(len(keys), len(replies)) - 1]()
    return keys, h


def _created():
    return httpx.Response(201, json={"data": {
        "id": SID, "signing_secret": NEW_SECRET, "last4": "AAA=", "created_via": "rotation",
        "created_at": "2026-12-18T10:00:00Z", "expires_at": None, "previous": None}})


def _already_created():
    return httpx.Response(409, json={"error": {
        "code": "SECRET_ALREADY_CREATED",
        "message": "A signing secret was already created for this Idempotency-Key. Its value is shown only once; "
                   "view it at the address in the Location header."}},
        headers={"Location": f"/api/v1/webhooks/{WID}/signing-secrets/{SID}", "Cache-Control": "no-store"})


def test_creating_a_secret_sends_an_idempotency_key(log):
    keys, h = _secret_create_recorder([_created])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    c.webhooks.create_webhook_signing_secret(WID)
    c.webhooks.create_webhook_signing_secret(WID, idempotency_key="my-key-1")
    assert keys[0] and len(keys[0]) == 36 and keys[1] == "my-key-1"


@pytest.mark.parametrize("bad", ["", "   ", "\t", "key\r\nX-Evil: 1", "key\nnext", "k\x00y", "k\x7fy", "clé", 5, b"key"])
def test_a_blank_or_control_character_idempotency_key_is_refused_before_sending(log, bad):
    """A blank key reaches the API as no key, yet the POST would still be retried after a 5xx, so a lost
    reply could make a second secret; control characters cannot go in a header. Nothing is sent."""
    c = client(log)
    with pytest.raises(ic.InvalidRequestError) as e:
        c.webhooks.create_webhook_signing_secret(WID, idempotency_key=bad)
    assert "idempotency_key" in str(e.value)
    assert log == []


def test_an_idempotency_key_with_inner_spaces_is_sent_as_given(log):
    keys, h = _secret_create_recorder([_created])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    c.webhooks.create_webhook_signing_secret(WID, idempotency_key="rotate 2026-12-21 a")
    c.webhooks.create_webhook_signing_secret(WID)                       # left out: a new UUID
    assert keys[0] == "rotate 2026-12-21 a" and len(keys[1]) == 36


def test_creating_a_secret_retries_a_5xx_with_the_same_key(log):
    keys, h = _secret_create_recorder([lambda: httpx.Response(502), _created])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    created = ic.unwrap(c.webhooks.create_webhook_signing_secret(WID))
    assert created["signing_secret"] == NEW_SECRET
    assert len(keys) == 2 and keys[0] == keys[1]


def test_a_retry_the_api_already_answered_returns_the_secret_it_made(log):
    """The first try made the secret but its reply was lost (here a 502); the retry gets 409
    SECRET_ALREADY_CREATED, so the SDK reads the secret at the Location the API names."""
    keys, h = _secret_create_recorder([lambda: httpx.Response(502), _already_created])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    got = ic.unwrap(c.webhooks.create_webhook_signing_secret(WID))
    assert got["id"] == SID and got["signing_secret"] == NEW_SECRET
    assert log[-1][:2] == ("GET", f"/webhooks/{WID}/signing-secrets/{SID}")


def test_other_conflicts_on_secret_create_are_raised(log):
    other = lambda: httpx.Response(409, json={"error": {"code": "CONFLICT", "message": "request is already in progress"}})  # noqa: E731
    keys, h = _secret_create_recorder([other])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    with pytest.raises(ic.ConflictError) as e:
        c.webhooks.create_webhook_signing_secret(WID)
    assert e.value.location is None


def test_a_conflict_keeps_the_location_header(log):
    keys, h = _secret_create_recorder([_already_created])
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h,
                     ("GET", f"/webhooks/{WID}/signing-secrets/{SID}"): lambda r: httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": "gone"}})})
    with pytest.raises(ic.NotFoundError):
        c.webhooks.create_webhook_signing_secret(WID)
    with pytest.raises(ic.ConflictError) as e:
        c._call("createWebhookSigningSecret", path={"webhookId": WID}, query={}, body=None)
    assert e.value.location == f"/api/v1/webhooks/{WID}/signing-secrets/{SID}"



@pytest.mark.parametrize("location", [
    None,                                                              # no Location header at all
    f"/api/v1/webhooks/{WID}",                                         # names the webhook, not a secret
    f"/api/v1/webhooks/{WID}/signing-secrets/",                        # no secret id
    f"/api/v1/webhooks/{WID}/signing-secrets/..",                      # not an id
    f"/api/v1/webhooks/{WID}/signing-secrets/a%2Fb",                   # not an id
    f"/api/v1/webhooks/{WID}/signing-secrets/not-a-uuid",              # secret ids are UUIDs
    f"/api/v1/webhooks/0193f1c2-0a1b-7c2d-8e3f-000000000000/signing-secrets/{SID}",  # another webhook
])
def test_already_created_whose_location_names_no_secret_of_this_webhook_is_raised(log, location):
    """409 SECRET_ALREADY_CREATED whose Location is missing or does not name a secret of this webhook: the
    SDK reads nothing and raises the ConflictError itself, never an error about an argument the caller
    did not pass."""
    def h(r):
        return httpx.Response(409, json={"error": {"code": "SECRET_ALREADY_CREATED", "message": "m"}},
                              headers={"Location": location} if location else {})
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    with pytest.raises(ic.ConflictError) as e:
        c.webhooks.create_webhook_signing_secret(WID)
    assert e.value.code == "SECRET_ALREADY_CREATED" and e.value.location == location
    assert not [x for x in log if x[0] == "GET"]


def test_already_created_matches_the_webhook_id_in_any_case(log):
    keys, h = _secret_create_recorder([_already_created])
    c = client(log, {("POST", f"/webhooks/{WID.upper()}/signing-secrets"): h,
                     ("GET", f"/webhooks/{WID.upper()}/signing-secrets/{SID}"):
                         lambda r: httpx.Response(200, json={"data": {
                             "id": SID, "signing_secret": NEW_SECRET, "last4": "AAA=", "created_via": "rotation",
                             "created_at": "2026-12-18T10:00:00Z", "expires_at": None}})})
    got = ic.unwrap(c.webhooks.create_webhook_signing_secret(WID.upper()))
    assert got["id"] == SID


def test_creating_a_secret_retries_a_network_failure_with_the_same_key(log):
    tries = []

    def h(r):
        tries.append(r.headers.get("Idempotency-Key"))
        if len(tries) == 1:
            raise httpx.ReadTimeout("lost", request=r)
        return _created()
    c = client(log, {("POST", f"/webhooks/{WID}/signing-secrets"): h})
    assert ic.unwrap(c.webhooks.create_webhook_signing_secret(WID))["signing_secret"] == NEW_SECRET
    assert len(tries) == 2 and tries[0] == tries[1]


def test_create_test_and_resend_are_never_retried_after_a_network_failure(log):
    def lost(r):
        raise httpx.ReadTimeout("lost", request=r)
    posts = [("POST", f"/locations/{LID}/webhooks"), ("POST", f"/webhooks/{WID}/test-deliveries"),
             ("POST", f"/webhooks/{WID}/deliveries/{DID}/attempts")]
    c = client(log, {k: lost for k in posts})
    calls = [lambda: c.webhooks.create_location_webhook(LID, {"url": "https://h.example.com/a",
                                                              "events": ["end_of_call_summary"]}),
             lambda: c.webhooks.test_webhook(WID),
             lambda: c.webhooks.resend_webhook_delivery(WID, DID)]
    for (method, path), call in zip(posts, calls):
        with pytest.raises(ic.NetworkError):
            call()
        assert sum(1 for m, p, _, _ in log if (m, p) == (method, path)) == 1


def test_signing_secrets(log):
    c = client(log)
    listed = ic.unwrap(c.webhooks.list_webhook_signing_secrets(WID))
    assert [s["id"] for s in listed] == [SID, OLD_SID] and all("signing_secret" not in s for s in listed)
    assert all("internal_note" not in s for s in listed)

    created = ic.unwrap(c.webhooks.create_webhook_signing_secret(WID))
    assert log[-1] == ("POST", f"/webhooks/{WID}/signing-secrets", {}, None)
    assert created["signing_secret"] == NEW_SECRET
    assert created["previous"] == {"id": OLD_SID, "last4": "Qx9a", "expires_at": "2026-12-19T10:00:00Z"}
    assert NEW_SECRET not in repr(created) and NEW_SECRET not in str(created)

    viewed = ic.unwrap(c.webhooks.get_webhook_signing_secret(WID, SID))
    assert log[-1][:2] == ("GET", f"/webhooks/{WID}/signing-secrets/{SID}")
    assert viewed["signing_secret"] == NEW_SECRET and "internal_note" not in viewed
    assert NEW_SECRET not in repr(viewed)


def test_test_delivery(log):
    out = ic.unwrap(client(log).webhooks.test_webhook(WID))
    assert log[-1] == ("POST", f"/webhooks/{WID}/test-deliveries", {}, None)
    assert out == {"status": "failed", "http_status": None, "duration_ms": 245, "error_class": "timeout"}


# ---------------------------------------------------------------------- deliveries


def test_list_deliveries_is_a_cursor_page(log):
    c = client(log)
    page = c.webhooks.list_webhook_deliveries(WID, status="failed", limit=20)
    assert log[-1][:3] == ("GET", f"/webhooks/{WID}/deliveries", {"status": "failed", "limit": "20"})
    assert isinstance(page, ic.Page) and page.items == [DELIVERY]
    assert page.has_more and page.next_cursor == "eyJjIjoi+/="
    c.webhooks.list_webhook_deliveries(WID, cursor=page.next_cursor)
    assert log[-1][2] == {"cursor": "eyJjIjoi+/="}     # sent URL-encoded and read back unchanged


def test_iter_deliveries_follows_cursors_100_at_a_time(log):
    ids = [d["id"] for d in client(log).webhooks.iter_webhook_deliveries(WID, status="failed")]
    assert ids == [DID, "d2"]
    assert [q for _, p, q, _ in log] == [{"status": "failed", "limit": "100"},
                                         {"status": "failed", "limit": "100", "cursor": "eyJjIjoi+/="}]


def test_delivery_detail_and_resend(log):
    c = client(log)
    detail = ic.unwrap(c.webhooks.get_webhook_delivery(WID, DID))
    assert log[-1][:2] == ("GET", f"/webhooks/{WID}/deliveries/{DID}")
    assert detail == dict(DELIVERY, attempts=[ATTEMPT])
    out = c.webhooks.resend_webhook_delivery(WID, DID)
    assert log[-1] == ("POST", f"/webhooks/{WID}/deliveries/{DID}/attempts", {}, None)
    assert ic.unwrap(out) == {"id": DID, "status": "waiting"}


def test_resend_refusals(log):
    def answer(status, code):
        return lambda r: httpx.Response(status, json={"error": {"code": code, "message": "m"}})
    c = client(log, {("POST", f"/webhooks/{WID}/deliveries/{DID}/attempts"): answer(409, "CONFLICT"),
                     ("GET", f"/webhooks/{WID}/deliveries"): answer(400, "BAD_REQUEST")})
    with pytest.raises(ic.ConflictError):
        c.webhooks.resend_webhook_delivery(WID, DID)
    with pytest.raises(ic.ValidationError):
        c.webhooks.list_webhook_deliveries(WID, cursor="not-a-cursor")
    with pytest.raises(ic.InvalidRequestError):
        c.webhooks.get_webhook_delivery(WID, "a/b")


def test_new_methods_issue_no_deprecation_warning(log):
    c = client(log)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        c.webhooks.list_location_webhooks(LID)
        c.webhooks.get_webhook(WID)
        c.webhooks.list_webhook_deliveries(WID)


# ---------------------------------------------------------------------- the deprecated After Call methods


DEPRECATED = [
    ("webhooks.get_after_call_webhook", lambda c: c.webhooks.get_after_call_webhook(LID),
     "list_location_webhooks"),
    ("webhooks.save_after_call_webhook",
     lambda c: c.webhooks.save_after_call_webhook(LID, {"webhook_url": "https://hooks.example.com/y", "enabled": True}),
     "create_location_webhook"),
    ("webhooks.test_after_call_webhook", lambda c: c.webhooks.test_after_call_webhook(LID),
     "test_webhook"),
    ("intelligence.get_after_call_webhook", lambda c: c.intelligence.get_after_call_webhook(LID),
     "list_location_webhooks"),
    ("intelligence.set_after_call_webhook",
     lambda c: c.intelligence.set_after_call_webhook(LID, "https://hooks.example.com/y"),
     "create_location_webhook"),
    ("intelligence.test_after_call_webhook", lambda c: c.intelligence.test_after_call_webhook(LID),
     "test_webhook"),
]


@pytest.mark.parametrize("name,call,replacement", DEPRECATED, ids=[d[0] for d in DEPRECATED])
def test_after_call_methods_are_deprecated_but_still_work(log, name, call, replacement):
    c = client(log)
    with pytest.warns(DeprecationWarning) as caught:
        out = call(c)
    deprecations = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == 1, [str(w.message) for w in deprecations]
    text = str(deprecations[0].message)
    assert name.split(".")[1] in text and replacement in text and "5 April 2027" in text
    assert deprecations[0].filename == __file__              # points at the caller's line
    assert out is not None and "after-call/automation" in log[-1][1]


def test_deprecated_methods_return_what_they_did(log):
    c = client(log)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert c.intelligence.get_after_call_webhook(LID) == {"webhook_url": "https://hooks.example.com/x",
                                                              "enabled": True}
        assert c.intelligence.test_after_call_webhook(LID) == ic.WebhookTestResult(True, 200)
        assert ic.unwrap(c.webhooks.get_after_call_webhook(LID))["enabled"] is True


def test_posts_are_never_retried_after_a_5xx(log):
    """Create, the test send and resend are not idempotent: one 5xx answer is final (sent once).
    Creating a signing secret carries an Idempotency-Key, so it is retried (see the tests above)."""
    def fail(r):
        return httpx.Response(503, json={"error": {"code": "SIGNING_UNAVAILABLE", "message": "m"}})
    posts = [("POST", f"/locations/{LID}/webhooks"), ("POST", f"/webhooks/{WID}/test-deliveries"),
             ("POST", f"/webhooks/{WID}/deliveries/{DID}/attempts")]
    c = client(log, {k: fail for k in posts})
    calls = [lambda: c.webhooks.create_location_webhook(LID, {"url": "https://h.example.com/a",
                                                              "events": ["end_of_call_summary"]}),
             lambda: c.webhooks.test_webhook(WID),
             lambda: c.webhooks.resend_webhook_delivery(WID, DID)]
    for (method, path), call in zip(posts, calls):
        with pytest.raises(ic.ApiError) as e:
            call()
        assert e.value.status == 503
        assert sum(1 for m, p, _, _ in log if (m, p) == (method, path)) == 1
    # A read is retried (max_retries 3), so the contrast is real.
    c2 = client(log, {("GET", f"/webhooks/{WID}"): fail})
    with pytest.raises(ic.ApiError):
        c2.webhooks.get_webhook(WID)
    assert sum(1 for m, p, _, _ in log if (m, p) == ("GET", f"/webhooks/{WID}")) == 4


# The published spec's summary for each webhook route (docs IDB-3483). The routes allow reseller admins,
# customer admins and location admins for their own locations; the summaries name what each route does.
PUBLISHED_SUMMARIES = {
    "listLocationWebhooks": "List a location's webhooks",
    "createLocationWebhook": "Create a location webhook",
    "getWebhook": "Read a webhook",
    "updateWebhook": "Change a webhook",
    "deleteWebhook": "Delete a webhook",
    "listWebhookSigningSecrets": "List a webhook's signing secrets",
    "createWebhookSigningSecret": "Create a new signing secret",
    "getWebhookSigningSecret": "Read a signing secret",
    "testWebhook": "Send a test event",
    "listWebhookDeliveries": "List a webhook's deliveries",
    "getWebhookDelivery": "Read a delivery and its attempts",
    "resendWebhookDelivery": "Resend a delivery",
}


def test_webhook_routes_carry_the_published_summaries():
    from importlib.resources import files

    spec = json.loads(files("intelligence_cloud").joinpath("data/spec.json").read_text(encoding="utf-8"))
    got = {op: spec["operations"][op]["summary"] for op in PUBLISHED_SUMMARIES}
    assert got == PUBLISHED_SUMMARIES
    c = ic.Client(api_key=FAKE_API_KEY, base_url="https://api.example.com")
    for op, summary in PUBLISHED_SUMMARIES.items():
        name = "".join("_" + ch.lower() if ch.isupper() else ch for ch in op)
        assert getattr(c.webhooks, name).__doc__.startswith(summary + ". "), name
