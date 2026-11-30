"""Nothing on disk, nothing in logs, nothing from the server: a sentinel planted in the server's error text, a
token and a recording link appear in no tool result (except the recording link's own), no log record and no
error text."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from intelligence_cloud.connector import policy
from intelligence_cloud.connector.errors import public_error
from intelligence_cloud.errors import (
    ApiError, AuthError, ConflictError, InvalidRequestError, NetworkError, NotFoundError, RateLimitError,
    ValidationError, WrongLoginError,
)

SENTINEL = "SENTINEL-7f3a"
RECORDING = "https://media.example.com/recordings/"


class Planted(httpx.BaseTransport):
    """The fake API, except that requests matching ``fail`` get an error carrying the sentinel, a token and
    a recording link in every field the server could fill."""

    def __init__(self, inner: httpx.BaseTransport):
        self.inner = inner
        self.fail = None  # (path suffix, status)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self.fail and request.url.path.endswith(self.fail[0]):
            text = f"{SENTINEL} Bearer fake-access-999 {RECORDING}x.wav?sig=1 {request.url}"
            return httpx.Response(self.fail[1], headers={"Retry-After": "0"},
                                  json={"error": {"code": SENTINEL, "message": text, "request_id": SENTINEL},
                                        "message": text, "detail": text})
        return self.inner.handle_request(request)


@pytest.fixture
def planted(signed_in):
    signed_in.transport = Planted(signed_in.transport)
    return signed_in


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.text = []

    def emit(self, record):
        self.text.append(record.getMessage() + " " + repr(record.args) + " " + str(record.exc_info))


@pytest.fixture
def logs():
    cap = Capture()
    names = ["", "httpx", "httpcore", "mcp", "intelligence_cloud", "keyring", "anyio"]
    old = {}
    for n in names:
        lg = logging.getLogger(n)
        old[n] = lg.level
        lg.addHandler(cap)
    logging.getLogger("").setLevel(logging.DEBUG)
    yield cap
    for n in names:
        logging.getLogger(n).removeHandler(cap)
    logging.getLogger("").setLevel(old[""])


def secrets_of(world):
    """Every token the fake issued, and the call content it holds."""
    toks = set(world.api._access) | set(world.api._refresh) | set(world.api._used_refresh)
    content = {"Morgan Diaz", "service appointment", "5555550100", RECORDING}
    return toks, content


@pytest.mark.parametrize("path,status", [("/calls", 422), ("/calls", 404), ("/calls", 409), ("/calls", 403),
                                         ("/calls", 500), ("/calls", 429), ("/me", 400)])
def test_server_text_never_reaches_the_assistant(planted, logs, path, status):
    c = planted.connector(client_options={"sleep": lambda s: None})
    planted.transport.fail = (path, status)
    data, is_error = c.call("find_calls", {"search": "service appointment"})
    assert is_error and set(data["error"]) == {"status", "code", "message"}
    text = json.dumps(data) + " ".join(logs.text)
    assert SENTINEL not in text and "fake-access" not in text and RECORDING not in text and "http" not in text
    assert "service appointment" not in text and "Traceback" not in text


def test_no_tool_result_log_or_file_holds_a_token_or_the_recording_link(signed_in, logs):
    c = signed_in.connector(strict=False)
    cid = signed_in.call_ids[0]
    results = {}
    aid = c.call("alerts")[0]["alerts"][0]["id"]
    for name, args in (("whoami", {}), ("find_calls", {"search": "service"}), ("call", {"call_id": cid}),
                       ("caller_history", {"number": "5555550100"}), ("open_tasks", {}), ("alerts", {}),
                       ("alert", {"alert_id": aid}), ("transcript", {"call_id": cid}), ("topics", {}),
                       ("open_in_app", {"kind": "call", "id": cid}), ("recording_link", {"call_id": cid})):
        data, is_error = c.call(name, args)
        assert not is_error, (name, data)
        results[name] = json.dumps(data)
    tokens, content = secrets_of(signed_in)
    for name, text in results.items():
        for t in tokens:
            assert t not in text, name
        if name != "recording_link":
            assert RECORDING not in text, name
    assert RECORDING in results["recording_link"]
    logged = " ".join(logs.text)
    for item in tokens | content | {"search=", "/calls"}:
        assert item not in logged
    on_disk = "\n".join(p.read_text(errors="replace") for p in signed_in.folder.iterdir() if p.is_file())
    for item in tokens | content | {"Riverbend", "dana.cho", "Dana"}:
        assert item not in on_disk
    assert sorted(p.name for p in signed_in.folder.iterdir()) == \
        ["budget.json", "budget.lock", "session.json", "session.lock", "spent.json"]
    spent = json.loads((signed_in.folder / "spent.json").read_text())["spent"]
    assert all(len(h) == 64 for h in spent) and not any(t in json.dumps(spent) for t in tokens)


def test_an_unexpected_exception_in_a_tool_is_reduced(signed_in, logs):
    import dataclasses

    def boom(reads, args, allowance):
        raise RuntimeError(f"{SENTINEL} fake-refresh-1 {RECORDING}y.wav")
    c = signed_in.connector()
    c.tools = [dataclasses.replace(t, run=boom) if t.name == "find_calls" else t for t in c.tools]
    data, is_error = c.call("find_calls")
    assert is_error and data["error"] == {"status": 500, "code": "internal",
                                          "message": "The connector could not complete that request."}
    assert SENTINEL not in " ".join(logs.text)


@pytest.mark.parametrize("exc", [
    ApiError(500, SENTINEL, SENTINEL, SENTINEL), AuthError(401, SENTINEL, SENTINEL, SENTINEL),
    NotFoundError(404, SENTINEL, SENTINEL, SENTINEL), ConflictError(409, SENTINEL, SENTINEL, SENTINEL),
    ValidationError(422, SENTINEL, SENTINEL, SENTINEL), RateLimitError(429, SENTINEL, SENTINEL, SENTINEL),
    NetworkError("transport", SENTINEL), InvalidRequestError(f"Unknown team {SENTINEL!r}"),
    WrongLoginError(SENTINEL, "user"), ValueError(SENTINEL), KeyError(SENTINEL),
])
def test_public_error_never_carries_exception_text(exc):
    e = public_error(exc)
    assert SENTINEL not in e.message and SENTINEL not in e.code
    assert isinstance(e.status, int) and e.code.replace("_", "").isalpha()


def test_the_untrusted_notice_is_one_line():
    assert "\n" not in policy.UNTRUSTED_NOTICE and policy.UNTRUSTED_FIELD == "untrusted_content"


def test_library_loggers_are_silenced(signed_in):
    signed_in.connector()
    for name in ("httpx", "httpcore", "mcp"):
        lg = logging.getLogger(name)
        assert not lg.isEnabledFor(logging.CRITICAL) and lg.propagate is False
