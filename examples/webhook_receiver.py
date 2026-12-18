"""A dependency-free After Call webhook receiver (standard library plus this SDK).

    IC_WEBHOOK_TOKEN=<32+ random characters> IC_USER_EMAIL=... IC_USER_PASSWORD=... \
        python webhook_receiver.py [port]

Make a token with: python -c "import secrets; print(secrets.token_urlsafe(32))"

Register https://<your host>/ic/after-call/<token> as the location's After Call webhook (behind TLS).

- The path token is compared in constant time; a wrong token gets 404.
- With IC_WEBHOOK_SECRET set (the webhook's whsec_... signing secret), every request's Standard Webhooks
  signature is checked on the raw body with verify_webhook before anything else is read; a request that
  fails gets 401. Set it once your provider has signing on: a request that carries no signature fails.
- Bodies over 256 KB get 413; a body that is not JSON, or a malformed After Call event, gets 400.
  Event types this SDK doesn't handle get 204 and are ignored.
- A delivery is stored by its call id (upsert_key) in a persistent queue (SQLite) BEFORE it is
  acknowledged, so nothing is lost on restart. A later delivery for the same call can carry newer data:
  it replaces the stored entry and re-opens it. Only an exact re-delivery (same call, same content) is
  skipped: the Deduplicator checks with seen(event) and is told remember(event) only after the queue
  write succeeded, so a delivery whose write failed (answered 503) is processed when it is retried.
  Its default store is per process: with several workers pass Deduplicator(store=...) a shared store
  (has/add), or rely on the queue's upsert alone.
- Deliveries can arrive out of order (a failed v1 is retried after v2 was stored): the queue keeps each
  call's event timestamp, and a delivery older than the stored one (is_older) is remembered and
  acknowledged without overwriting newer data. Ordering relies on the event's timestamp; when two
  deliveries carry the same timestamp, the later arrival wins.
- A worker reads each queued call with the person's login (the event is only a notification) and then
  upserts your copy on call.id. A 404 means drop it.

Pass --self-test to post the sample event twice, a newer copy, the older one again, then a signed request
whose body was changed afterwards (refused with 401), without reading the API, and exit.
"""
import hmac
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from intelligence_cloud import (
    MAX_EVENT_BYTES,
    AfterCallEvent,
    Deduplicator,
    is_older,
    NotFoundError,
    PayloadTooLargeError,
    WebhookPayloadError,
    WebhookSignatureError,
    parse_after_call_event,
    verify_webhook,
)

SELF_TEST = "--self-test" in sys.argv
TOKEN = os.environ.get("IC_WEBHOOK_TOKEN") or (secrets.token_urlsafe(32) if SELF_TEST else "")
if len(TOKEN) < 32:
    raise SystemExit("Set IC_WEBHOOK_TOKEN to at least 32 random characters: "
                     'python -c "import secrets; print(secrets.token_urlsafe(32))"')
# The webhook's signing secret, from your secret store. The self-test makes its own and signs its posts.
SECRET = os.environ.get("IC_WEBHOOK_SECRET") or (
    "whsec_" + __import__("base64").b64encode(secrets.token_bytes(32)).decode() if SELF_TEST else "")
PORT = int(next((a for a in sys.argv[1:] if a.isdigit()), "8080"))
QUEUE_PATH = os.environ.get("IC_QUEUE_PATH") or (
    os.path.join(tempfile.mkdtemp(), "queue.db") if SELF_TEST else "ic-after-call-queue.db")
SAMPLE = Path(__file__).with_name("after-call-sample.json")


class CallQueue:
    """A persistent queue keyed on call id: a later delivery for a call replaces its entry."""

    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("CREATE TABLE IF NOT EXISTS calls (call_id TEXT PRIMARY KEY, received REAL, "
                         "event_time TEXT, done INTEGER DEFAULT 0)")
        self._lock = threading.Lock()

    def put(self, call_id: str, event_time: str) -> None:
        with self._lock:  # a newer delivery re-opens the entry: it may carry newer data
            self._db.execute("INSERT INTO calls (call_id, received, event_time) VALUES (?, ?, ?) "
                             "ON CONFLICT(call_id) DO UPDATE SET done = 0, received = excluded.received, "
                             "event_time = excluded.event_time", (call_id, time.time(), event_time))

    def stored_time(self, call_id: str):
        with self._lock:
            row = self._db.execute("SELECT event_time FROM calls WHERE call_id = ?", (call_id,)).fetchone()
        return row[0] if row else None

    def next(self):
        with self._lock:
            row = self._db.execute("SELECT call_id FROM calls WHERE done = 0 ORDER BY received LIMIT 1").fetchone()
        return row[0] if row else None

    def done(self, call_id: str) -> None:
        with self._lock:
            self._db.execute("UPDATE calls SET done = 1 WHERE call_id = ?", (call_id,))

    def pending(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM calls WHERE done = 0").fetchone()[0]


calls = CallQueue(QUEUE_PATH)
dedup = Deduplicator()  # per process; pass store=<shared store> when several workers receive


class Handler(BaseHTTPRequestHandler):
    def _answer(self, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if not hmac.compare_digest(self.path.encode(), f"/ic/after-call/{TOKEN}".encode()):
            return self._answer(404)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._answer(400)
        if length > MAX_EVENT_BYTES:
            return self._answer(413)
        body = self.rfile.read(length)
        if SECRET:
            try:
                verify_webhook(body, self.headers, SECRET)  # the raw bytes, before any parsing
            except WebhookSignatureError as err:
                print(f"refused: {err.reason}")             # the reason only: never the headers or body
                return self._answer(401)
        try:
            event = parse_after_call_event(body)
        except PayloadTooLargeError:
            return self._answer(413)
        except WebhookPayloadError:
            return self._answer(400)
        if isinstance(event, AfterCallEvent) and not event.is_test:
            key = dedup.upsert_key(event)
            if dedup.seen(event):  # an exact re-delivery we already stored
                print(f"call {key}: exact re-delivery, skipped")
                return self._answer(204)
            try:
                stored = calls.stored_time(key)
                if stored is not None and is_older(event, stored):
                    print(f"call {key}: older than the stored delivery, not stored")
                    dedup.remember(event)
                    return self._answer(204)
                calls.put(key, event.timestamp.isoformat() if event.timestamp else "")  # the durable write
            except sqlite3.Error:
                return self._answer(503)  # not remembered: the sender's retry is processed
            dedup.remember(event)  # only after the write succeeded
        return self._answer(204)

    def log_message(self, *args):  # don't log request lines: the path holds the secret token
        pass


def worker(fetch: bool) -> None:
    client = None
    if fetch:
        from _common import client_from_env
        client = client_from_env("user")
    while True:
        call_id = calls.next()
        if call_id is None:
            time.sleep(0.2)
            continue
        if client is not None:
            try:
                call = client.intelligence.get_call(call_id)
            except NotFoundError:
                print(f"call {call_id} is not visible to this login; dropped")
            else:
                # Upsert your copy on call_id here. Never log the summary, names or numbers.
                print(f"call {call_id} read ({len(call)} fields)")
        else:
            print(f"call {call_id} queued")
        calls.done(call_id)


if __name__ == "__main__":
    from intelligence_cloud.testing import sign_webhook
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=worker, args=(not SELF_TEST,), daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if SELF_TEST:
        url = f"http://127.0.0.1:{PORT}/ic/after-call/{TOKEN}"
        sample = json.loads(SAMPLE.read_bytes())
        sample["is_test"] = False
        newer = json.loads(json.dumps(sample))
        newer["summary"]["text"] = "The refund was approved."
        newer["timestamp"] = "2026-11-02T16:50:00Z"
        older = json.loads(json.dumps(sample))
        older["summary"]["text"] = "An earlier summary."
        older["timestamp"] = "2026-11-02T16:40:00Z"
        # the same delivery twice (the second is skipped), newer data (stored), then an older delivery (not stored)
        for body in (sample, sample, newer, older):
            raw = json.dumps(body).encode()
            req = urllib.request.Request(url, data=raw, method="POST",
                                         headers={"Content-Type": "application/json", **sign_webhook(raw, SECRET)})
            print("delivery answered", urllib.request.urlopen(req).status)
            time.sleep(0.3)
        # a request whose body was changed after signing is refused with 401
        raw = json.dumps(sample).encode()
        forged = urllib.request.Request(url, data=raw[:-1] + b", \"extra\": 1}", method="POST",
                                        headers={"Content-Type": "application/json", **sign_webhook(raw, SECRET)})
        try:
            urllib.request.urlopen(forged)
        except urllib.error.HTTPError as err:
            print("changed body answered", err.code)
        while calls.pending():
            time.sleep(0.1)
        server.shutdown()
    else:
        print(f"listening on 127.0.0.1:{PORT}")
        threading.Event().wait()
