"""Receive the After Call and First Alert webhooks: parse the event and spot exact re-deliveries.

The webhook sends every call at the location, unsigned. Use an unguessable HTTPS URL, answer 2xx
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
from typing import Any, Dict, List, Mapping, Optional, Protocol, Union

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
    call_date: date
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
class AfterCallEvent:
    """An ``end_of_call_summary`` event. Fetch full detail with ``client.intelligence.get_call(event.call.id)``."""

    version: str
    type: str
    is_test: bool
    location_id: str
    timestamp: datetime
    call: AfterCallCall
    location: AfterCallLocation
    summary: Optional[AfterCallSummary] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class UnknownEvent:
    """A delivery whose ``type`` this SDK version does not handle. Answer 2xx and ignore it."""

    type: Optional[str]
    version: Optional[str]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)


def _req(d: Mapping[str, Any], key: str, typ: Any, where: str) -> Any:
    if key not in d:
        raise WebhookPayloadError(f"{where}.{key} is missing")
    v = d[key]
    if typ is int and isinstance(v, bool):
        raise WebhookPayloadError(f"{where}.{key} has the wrong type")
    if not isinstance(v, typ):
        raise WebhookPayloadError(f"{where}.{key} has the wrong type")
    return v


def _ts(value: str, where: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, AttributeError):
        try:
            return datetime.fromisoformat(_spec.format_datetime(value, where).replace("Z", "+00:00"))
        except Exception:
            raise WebhookPayloadError(f"{where} is not an RFC 3339 timestamp") from None


def parse_after_call_event(body: Union[bytes, str, Mapping[str, Any]],
                           max_bytes: int = MAX_EVENT_BYTES) -> Union[AfterCallEvent, UnknownEvent]:
    """Parse and check an After Call webhook body. Fields outside the published schema are dropped.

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
            body = json.loads(bytes(body).decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            raise WebhookPayloadError("body is not JSON") from None
    if not isinstance(body, Mapping):
        raise WebhookPayloadError("body is not a JSON object")
    if body.get("type") != AFTER_CALL_EVENT_TYPE:
        typ, ver = body.get("type"), body.get("version")
        return UnknownEvent(type=typ if isinstance(typ, str) else None,
                            version=ver if isinstance(ver, str) else None, raw=dict(body))
    data = _spec.project(dict(body), _spec.schema_by_name("AfterCallSummaryEvent"))
    call = _req(data, "call", dict, "event")
    loc = _req(data, "location", dict, "event")
    try:
        call_date = date.fromisoformat(_req(call, "call_date", str, "call"))
    except ValueError:
        raise WebhookPayloadError("call.call_date is not YYYY-MM-DD") from None
    summary = data.get("summary")
    return AfterCallEvent(
        version=_req(data, "version", str, "event"),
        type=data["type"],
        is_test=_req(data, "is_test", bool, "event"),
        location_id=_req(data, "location_id", str, "event"),
        timestamp=_ts(_req(data, "timestamp", str, "event"), "timestamp"),
        call=AfterCallCall(
            id=_req(call, "id", str, "call"),
            call_type=_req(call, "call_type", str, "call"),
            duration_seconds=_req(call, "duration_seconds", int, "call"),
            call_date=call_date,
            caller_name=call.get("caller_name"),
            caller_number=call.get("caller_number"),
            callee_name=call.get("callee_name"),
            callee_number=call.get("callee_number"),
            platform=call.get("platform"),
        ),
        location=AfterCallLocation(id=loc.get("id") or data["location_id"], company_id=loc.get("company_id"),
                                   connector_id=loc.get("connector_id")),
        summary=AfterCallSummary(
            text=summary.get("text"), sentiment=summary.get("sentiment"),
            key_points=list(summary.get("key_points") or []), action_items=list(summary.get("action_items") or []),
        ) if isinstance(summary, dict) else None,
        raw=data,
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
    the whole payload as received, for anything the parser does not read yet."""

    alert_id: str
    rule: Optional[str] = None
    location_id: Optional[str] = None
    call_id: Optional[str] = None
    timestamp: Optional[datetime] = None
    is_test: bool = False
    raw: Dict[str, Any] = field(default_factory=dict, repr=False)

    def __repr__(self) -> str:
        when = self.timestamp.isoformat() if self.timestamp else None
        return f"FirstAlertEvent(alert_id={self.alert_id!r}, timestamp={when!r})"

    __str__ = __repr__


def _first_str(*values: Any) -> Optional[str]:
    for v in values:
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None




def _plain_id(value: Optional[str]) -> Optional[str]:
    return value if value is not None and ID_RE.match(value) else None


def _load(body: Union[bytes, str, Mapping[str, Any]], max_bytes: int) -> Mapping[str, Any]:
    if isinstance(body, str):
        body = body.encode("utf-8")
    if isinstance(body, (bytes, bytearray)):
        if max_bytes and len(body) > max_bytes:
            raise PayloadTooLargeError(f"body is larger than {max_bytes} bytes")
        try:
            body = json.loads(bytes(body).decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError):
            raise WebhookPayloadError("body is not JSON") from None
    if not isinstance(body, Mapping):
        raise WebhookPayloadError("body is not a JSON object")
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
    alert_id = raw_id.strip() if isinstance(raw_id, str) else None
    if not alert_id or not ID_RE.match(alert_id):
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
    """A stable hash of a JSON body: keys sorted, no whitespace."""
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_event(item: Any) -> Any:
    """An AfterCallEvent, FirstAlertEvent or UnknownEvent from an event, a parsed body or raw bytes."""
    if isinstance(item, (AfterCallEvent, FirstAlertEvent, UnknownEvent)):
        return item
    body = _load(item, MAX_EVENT_BYTES)
    ev = parse_after_call_event(body)
    if isinstance(ev, UnknownEvent):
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
    return f"{ev.type}:{_canonical_hash(ev.raw)}"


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
    **and** its content (a SHA-256 of the canonical JSON body: the payload carries no per-delivery
    version). A later delivery for the same call with changed content is not seen: upsert it.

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
