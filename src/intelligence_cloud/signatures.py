"""Check the Standard Webhooks signature on a webhook request: no network, no client needed.

Every webhook Intelligence Cloud signs carries three headers:

- ``webhook-id``: the event's id. It is the same on every retry and resend of one event: drop repeats by it.
- ``webhook-timestamp``: when this attempt was signed, in Unix seconds.
- ``webhook-signature``: one or more ``v1,<base64>`` values separated by spaces. During the 24 hours after
  a secret is replaced there are two, one per secret.

Each signature is ``base64(HMAC-SHA256(key, "<webhook-id>.<webhook-timestamp>.<raw body>"))``, where the
key is the base64 decode of the part of the ``whsec_...`` secret after ``whsec_``. This is the public
Standard Webhooks scheme (https://www.standardwebhooks.com/), so a receiver can also use any Standard
Webhooks library. See https://docs.intelligence.cloud/sdk/events
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import re
import time
from datetime import datetime, timedelta
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .errors import InvalidRequestError, WebhookSignatureError

HEADER_ID = "webhook-id"
HEADER_TIMESTAMP = "webhook-timestamp"
HEADER_SIGNATURE = "webhook-signature"
SECRET_PREFIX = "whsec_"
DEFAULT_TOLERANCE = 300  # seconds, in either direction
SIGNATURE_VERSION = "v1"

_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1
# Digits, as the platform's whsign.Verify reads them: a leading "+" is invalid. A leading "-" is kept so a
# negative time reads as too old, as the shared vectors (the same in every SDK) expect.
_TIMESTAMP = re.compile(r"-?[0-9]+")
_B64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")

Body = Union[bytes, bytearray, memoryview, str]
Secrets = Union[str, Sequence[str]]
Headers = Any  # a mapping (dict, httpx/Starlette/Werkzeug headers), or (name, value) pairs


def decode_secret(secret: str) -> bytes:
    """The HMAC key of a ``whsec_...`` secret (the ``whsec_`` prefix is optional). Raises
    InvalidRequestError, whose text never shows the secret, when it is empty or not standard base64."""
    if not isinstance(secret, str):
        raise InvalidRequestError("secret: a whsec_... signing secret (a string)")
    encoded = secret.strip().removeprefix(SECRET_PREFIX)
    key = b""
    if encoded and _B64.fullmatch(encoded):
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            key = b""
    if not key:
        raise InvalidRequestError("secret: not a signing secret (expected whsec_ followed by standard base64)")
    return key


def _keys(secret: Secrets) -> List[bytes]:
    if isinstance(secret, str):
        return [decode_secret(secret)]
    if isinstance(secret, (bytes, bytearray)) or not isinstance(secret, Sequence):
        raise InvalidRequestError("secret: a whsec_... signing secret, or a list of them")
    keys = [decode_secret(s) for s in secret]
    if not keys:
        raise InvalidRequestError("secret: give at least one signing secret")
    return keys


def _raw(body: Body, what: str = "body") -> bytes:
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    raise InvalidRequestError(f"{what}: the raw request body as bytes, exactly as received (not parsed JSON)")


def _pairs(headers: Headers) -> Iterable[Tuple[Any, Any]]:
    if headers is None:
        return ()
    if isinstance(headers, Mapping) or hasattr(headers, "items"):
        return headers.items()
    if isinstance(headers, (list, tuple)):
        return headers
    raise InvalidRequestError("headers: the request headers, as a mapping or (name, value) pairs")


def _header(headers: Headers, name: str) -> str:
    """The first non-blank value of a header, whatever the case of its name."""
    for key, value in _pairs(headers):
        if isinstance(key, (bytes, bytearray)):  # an ASGI scope's raw headers are (bytes, bytes) pairs
            key = bytes(key).decode("latin-1")
        if not isinstance(key, str) or key.lower() != name:
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for v in values:
            if isinstance(v, bytes):
                v = v.decode("latin-1")
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _tolerance(tolerance: Any) -> int:
    if isinstance(tolerance, timedelta):
        tolerance = tolerance.total_seconds()
    if (not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or not math.isfinite(tolerance)
            or tolerance < 1):
        raise InvalidRequestError("tolerance: a number of seconds, at least 1 (default 300)")
    return int(tolerance)


def _now(now: Any) -> int:
    if now is None:
        return math.floor(time.time())
    if isinstance(now, datetime):
        if now.tzinfo is None or now.utcoffset() is None:
            raise InvalidRequestError("now: a datetime with a time zone, or Unix seconds")
        return math.floor(now.timestamp())
    if isinstance(now, (int, float)) and not isinstance(now, bool) and math.isfinite(now):
        return math.floor(now)
    raise InvalidRequestError("now: Unix seconds or a datetime with a time zone")


def _v1_signatures(header: str) -> List[bytes]:
    """The decoded signatures of every ``v1,<base64>`` value; other versions and bad base64 are skipped."""
    out: List[bytes] = []
    for field in header.split():
        version, sep, encoded = field.partition(",")
        if not sep or version != SIGNATURE_VERSION or not _B64.fullmatch(encoded):
            continue
        try:
            out.append(base64.b64decode(encoded, validate=True))
        except (binascii.Error, ValueError):
            continue
    return out


def _mac(key: bytes, webhook_id: str, timestamp: int, body: bytes) -> bytes:
    return hmac.new(key, f"{webhook_id}.{timestamp}.".encode("utf-8") + body, hashlib.sha256).digest()


def verify_webhook(body: Body, headers: Headers, secret: Secrets, *, tolerance: Union[float, timedelta] = DEFAULT_TOLERANCE,
                   now: Optional[Union[float, datetime]] = None) -> str:
    """Check a webhook request's Standard Webhooks signature and return its ``webhook-id``.

    ``body`` is the raw request body, exactly as received (bytes; a str is encoded as UTF-8): never the
    parsed JSON. ``headers`` are the request headers (any case). ``secret`` is the webhook's ``whsec_...``
    signing secret, or a list of them (for example the old and the new one while you switch).
    ``tolerance`` is how far ``webhook-timestamp`` may be from ``now`` (your clock, Unix seconds or an
    aware datetime), in either direction: 300 seconds by default.

    Accepts the request when any ``v1`` signature in ``webhook-signature`` matches with any secret;
    signatures are compared in constant time. Raises :class:`WebhookSignatureError` (answer 401) when a
    header is missing, the timestamp is not whole seconds or is outside the tolerance, or no signature
    matches. Raises :class:`InvalidRequestError` for your own mistakes: a secret that is not ``whsec_`` +
    base64, no secret, a parsed body, or a tolerance under 1 second.

    Then drop the request if you have already processed its ``webhook-id``: every retry and resend of an
    event carries the same one.
    """
    raw = _raw(body)
    keys = _keys(secret)
    max_skew = _tolerance(tolerance)
    clock = _now(now)
    webhook_id = _header(headers, HEADER_ID)
    raw_ts = _header(headers, HEADER_TIMESTAMP)
    raw_sig = _header(headers, HEADER_SIGNATURE)
    if not webhook_id or not raw_ts or not raw_sig:
        raise WebhookSignatureError("missing_headers")
    if not _TIMESTAMP.fullmatch(raw_ts):
        raise WebhookSignatureError("invalid_timestamp")
    timestamp = int(raw_ts)
    if not _INT64_MIN <= timestamp <= _INT64_MAX:
        raise WebhookSignatureError("invalid_timestamp")
    if timestamp < clock - max_skew:
        raise WebhookSignatureError("timestamp_too_old")
    if timestamp > clock + max_skew:
        raise WebhookSignatureError("timestamp_too_new")
    candidates = _v1_signatures(raw_sig)
    matched = False
    for key in keys:
        expected = _mac(key, webhook_id, timestamp, raw)
        for candidate in candidates:
            # Every pair is compared, so the time taken does not depend on which signature matched.
            if hmac.compare_digest(expected, candidate):
                matched = True
    if not matched:
        raise WebhookSignatureError("no_matching_signature")
    return webhook_id


def sign(body: Body, secret: Secrets, *, webhook_id: str, timestamp: int) -> dict:
    """The three headers a webhook carries, signed with each secret in order. For tests and local tools:
    ``intelligence_cloud.testing.sign_webhook`` is the supported entry point."""
    raw = _raw(body)
    keys = _keys(secret)
    if not isinstance(webhook_id, str) or not webhook_id.strip():
        raise InvalidRequestError("webhook_id: a non-empty string")
    if not isinstance(timestamp, int) or isinstance(timestamp, bool):
        raise InvalidRequestError("timestamp: Unix seconds (an integer)")
    sigs = [SIGNATURE_VERSION + "," + base64.b64encode(_mac(k, webhook_id, timestamp, raw)).decode("ascii")
            for k in keys]
    return {HEADER_ID: webhook_id, HEADER_TIMESTAMP: str(timestamp), HEADER_SIGNATURE: " ".join(sigs)}
