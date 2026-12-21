"""Standard Webhooks signature verification (verify_webhook) and the testing module's sign_webhook.

The shared vectors (fixtures/webhook_signature_vectors.json, the same in every SDK) hold the Standard
Webhooks specification example and the cases of the platform's signing library (whsign, IDB-3481).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

import intelligence_cloud as ic
from intelligence_cloud import signatures
from intelligence_cloud.testing import sign_webhook

# The same file in every SDK (the TypeScript SDK wrote it; IC_SHARED_VECTORS_DIR checks the copies match).
FIX = json.loads((Path(__file__).resolve().parent / "fixtures" / "webhook_signature_vectors.json")
                 .read_text(encoding="utf-8"))

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
MSG = "msg_p5jXN8AQM9LWM0D4loKWxJek"
TS = 1614265330
BODY = b'{"test": 2432232314}'
SIG = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
OTHER = "whsec_" + base64.b64encode(bytes(range(32))).decode()


def headers(msg=MSG, ts=str(TS), sig=SIG):
    return {"webhook-id": msg, "webhook-timestamp": ts, "webhook-signature": sig}


def independent_sign(secret: str, msg: str, ts: int, body: bytes) -> str:
    key = base64.b64decode(secret[len("whsec_"):])
    return "v1," + base64.b64encode(hmac.new(key, f"{msg}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()


# ---------------------------------------------------------------------- the shared vectors


def test_the_fixture_holds_the_published_example():
    """The specification's example, checked with an HMAC written here, not the SDK's."""
    assert independent_sign(SECRET, MSG, TS, BODY) == SIG
    first = FIX[0]
    assert first["secrets"] == [SECRET] and first["headers"]["webhook-signature"] == SIG
    assert first["body"].encode() == BODY and "error" not in first
    assert {v.get("error") for v in FIX} == {None, "invalid_secret", "missing_headers", "invalid_timestamp",
                                             "timestamp_too_old", "timestamp_too_new", "no_matching_signature"}


@pytest.mark.parametrize("v", FIX, ids=lambda v: v["name"])
def test_signature_vectors(v):
    kwargs = {"now": v["now"]}
    if v.get("tolerance_seconds") is not None:
        kwargs["tolerance"] = v["tolerance_seconds"]
    secret = v["secrets"][0] if len(v["secrets"]) == 1 else v["secrets"]
    expected_id = next((val for k, val in v["headers"].items() if k.lower() == "webhook-id"), None)
    for body in (v["body"].encode("utf-8"), v["body"]):
        if "error" not in v:
            assert ic.verify_webhook(body, v["headers"], secret, **kwargs) == expected_id
        elif v["error"] == "invalid_secret":      # your configuration, not the request: InvalidRequestError
            with pytest.raises(ic.InvalidRequestError) as e:
                ic.verify_webhook(body, v["headers"], secret, **kwargs)
            assert not isinstance(e.value, ic.WebhookSignatureError)
            for s in v["secrets"]:
                tail = s.strip().removeprefix("whsec_")
                if tail:
                    assert tail not in str(e.value)
        else:
            with pytest.raises(ic.WebhookSignatureError) as e:
                ic.verify_webhook(body, v["headers"], secret, **kwargs)
            assert e.value.reason == v["error"]


@pytest.mark.parametrize("bad", ["", "   ", "whsec_", "whsec_not*base64!", "whsec_ab-_ab-_", "whsec_abc", "whsec_YQ"])
def test_invalid_secret_is_a_configuration_error_that_never_shows_the_secret(bad):
    with pytest.raises(ic.InvalidRequestError) as e:
        ic.verify_webhook(BODY, headers(), bad, now=TS)
    tail = bad.strip().removeprefix("whsec_")
    if tail:
        assert tail not in str(e.value)
    assert not isinstance(e.value, ic.WebhookSignatureError)


def test_cases_beyond_the_shared_vectors():
    with pytest.raises(ic.WebhookSignatureError) as e:          # whsign parses into int64: wider is not a time
        ic.verify_webhook(BODY, headers(ts="99999999999999999999"), SECRET, now=TS)
    assert e.value.reason == "invalid_timestamp"
    with pytest.raises(ic.WebhookSignatureError) as e:          # re-serialised JSON is a different body
        ic.verify_webhook(b'{"test":2432232314}', headers(), SECRET, now=TS)
    assert e.value.reason == "no_matching_signature"
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, headers(ts=str(TS + 1)), SECRET, now=TS)
    assert e.value.reason == "no_matching_signature"


# ---------------------------------------------------------------------- the cases named in IDB-3484


def test_published_example_returns_the_webhook_id():
    assert ic.verify_webhook(BODY, headers(), SECRET, now=TS) == MSG


def test_tampered_body_wrong_secret_and_wrong_id_are_refused():
    for body, secret, hdrs in ((b'{"test": 2432232315}', SECRET, headers()),
                               (BODY, OTHER, headers()),
                               (BODY, SECRET, headers(msg="msg_other"))):
        with pytest.raises(ic.WebhookSignatureError) as e:
            ic.verify_webhook(body, hdrs, secret, now=TS)
        assert e.value.reason == "no_matching_signature"


def test_old_and_future_timestamps_use_a_five_minute_default():
    assert signatures.DEFAULT_TOLERANCE == 300
    ic.verify_webhook(BODY, headers(), SECRET, now=TS + 300)
    ic.verify_webhook(BODY, headers(), SECRET, now=TS - 300)
    with pytest.raises(ic.WebhookSignatureError) as old:
        ic.verify_webhook(BODY, headers(), SECRET, now=TS + 301)
    with pytest.raises(ic.WebhookSignatureError) as new:
        ic.verify_webhook(BODY, headers(), SECRET, now=TS - 301)
    assert (old.value.reason, new.value.reason) == ("timestamp_too_old", "timestamp_too_new")


def test_tolerance_is_configurable():
    ic.verify_webhook(BODY, headers(), SECRET, now=TS + 3600, tolerance=7200)
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, headers(), SECRET, now=TS + 61, tolerance=60)
    assert e.value.reason == "timestamp_too_old"
    ic.verify_webhook(BODY, headers(), SECRET, now=TS + 90, tolerance=timedelta(minutes=2))
    ic.verify_webhook(BODY, headers(), SECRET, now=TS + 1, tolerance=1)


@pytest.mark.parametrize("bad", [0, 0.5, 0.999, -1, True, "300", None, float("nan"), float("inf"), timedelta(0),
                                 timedelta(milliseconds=500)])
def test_tolerance_under_one_second_is_a_configuration_error(bad):
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), SECRET, now=TS, tolerance=bad)


def test_two_signatures_where_only_the_second_matches():
    rotated = f"{independent_sign(OTHER, MSG, TS, BODY)} {SIG}"
    assert ic.verify_webhook(BODY, headers(sig=rotated), SECRET, now=TS) == MSG
    assert ic.verify_webhook(BODY, headers(sig=rotated), OTHER, now=TS) == MSG


def test_receiver_may_hold_several_secrets():
    assert ic.verify_webhook(BODY, headers(), [OTHER, SECRET], now=TS) == MSG
    assert ic.verify_webhook(BODY, headers(), (SECRET,), now=TS) == MSG
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), [], now=TS)
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), [SECRET, 42], now=TS)


@pytest.mark.parametrize("missing", ["webhook-id", "webhook-timestamp", "webhook-signature"])
def test_missing_headers(missing):
    hdrs = headers()
    del hdrs[missing]
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, hdrs, SECRET, now=TS)
    assert e.value.reason == "missing_headers"
    with pytest.raises(ic.WebhookSignatureError):
        ic.verify_webhook(BODY, None, SECRET, now=TS)


# ---------------------------------------------------------------------- inputs a web framework hands over


def test_header_containers_from_web_frameworks():
    assert ic.verify_webhook(BODY, httpx.Headers(headers()), SECRET, now=TS) == MSG
    multi = {k.upper(): [v] for k, v in headers().items()}           # e.g. a dict of lists (Go-style)
    assert ic.verify_webhook(BODY, multi, SECRET, now=TS) == MSG
    assert ic.verify_webhook(BODY, list(headers().items()), SECRET, now=TS) == MSG   # WSGI-style pairs

    class EnvironLike:                                                # Werkzeug/Starlette: items() only
        def __init__(self, d):
            self._d = d

        def items(self):
            return self._d.items()

    assert ic.verify_webhook(BODY, EnvironLike(headers()), SECRET, now=TS) == MSG


def test_raw_asgi_headers_with_bytes_names():
    """An ASGI scope's headers are (bytes, bytes) pairs: names in bytes are read like str ones."""
    raw = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers().items()]
    assert ic.verify_webhook(BODY, raw, SECRET, now=TS) == MSG
    tampered = [(k.encode(), v.encode()) for k, v in headers(sig=independent_sign(OTHER, MSG, TS, BODY)).items()]
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, tampered, SECRET, now=TS)
    assert e.value.reason == "no_matching_signature"


@pytest.mark.parametrize("ts", ["+" + str(TS), " +" + str(TS), "+0"])
def test_a_plus_signed_timestamp_is_invalid_as_on_the_platform(ts):
    """The platform's whsign.Verify takes digits only: '+1614265330' is invalid_timestamp, never a match."""
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, headers(ts=ts), SECRET, now=TS)
    assert e.value.reason == "invalid_timestamp"
    assert ic.verify_webhook(BODY, headers(ts="0" + str(TS)), SECRET, now=TS) == MSG   # leading zero: digits


def test_a_negative_timestamp_is_too_old_as_the_shared_vectors_say():
    """The shared vectors (the same in every SDK) read a '-' timestamp as a time long past."""
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(BODY, headers(ts="-" + str(TS)), SECRET, now=TS)
    assert e.value.reason == "timestamp_too_old"


def test_body_must_be_the_raw_bytes():
    assert ic.verify_webhook(bytearray(BODY), headers(), SECRET, now=TS) == MSG
    assert ic.verify_webhook(memoryview(BODY), headers(), SECRET, now=TS) == MSG
    for parsed in ({"test": 2432232314}, None, 5):
        with pytest.raises(ic.InvalidRequestError) as e:
            ic.verify_webhook(parsed, headers(), SECRET, now=TS)
        assert "raw" in str(e.value)


def test_clock_defaults_to_now_and_accepts_an_aware_datetime(monkeypatch):
    monkeypatch.setattr(signatures.time, "time", lambda: TS + 10.9)
    assert ic.verify_webhook(BODY, headers(), SECRET) == MSG
    assert ic.verify_webhook(BODY, headers(), SECRET, now=datetime.fromtimestamp(TS, timezone.utc)) == MSG
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), SECRET, now=datetime.fromtimestamp(TS))   # naive: no zone
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), SECRET, now="1614265330")


def test_signatures_are_compared_in_constant_time(monkeypatch):
    calls = []
    real = signatures.hmac.compare_digest

    def spy(a, b):
        calls.append((len(a), len(b)))
        return real(a, b)

    monkeypatch.setattr(signatures.hmac, "compare_digest", spy)
    ic.verify_webhook(BODY, headers(sig="v1,AAAA " + SIG), SECRET, now=TS)
    assert calls and all(a == 32 for a, _ in calls)


def test_the_error_is_typed_and_shows_no_secret_or_signature():
    with pytest.raises(ic.WebhookSignatureError) as e:
        ic.verify_webhook(b"{}", headers(), SECRET, now=TS)
    err = e.value
    assert isinstance(err, ic.IntelligenceCloudError) and not isinstance(err, ic.WebhookPayloadError)
    assert "401" in str(err)
    for leak in (SECRET, SECRET[6:], SIG, SIG[3:], "{}"):
        assert leak not in str(err) and leak not in repr(err)


def test_no_deprecation_or_other_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ic.verify_webhook(BODY, headers(), SECRET, now=TS)


# ---------------------------------------------------------------------- sign_webhook (testing module)


def test_sign_webhook_reproduces_the_published_example():
    out = sign_webhook(BODY, SECRET, webhook_id=MSG, timestamp=TS)
    assert out == {"webhook-id": MSG, "webhook-timestamp": str(TS), "webhook-signature": SIG}


def test_sign_webhook_signs_with_each_secret_in_order_and_round_trips():
    out = sign_webhook(BODY, [OTHER, SECRET], webhook_id=MSG, timestamp=TS)
    assert out["webhook-signature"] == f"{independent_sign(OTHER, MSG, TS, BODY)} {SIG}"
    assert ic.verify_webhook(BODY, out, SECRET, now=TS) == MSG
    fresh = sign_webhook('{"a": "ü"}', SECRET)
    assert fresh["webhook-id"].startswith("msg_") and len(fresh["webhook-id"]) > 10
    assert ic.verify_webhook('{"a": "ü"}'.encode(), fresh, SECRET) == fresh["webhook-id"]


def test_sign_webhook_refuses_bad_input():
    with pytest.raises(ic.InvalidRequestError):
        sign_webhook(BODY, "whsec_not*base64!")
    with pytest.raises(ic.InvalidRequestError):
        sign_webhook({"parsed": True}, SECRET)
    with pytest.raises(ic.InvalidRequestError):
        sign_webhook(BODY, SECRET, webhook_id="  ")


def test_less_common_inputs():
    raw_pairs = [(k.encode(), v.encode()) for k, v in headers().items()]          # ASGI scope headers: bytes
    assert ic.verify_webhook(BODY, [(k.decode(), v) for k, v in raw_pairs], SECRET, now=TS) == MSG
    assert ic.verify_webhook(BODY, raw_pairs, SECRET, now=TS) == MSG               # bytes names are read too
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, 42, SECRET, now=TS)
    with pytest.raises(ic.InvalidRequestError):
        ic.verify_webhook(BODY, headers(), SECRET.encode(), now=TS)              # bytes: not a whsec_ string
    with pytest.raises(ic.WebhookSignatureError) as e:                             # base64 with bad padding
        ic.verify_webhook(BODY, headers(sig="v1,abc"), SECRET, now=TS)
    assert e.value.reason == "no_matching_signature"
    with pytest.raises(ic.InvalidRequestError):
        sign_webhook(BODY, SECRET, timestamp=1.5)
