"""Receive the After Call and First Alert webhooks: parse the event and spot exact re-deliveries.

The webhook sends every call at the location. Once signing is on for your platform, check each request
with :func:`intelligence_cloud.verify_webhook` on the raw body before parsing it; until then rely on an
unguessable HTTPS URL. Answer 2xx
within 2 seconds and do the work afterwards. Treat an event as a notification: read the call with
``client.intelligence.get_call(event.call.id)`` before you write it anywhere. The same call can arrive
again, and a later delivery can carry newer data: store by call id (``upsert_key``) and upsert, so the
later delivery replaces the earlier one. Event types you don't handle come back as
:class:`UnknownEvent`: answer 2xx and ignore them. See https://docs.intelligence.cloud/sdk/events
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Protocol, Tuple, Union

from . import _spec
from .errors import InvalidRequestError, PayloadTooLargeError, WebhookPayloadError

AFTER_CALL_EVENT_TYPE = "end_of_call_summary"
# An id that may go into an app link or a key: letters, digits, "-" and "_", at most 128.
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
MAX_EVENT_BYTES = 262_144  # 256 KB; answer 413 to anything larger


@dataclass
class AfterCallCall:
    id: str
    call_type: str
    duration_seconds: int
    call_date: Optional[date]  # None when the string is not YYYY-MM-DD (the schema gives no format)
    caller_name: Optional[str] = None
    caller_number: Optional[str] = None
    callee_name: Optional[str] = None
    callee_number: Optional[str] = None
    platform: Optional[str] = None


@dataclass
class AfterCallSummary:
    text: Optional[str] = None
    sentiment: Optional[str] = None
    key_points: List[str] = field(default_factory=list)
    action_items: List[str] = field(default_factory=list)


@dataclass
class AfterCallLocation:
    id: str
    company_id: Optional[str] = None
    connector_id: Optional[str] = None


@dataclass
class EventRecipient:
    """The person a personal webhook belongs to (``recipient`` in the body). A location webhook's events
    carry none."""

    user_id: str


@dataclass
class FirstAlertRule:
    """One rule that fired (``alert.rules`` in the body, highest priority first). ``matched`` lists the
    conditions that matched, for example ``Sentiment < -40``; it is empty in a restricted body."""

    id: Optional[str] = None
    name: Optional[str] = None
    priority: Optional[str] = None  # critical, high, medium or low
    matched: List[str] = field(default_factory=list)


CONTENT_FULL = "full"
CONTENT_RESTRICTED = "restricted"


def _content(body: Mapping[str, Any]) -> str:
    """The body's ``content`` marker: ``restricted`` when the company's email content policy is restricted
    (personal webhooks only), ``full`` when absent. A value this SDK does not know is passed on as is."""
    v = body.get("content")
    return v if isinstance(v, str) and v else CONTENT_FULL


def _recipient(body: Mapping[str, Any]) -> Optional[EventRecipient]:
    r = body.get("recipient")
    uid = r.get("user_id") if isinstance(r, Mapping) else None
    return EventRecipient(user_id=uid) if isinstance(uid, str) and ID_RE.fullmatch(uid) else None


@dataclass
class AfterCallEvent:
    """An ``end_of_call_summary`` event. Fetch full detail with ``client.intelligence.get_call(event.call.id)``."""

    version: str
    type: str
    is_test: bool
    location_id: str
    timestamp: Optional[datetime]  # None when the string is not an RFC 3339 date-time
    call: AfterCallCall
    location: AfterCallLocation
    summary: Optional[AfterCallSummary] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    # A personal webhook's events name their person; a location webhook's carry none.
    recipient: Optional[EventRecipient] = None
    # "restricted" for a personal webhook of a company whose email content policy is restricted: no names,
    # numbers or summary. "full" otherwise.
    content: str = CONTENT_FULL

    @property
    def restricted(self) -> bool:
        """True when the body is the restricted form (``content == "restricted"``)."""
        return self.content == CONTENT_RESTRICTED


@dataclass
class UnknownEvent:
    """A delivery whose ``type`` this SDK version does not handle. Answer 2xx and ignore it."""

    type: Optional[str]
    version: Optional[str]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)


def _is_type(v: Any, typ: Any) -> bool:
    """JSON types as every SDK reads them: an integer is a whole-number JSON number (12 or 12.0, never
    true/false); a string, boolean, object or array is exactly that."""
    if typ is int:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and float(v).is_integer()
    if typ is bool:
        return isinstance(v, bool)
    return isinstance(v, typ)


def _req(d: Mapping[str, Any], key: str, typ: Any, where: str) -> Any:
    """A field the published schema marks required: refused when missing or of the wrong JSON type."""
    if key not in d:
        raise WebhookPayloadError(f"{where}.{key} is missing")
    v = d[key]
    if not _is_type(v, typ):
        raise WebhookPayloadError(f"{where}.{key} has the wrong type")
    return int(v) if typ is int else v


def _opt(d: Mapping[str, Any], key: str, typ: Any = str) -> Any:
    """A field the schema does not mark required: None when absent or of the wrong JSON type."""
    v = d.get(key)
    return v if v is not None and _is_type(v, typ) else None


def _str_list(d: Mapping[str, Any], key: str) -> List[str]:
    v = d.get(key)
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _ts(value: str, where: str) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, AttributeError):
        try:
            return datetime.fromisoformat(_spec.format_datetime(value, where).replace("Z", "+00:00"))
        except Exception:
            return None


def parse_after_call_event(body: Union[bytes, str, Mapping[str, Any]],
                           max_bytes: int = MAX_EVENT_BYTES) -> Union[AfterCallEvent, UnknownEvent]:
    """Parse and check an After Call webhook body. Fields outside the published schema are dropped.

    The same rule in every SDK: the event is refused exactly when a field the published schema marks
    required (version, type, is_test, location_id, timestamp, call, location; call.id, call.call_type,
    call.duration_seconds, call.call_date) is missing or has the wrong JSON type. Other fields may be
    absent, and are None when they have the wrong type. A personal webhook's event also carries
    ``recipient`` (its person) and, for a company whose email content policy is restricted,
    ``content == "restricted"`` (no names, numbers or summary). A ``type`` other than "end_of_call_summary" is
    an :class:`UnknownEvent`. ``call_date`` and ``timestamp`` are None when their text is not a date.

    Returns :class:`AfterCallEvent`, or :class:`UnknownEvent` for any other event type (answer 2xx and
    ignore it). Raises :class:`PayloadTooLargeError` (answer 413) for a body over ``max_bytes`` and
    :class:`WebhookPayloadError` (answer 400) for a body that is not JSON or a malformed After Call event.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")
    if isinstance(body, (bytes, bytearray)):
        if max_bytes and len(body) > max_bytes:
            raise PayloadTooLargeError(f"body is larger than {max_bytes} bytes")
        try:
            body = loads_ijson(bytes(body))
        except WebhookPayloadError:
            raise
        except (ValueError, UnicodeDecodeError):
            raise WebhookPayloadError("body is not JSON") from None
    if not isinstance(body, Mapping):
        raise WebhookPayloadError("body is not a JSON object")
    check_depth(body)
    if body.get("type") != AFTER_CALL_EVENT_TYPE:
        typ, ver = body.get("type"), body.get("version")
        return UnknownEvent(type=typ if isinstance(typ, str) else None,
                            version=ver if isinstance(ver, str) else None, raw=dict(body))
    data = _spec.project(dict(body), _spec.schema_by_name("AfterCallSummaryEvent"))
    version = _req(data, "version", str, "event")
    is_test = _req(data, "is_test", bool, "event")
    location_id = _plain_req(_req(data, "location_id", str, "event"), "location_id")
    stamp = _req(data, "timestamp", str, "event")
    call = _req(data, "call", dict, "event")
    loc = _req(data, "location", dict, "event")
    call_id = _plain_req(_req(call, "id", str, "call"), "call.id")
    call_type = _req(call, "call_type", str, "call")
    duration = _req(call, "duration_seconds", int, "call")
    call_date_text = _req(call, "call_date", str, "call")
    try:
        call_date: Optional[date] = date.fromisoformat(call_date_text) if len(call_date_text) == 10 else None
    except ValueError:
        call_date = None
    summary = data.get("summary")
    return AfterCallEvent(
        version=version,
        type=data["type"],
        is_test=is_test,
        location_id=location_id,
        timestamp=_ts(stamp, "timestamp"),
        call=AfterCallCall(
            id=call_id, call_type=call_type, duration_seconds=duration, call_date=call_date,
            caller_name=_opt(call, "caller_name"), caller_number=_opt(call, "caller_number"),
            callee_name=_opt(call, "callee_name"), callee_number=_opt(call, "callee_number"),
            platform=_opt(call, "platform"),
        ),
        location=AfterCallLocation(id=_opt(loc, "id") or location_id, company_id=_opt(loc, "company_id"),
                                   connector_id=_opt(loc, "connector_id")),
        summary=AfterCallSummary(
            text=_opt(summary, "text"), sentiment=_opt(summary, "sentiment"),
            key_points=_str_list(summary, "key_points"), action_items=_str_list(summary, "action_items"),
        ) if isinstance(summary, dict) else None,
        raw=data,
        recipient=_recipient(data),
        content=_content(data),
    )


@dataclass(repr=False)
class FirstAlertEvent:
    """A First Alert delivery. Take the alert id, answer 2xx, then read the alert with
    ``client.conversations.alert(event.alert_id)``. Printing it shows only the alert id and time.

    **The First Alert payload is not final.** The published schema is an open object (alert id, rule,
    location, call, time). The parser needs only an alert id: letters, digits, "-" and "_" (at most
    128) under ``alert_id``, else ``alert.id``, else ``id``; the first of these present decides. Rule, location, call and time are read from the shapes seen today
    (``rule_name``/``rule.name``/``rule``/``alert_name``, ``location_id``/``location.id``,
    ``call_id``/``call.id``, ``timestamp``/``fired_at``/``created_at``) and are None when absent. ``raw`` is
    the whole payload as received, for anything the parser does not read yet.

    The event body (``type`` ``first_alert_triggered``) also carries every rule that fired, highest
    priority first (``rules``; ``rule`` is the first one's name), the person a personal webhook belongs
    to (``recipient``; None on a location webhook) and the ``content`` marker: ``restricted`` for a
    personal webhook of a company whose email content policy is restricted (no names, numbers, matched
    conditions, sentiment, summary, keywords or topics), else ``full``. An older body without them reads
    as no rules, no recipient and ``full``."""

    alert_id: str
    rule: Optional[str] = None
    location_id: Optional[str] = None
    call_id: Optional[str] = None
    timestamp: Optional[datetime] = None
    is_test: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)
    rules: List[FirstAlertRule] = field(default_factory=list, repr=False)
    recipient: Optional[EventRecipient] = field(default=None, repr=False)
    content: str = field(default=CONTENT_FULL, repr=False)

    @property
    def restricted(self) -> bool:
        """True when the body is the restricted form (``content == "restricted"``)."""
        return self.content == CONTENT_RESTRICTED

    def __repr__(self) -> str:
        when = self.timestamp.isoformat() if self.timestamp else None
        return f"FirstAlertEvent(alert_id={self.alert_id!r}, timestamp={when!r})"

    __str__ = __repr__


def _first_str(*values: Any) -> Optional[str]:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _rules(alert: Mapping[str, Any]) -> List[FirstAlertRule]:
    """``alert.rules`` in the order sent (highest priority first). Entries that are not objects are
    skipped; a field of the wrong type, or an empty string, reads as None; ``matched`` keeps its strings."""
    rules = alert.get("rules")
    if not isinstance(rules, list):
        return []
    return [FirstAlertRule(id=_first_str(r.get("id")), name=_first_str(r.get("name")),
                           priority=_first_str(r.get("priority")), matched=_str_list(r, "matched"))
            for r in rules if isinstance(r, Mapping)]




# ---------------------------------------------------------------------- RFC 8785 canonical JSON


def _no_duplicates(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise WebhookPayloadError("body has a duplicate object key")
        out[k] = v
    return out


def _no_constant(name: str) -> Any:
    raise WebhookPayloadError(f"body has {name}, which is not JSON")


MAX_DEPTH = 64  # the same in every SDK: an event nested deeper is refused


def _check_text_depth(text: str) -> None:
    """Refuse JSON text nested deeper than MAX_DEPTH, scanning without recursion (so a hostile body
    cannot exhaust the stack). The top-level object or array is depth 1."""
    depth, in_string, escaped = 0, False, False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise WebhookPayloadError(f"body is nested deeper than {MAX_DEPTH} levels")
        elif ch in "]}":
            depth -= 1


def check_depth(value: Any) -> None:
    """Refuse a parsed value nested deeper than MAX_DEPTH, without recursion."""
    stack = [(value, 1)]
    while stack:
        v, d = stack.pop()
        if isinstance(v, (Mapping, list, tuple)):
            if d > MAX_DEPTH:
                raise WebhookPayloadError(f"body is nested deeper than {MAX_DEPTH} levels")
            children = v.values() if isinstance(v, Mapping) else v
            stack.extend((c, d + 1) for c in children if isinstance(c, (Mapping, list, tuple)))


def loads_ijson(raw: Union[bytes, str]) -> Any:
    """Parse a delivery body as I-JSON: UTF-8 (a leading byte-order mark is ignored), no duplicate object
    keys, no NaN or Infinity, nested at most 64 levels. Lone surrogates are refused when the value is
    canonicalised."""
    text = raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray)) else raw.lstrip("\ufeff")
    _check_text_depth(text)
    return json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)


def es_number(x: float) -> str:
    """A finite double as ECMAScript's Number::toString writes it (RFC 8785 section 3.2.2.3)."""
    if x != x or x in (float("inf"), float("-inf")):
        raise WebhookPayloadError("NaN and Infinity are not JSON")
    if x == 0:
        return "0"
    if x < 0:
        return "-" + es_number(-x)
    # repr() gives the shortest digits that round-trip, as ECMAScript requires.
    mant, _, exp = repr(x).partition("e")
    int_part, _, frac = mant.partition(".")
    digits = (int_part + frac).lstrip("0")
    n = len(int_part.lstrip("0")) + (int(exp) if exp else 0)  # decimal point position
    if not int_part.lstrip("0"):  # 0.000123: leading zeros in the fraction move the point left
        n = (int(exp) if exp else 0) - (len(frac) - len(frac.lstrip("0")))
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + "0" * (-n) + digits
    e = n - 1
    sign = "+" if e >= 0 else "-"
    return (digits if k == 1 else digits[0] + "." + digits[1:]) + "e" + sign + str(abs(e))


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _es_string(value: str) -> str:
    out = ['"']
    for ch in value:
        o = ord(ch)
        if 0xD800 <= o <= 0xDFFF:
            raise WebhookPayloadError("body has a lone surrogate, which is not I-JSON")
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif o < 0x20:
            out.append("\\u%04x" % o)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _utf16_key(k: str) -> bytes:
    return k.encode("utf-16-be", "surrogatepass")


def _canonical(value: Any, out: List[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, str):
        out.append(_es_string(value))
    elif isinstance(value, int):
        try:
            out.append(es_number(float(value)))  # every number is a double: beyond 2^53 precision is lost
        except OverflowError:
            raise WebhookPayloadError("body has a number too large for a double") from None
    elif isinstance(value, float):
        out.append(es_number(value))
    elif isinstance(value, Mapping):
        for k in value:
            if not isinstance(k, str):
                raise WebhookPayloadError("object keys must be strings")
        out.append("{")
        for i, k in enumerate(sorted(value, key=_utf16_key)):
            if i:
                out.append(",")
            out.append(_es_string(k))
            out.append(":")
            _canonical(value[k], out)
        out.append("}")
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for i, v in enumerate(value):
            if i:
                out.append(",")
            _canonical(v, out)
        out.append("]")
    else:
        raise WebhookPayloadError(f"{type(value).__name__} is not a JSON value")


def canonical_json(value: Any) -> bytes:
    """The RFC 8785 (JSON Canonicalization Scheme) form of a parsed JSON value, UTF-8 encoded: keys sorted
    by UTF-16 code units, numbers as ECMAScript doubles, only the mandatory string escapes, no whitespace.
    Lone surrogates, NaN and Infinity raise WebhookPayloadError."""
    out: List[str] = []
    _canonical(value, out)
    return "".join(out).encode("utf-8")


def _plain_req(value: str, where: str) -> str:
    """An id used as a key (call.id, location_id): the plain-id rule, whole value, nothing trimmed."""
    if not ID_RE.fullmatch(value):
        raise WebhookPayloadError(f"{where} is not a plain id (letters, digits, '-' and '_', at most 128)")
    return value


def _plain_id(value: Optional[str]) -> Optional[str]:
    return value if value is not None and ID_RE.fullmatch(value) else None


def _load(body: Union[bytes, str, Mapping[str, Any]], max_bytes: int) -> Mapping[str, Any]:
    if isinstance(body, str):
        body = body.encode("utf-8")
    if isinstance(body, (bytes, bytearray)):
        if max_bytes and len(body) > max_bytes:
            raise PayloadTooLargeError(f"body is larger than {max_bytes} bytes")
        try:
            body = loads_ijson(bytes(body))
        except WebhookPayloadError:
            raise
        except (ValueError, UnicodeDecodeError):
            raise WebhookPayloadError("body is not JSON") from None
    if not isinstance(body, Mapping):
        raise WebhookPayloadError("body is not a JSON object")
    check_depth(body)
    return body


def parse_first_alert_event(body: Union[bytes, str, Mapping[str, Any]],
                            max_bytes: int = MAX_EVENT_BYTES) -> FirstAlertEvent:
    """Parse a First Alert webhook body into a :class:`FirstAlertEvent`.

    Raises :class:`PayloadTooLargeError` (answer 413) above ``max_bytes`` and
    :class:`WebhookPayloadError` (answer 400) for a body that is not JSON or carries no alert id."""
    data = _load(body, max_bytes)

    def sub(key: str) -> Mapping[str, Any]:
        v = data.get(key)
        return v if isinstance(v, Mapping) else {}

    alert, rule, call, loc = sub("alert"), sub("rule"), sub("call"), sub("location")
    # The first place that has an id decides: a top-level alert_id that is not a string is refused rather
    # than passed over for a nested one.
    if "alert_id" in data:
        raw_id = data.get("alert_id")
    elif "id" in alert:
        raw_id = alert.get("id")
    else:
        raw_id = data.get("id")
    alert_id = raw_id if isinstance(raw_id, str) else None  # nothing trimmed
    if not alert_id or not ID_RE.fullmatch(alert_id):
        raise WebhookPayloadError("event has no valid alert id (letters, digits, '-' and '_', at most 128)")
    stamp = _first_str(data.get("timestamp"), data.get("fired_at"), data.get("created_at"), alert.get("created_at"))
    try:
        when = _ts(stamp, "timestamp") if stamp else None
    except WebhookPayloadError:
        when = None
    return FirstAlertEvent(
        alert_id=alert_id,
        rule=_first_str(data.get("rule_name"), rule.get("name"), data.get("rule") if isinstance(data.get("rule"), str) else None,
                        data.get("alert_name"), alert.get("rule_name"), alert.get("name")),
        location_id=_plain_id(_first_str(data.get("location_id"), loc.get("id"), alert.get("location_id"))),
        call_id=_plain_id(_first_str(data.get("call_id"), call.get("id"), alert.get("call_id"))),
        timestamp=when,
        is_test=data.get("is_test") is True,
        raw=dict(data),
        rules=_rules(alert),
        recipient=_recipient(data),
        content=_content(data),
    )


class DedupStore(Protocol):
    """Remembers delivery keys. ``has`` only checks; ``add`` records (after your durable write)."""

    def has(self, key: str) -> bool: ...

    def add(self, key: str) -> None: ...


class MemoryDedupStore:
    """In-memory LRU of the most recent keys (process-local)."""

    def __init__(self, max_size: int = 10_000):
        self.max_size = max_size
        self._keys: "OrderedDict[str, None]" = OrderedDict()
        self._lock = threading.Lock()

    def has(self, key: str) -> bool:
        with self._lock:
            if key in self._keys:
                self._keys.move_to_end(key)
                return True
            return False

    def add(self, key: str) -> None:
        with self._lock:
            self._keys[key] = None
            self._keys.move_to_end(key)
            if len(self._keys) > self.max_size:
                self._keys.popitem(last=False)


def _canonical_hash(body: Any) -> str:
    """SHA-256 (hex) of the RFC 8785 canonical form of ``body``."""
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _as_event(item: Any) -> Any:
    """An AfterCallEvent, FirstAlertEvent or UnknownEvent from an event, a parsed body or raw bytes."""
    if isinstance(item, (AfterCallEvent, FirstAlertEvent, UnknownEvent)):
        return item
    body = _load(item, MAX_EVENT_BYTES)
    ev = parse_after_call_event(body)
    if isinstance(ev, UnknownEvent):
        if "alert_id" in body or isinstance(body.get("alert"), Mapping):
            return parse_first_alert_event(body)  # a First Alert body: an invalid id is refused, not "unknown"
        try:
            return parse_first_alert_event(body)
        except WebhookPayloadError:
            return ev
    return ev


def upsert_key(event: Union[AfterCallEvent, FirstAlertEvent, bytes, str, Mapping[str, Any]]) -> str:
    """The key to store a delivery under: the call id for an After Call event, the alert id for a First
    Alert event. Store by it and upsert: a later delivery for the same call replaces the earlier one."""
    ev = _as_event(event)
    if isinstance(ev, AfterCallEvent):
        return ev.call.id
    if isinstance(ev, FirstAlertEvent):
        return ev.alert_id
    raise WebhookPayloadError("not an After Call or First Alert event")


def _event_time(value: Any) -> Optional[datetime]:
    """The event's own ``timestamp`` (as the schema defines it), from an event, a parsed body, raw bytes,
    a datetime or an RFC 3339 string; None when there is none."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else None
    if isinstance(value, (AfterCallEvent, FirstAlertEvent)):
        return value.timestamp
    if isinstance(value, str) and not value.lstrip("\ufeff \t\r\n").startswith("{"):
        return _ts(value, "timestamp") if value.strip() else None
    try:
        ev = _as_event(value)
    except WebhookPayloadError:
        return None
    return ev.timestamp if isinstance(ev, (AfterCallEvent, FirstAlertEvent)) else None


def is_older(event: Any, stored: Any) -> bool:
    """True when ``event`` is older than what you stored for the same key (``stored``: the stored event, its
    body, or its timestamp). Compares the events' own ``timestamp`` fields; False when either has none,
    and False when they are equal (the later arrival wins)."""
    new, old = _event_time(event), _event_time(stored)
    return new is not None and old is not None and new < old


def delivery_key(event: Any) -> str:
    """The identity of one exact delivery: event type, location, call (or alert) id, and a SHA-256 of the
    canonical JSON body. A re-delivery of the same content has the same key; a later delivery with
    newer data does not."""
    if isinstance(event, str) and not event.lstrip("\ufeff \t\r\n").startswith("{"):
        raise InvalidRequestError("seen(event) and remember(event) take the event, its parsed body or the "
                                  "raw request body, not an id: an id alone cannot tell newer data apart")
    ev = _as_event(event)
    if isinstance(ev, AfterCallEvent):
        return f"{ev.type}:{ev.location_id}:{ev.call.id}:{_canonical_hash(ev.raw)}"
    if isinstance(ev, FirstAlertEvent):
        return f"first_alert:{ev.alert_id}:{_canonical_hash(ev.raw)}"
    prefix = ev.type if isinstance(ev.type, str) else "unknown"  # the same literal in every SDK
    return f"{prefix}:{_canonical_hash(ev.raw)}"


class Deduplicator:
    """Recognises an exact re-delivery, and never hides newer data or loses an event.

    Check, store, then remember::

        if dedup.seen(event):                      # an exact re-delivery you already stored
            return 204
        store.upsert(upsert_key(event), event)     # your durable write, keyed on the call id
        dedup.remember(event)                      # only after the write succeeded
        return 204                                 # on a storage failure answer 5xx and do not remember

    ``seen`` only checks; it records nothing, so a delivery whose storage failed is processed again
    when the sender retries. A delivery's identity is its event type, location and call (or alert) id
    **and** its content: the SHA-256 of the RFC 8785 canonical JSON (:func:`canonical_json`) of the event
    as the SDK reads it (the payload carries no per-delivery version). A later delivery for the same call with changed content is not seen: upsert it.

    Takes an event object, a parsed body or the raw request bytes; a string that is not JSON is
    refused (InvalidRequestError), because an id alone cannot tell newer data apart. The same names in
    every SDK: ``seen``/``remember`` (Python), ``seen``/``remember`` (PHP, TypeScript).

    The default store is in memory, per process: with more than one worker or process pass a shared
    ``store`` with ``has(key)`` and ``add(key)``, for example a cache key with an expiry.
    """

    def __init__(self, max_size: int = 10_000, store: Optional[DedupStore] = None):
        self.store = store or MemoryDedupStore(max_size)

    def seen(self, event: Union[AfterCallEvent, FirstAlertEvent, bytes, str, Mapping[str, Any]]) -> bool:
        """True when this exact delivery was remembered before. Records nothing."""
        return bool(self.store.has(delivery_key(_present(event))))

    def remember(self, event: Union[AfterCallEvent, FirstAlertEvent, bytes, str, Mapping[str, Any]]) -> None:
        """Record this delivery. Call it after your durable write succeeded."""
        self.store.add(delivery_key(_present(event)))

    @staticmethod
    def upsert_key(event: Union[AfterCallEvent, FirstAlertEvent, bytes, str, Mapping[str, Any]]) -> str:
        """The call id (After Call) or alert id (First Alert) to store the delivery under."""
        return upsert_key(event)


def _present(event: Any) -> Any:
    if event is None or event == "" or event == b"":
        raise InvalidRequestError("an event is required")
    return event
