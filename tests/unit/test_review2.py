"""Receivers, tokens and errors."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud.testing import FAKE_API_KEY
from intelligence_cloud import _spec

from .test_client import UID, login_ok, make, token_body

SAMPLE = Path(__file__).resolve().parents[2] / "examples" / "after-call-sample.json"


# ------------------------------------------------------------------ receiver

def test_sample_event_parses():
    ev = ic.parse_after_call_event(SAMPLE.read_bytes())
    assert isinstance(ev, ic.AfterCallEvent) and ev.is_test and ev.summary.sentiment == "positive"


def test_other_event_types_are_unknown_not_errors():
    for body in ({"type": "something_new", "version": "2.0", "x": 1}, {"no_type": True}):
        ev = ic.parse_after_call_event(json.dumps(body))
        assert isinstance(ev, ic.UnknownEvent)
    assert ic.parse_after_call_event(b'{"type": "something_new", "version": "2.0"}').type == "something_new"
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_after_call_event(b"[1, 2]")
    with pytest.raises(ic.WebhookPayloadError):
        ic.parse_after_call_event(b"not json")


def test_body_size_is_capped():
    big = b'{"type": "end_of_call_summary", "pad": "' + b"x" * ic.MAX_EVENT_BYTES + b'"}'
    with pytest.raises(ic.PayloadTooLargeError):
        ic.parse_after_call_event(big)
    with pytest.raises(ic.PayloadTooLargeError):
        ic.parse_after_call_event(SAMPLE.read_bytes(), max_bytes=100)
    assert isinstance(ic.PayloadTooLargeError("x"), ic.WebhookPayloadError)


# ------------------------------------------------------------------ client

def test_base_url_must_be_https():
    with pytest.raises(ic.InvalidRequestError):
        ic.Client(api_key=FAKE_API_KEY, base_url="http://api.example.com/api/v1")
    for ok in ("https://api.example.com/api/v1", "http://localhost:8080/api/v1", "http://127.0.0.1/api/v1"):
        ic.Client(api_key=FAKE_API_KEY, base_url=ok).close()


def test_exception_text_never_carries_server_message():
    secret = "number 5555550142 refused at Other Company - Main"

    def h(r):
        if r.url.path.endswith("/auth/login"):
            return login_ok(r)
        return httpx.Response(422, json={"error": {"code": "VALIDATION_ERROR", "message": secret,
                                                   "request_id": "req-1"}})
    c, _, _ = make(h)
    with pytest.raises(ic.ValidationError) as e:
        c.account.get_me()
    assert e.value.message == secret
    assert str(e.value) == "HTTP 422 VALIDATION_ERROR (request_id req-1)"


def test_retry_after_above_60_is_not_waited_out():
    def h(r):
        if r.url.path.endswith("/auth/login"):
            return login_ok(r)
        return httpx.Response(429, headers={"Retry-After": "3600"}, json={"error": {"code": "RATE_LIMITED"}})
    c, t, sleeps = make(h)
    with pytest.raises(ic.RateLimitError) as e:
        c.account.get_me()
    assert sleeps == [] and e.value.retry_after == 3600
    assert len([r for r in t.requests if r.url.path.endswith("/me")]) == 1


def test_login_rate_limit_wait_is_configurable():
    def h(r):
        return httpx.Response(429, json={"error": {"code": "RATE_LIMITED"}})
    c, t, sleeps = make(h, login_rate_limit_wait=0)
    with pytest.raises(ic.RateLimitError):
        c.login()
    assert sleeps == [] and len(t.requests) == 1


def test_refresh_429_retries_the_same_refresh_token_without_signing_in():
    sent = []
    state = {"refresh_429": 2}

    def h(r):
        p = r.url.path
        if p.endswith("/auth/login"):
            sent.append(("login", None))
            return httpx.Response(200, json=token_body(1))
        if p.endswith("/auth/refresh"):
            sent.append(("refresh", json.loads(r.content)["refresh_token"]))
            if state["refresh_429"]:
                state["refresh_429"] -= 1
                return httpx.Response(429, headers={"Retry-After": "2"}, json={})
            return httpx.Response(200, json=token_body(2))
        if r.headers["Authorization"] == "Bearer A1":
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED"}})
        return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user"}})
    c, t, sleeps = make(h)
    c.account.get_me()
    assert sent == [("login", None), ("refresh", "R1"), ("refresh", "R1"), ("refresh", "R1")]
    assert sleeps == [2.0, 2.0]


def test_naive_datetime_refused():
    from datetime import datetime
    with pytest.raises(ic.InvalidRequestError):
        _spec.format_datetime(datetime(2026, 11, 1), "date_from")


def test_nanp_numbers_sent_as_ten_digits():
    q = _spec.encode_query("listAlerts", {"numbers": ["+1 555-555-0142", "15555550143", "5555550144", "2101"]})
    assert q == {"numbers": "5555550142,5555550143,5555550144,2101"}


def test_keep_unknown_fields_only_on_lifecycle_reads():
    def h(r):
        p = r.url.path
        if p.endswith("/auth/login"):
            return login_ok(r)
        if p.endswith("/me"):
            return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user", "unexpected_flag": True}})
        if "/calls/" in p:
            return httpx.Response(200, json={"data": {"id": UID, "new_field": 1, "analysis": {"unexpected_field": 1},
                                                      "vcon": {"recording_url": "u", "unexpected_id": "x"}}})
        if "/connectors/" in p:
            return httpx.Response(200, json={"data": {"id": UID, "status": "active", "new_field": 2,
                                                      "config": {"domain": "d", "unexpected_ref": "secret"},
                                                      "invitation_link": "https://app.example.com/x"}})
        return httpx.Response(404, json={})
    c, _, _ = make(h, keep_unknown_fields=True)
    conn = c.connectors.get_connector("l", UID)["data"]
    assert conn["new_field"] == 2 and conn["config"] == {"domain": "d"} and "invitation_link" not in conn
    call = c.calls.get_call(UID)["data"]
    assert "new_field" not in call and "unexpected_field" not in json.dumps(call)
    assert call.get("vcon", {}).keys() <= {"recording_url", "recording_url_expires_at"}
    assert c.account.get_me()["data"] == {"id": UID, "role": "frontline_user"}
    c2, _, _ = make(h)
    assert "new_field" not in c2.connectors.get_connector("l", UID)["data"]


def test_file_token_store_round_trip_and_lock(tmp_path):
    path = tmp_path / "tokens.json"
    store = ic.FileTokenStore(str(path))
    assert store.get() is None
    store.set(ic.Tokens(access_token="A", refresh_token="R", expires_at=123.0))
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert store.get().refresh_token == "R"
    order = []

    def other():
        with store.lock():
            order.append("other")
    with store.lock():
        th = threading.Thread(target=other)
        th.start()
        th.join(0.2)
        order.append("first")
    th.join()
    assert order == ["first", "other"]
    store.set(None)
    assert store.get() is None


def test_client_renews_inside_the_store_lock():
    events = []

    class LockingStore(ic.MemoryTokenStore):
        def lock(self):
            class _L:
                def __enter__(self_inner):
                    events.append("lock")

                def __exit__(self_inner, *a):
                    events.append("unlock")
            return _L()

    def h(r):
        if r.url.path.endswith("/auth/login"):
            events.append("login")
            return login_ok(r)
        return httpx.Response(200, json={"data": {"id": UID, "role": "frontline_user"}})
    c, _, _ = make(h, token_store=LockingStore())
    c.account.get_me()
    assert events == ["lock", "login", "unlock"]

