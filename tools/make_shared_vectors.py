"""Write the cross-language test vectors every SDK asserts (the Python SDK is the reference).

    uv run --with httpx --with-editable . python tools/make_shared_vectors.py [extra_output_dir]

Writes into tests/unit/fixtures/ (and the same files into extra_output_dir, when given):
  delivery_key_vectors.json     {name, raw, key, error}: the exact delivery body and its delivery key
  canonical_vectors.json        {name, value_json, canonical, error}: RFC 8785 serialisation alone
  retry_after_vectors.json      {header, seconds}: Retry-After parsing (null = treated as absent)
  after_call_parse_vectors.json {name, raw, result, reason}: result "ok", "refused" or "unknown"
  fake_strictness_vectors.json  {name, method, path, query, body, status}: the testing module's strict mode

Expected values come from the reference implementation; the script checks the properties each case
exists to show (collisions, differences, refusals) before writing.
"""
from __future__ import annotations

import copy
import json
import pathlib
import sys

from intelligence_cloud.client import parse_retry_after
from intelligence_cloud.errors import WebhookPayloadError
from intelligence_cloud.receiver import canonical_json, delivery_key, loads_ijson, parse_after_call_event

HERE = pathlib.Path(__file__).resolve().parent.parent
OUT = HERE / "tests" / "unit" / "fixtures"
SAMPLE = json.loads((HERE / "examples" / "after-call-sample.json").read_text())


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(", ", ": "))


def key_of(raw: str):
    try:
        return delivery_key(raw), False
    except WebhookPayloadError:
        return None, True


def delivery_vectors():
    s = copy.deepcopy(SAMPLE)
    s["is_test"] = False
    v = []

    def add(name, raw):
        key, err = key_of(raw)
        v.append({"name": name, "raw": raw, "key": key, "error": err})
        return key

    def ac(mutate=None):
        e = copy.deepcopy(s)
        if mutate:
            mutate(e)
        return dumps(e)

    base = add("sample event", ac())
    changed = add("changed summary text", ac(lambda e: e["summary"].update(text="The appointment moved to Friday.")))
    assert changed != base
    shuffled = json.loads(ac())
    shuffled = dict(reversed(list(shuffled.items())))
    shuffled["call"] = dict(reversed(list(shuffled["call"].items())))
    assert add("same event, keys in another order", dumps(shuffled)) == base
    assert add("same event, insignificant whitespace", json.dumps(json.loads(ac()), indent=4)) == base
    assert add("same event, compact", json.dumps(json.loads(ac()), separators=(",", ":"))) == base
    assert add("same event, non-ASCII escaped as \\u", json.dumps(json.loads(ac()), ensure_ascii=True)) == base
    unknown = add("unknown fields are dropped before hashing",
                  ac(lambda e: (e.update(extra_field={"x": 1}), e["call"].update(new_field="v"))))
    assert unknown == base
    big1 = add("duration 9007199254740993 (beyond 2^53)", ac(lambda e: e["call"].update(duration_seconds=9007199254740993)))
    big0 = add("duration 9007199254740992 (2^53): collides with the next one by rule, numbers are doubles",
               ac(lambda e: e["call"].update(duration_seconds=9007199254740992)))
    assert big0 == big1
    whole = add("duration 184.0 equals 184", ac(lambda e: e["call"].update(duration_seconds=184.0)))
    assert whole == base
    null = add("summary.sentiment null", ac(lambda e: e["summary"].update(sentiment=None)))
    missing = add("summary.sentiment missing", ac(lambda e: e["summary"].pop("sentiment")))
    assert null != missing
    empty_list = add("summary.key_points empty array", ac(lambda e: e["summary"].update(key_points=[])))
    empty_obj = add("summary.key_points empty object", ac(lambda e: e["summary"].update(key_points={})))
    assert empty_list != empty_obj
    add("non-ASCII and non-BMP text in a value", ac(lambda e: e["summary"].update(text="Café ☕ — 😀 𝄞 日本")))
    add("every mandatory escape, U+2028, U+2029 and '/' in a value",
        ac(lambda e: e["summary"].update(text="q\" b\\ s/ \b\f\n\r\t \u0001 \u001f    ")))
    other_call = add("a different call", ac(lambda e: e["call"].update(id="aaaaaaaa-bbbb-4ccc-8ddd-000000000002")))
    assert other_call != base

    def fa(payload):
        return dumps(payload)
    add("First Alert event", fa({"alert_id": "fa-1001", "rule_name": "Upset Customer", "location_id": "loc-1",
                                 "call_id": "call-1", "timestamp": "2026-11-02T16:46:12Z"}))
    floats = {}
    for text in ("1.0", "1", "1.5", "1E2", "100", "-0.0", "0", "0.30000000000000004", "1e21", "1e-7", "0.000001"):
        floats[text] = add(f"First Alert with the number {text}",
                           '{"alert_id": "fa-num", "score": %s}' % text)
    assert floats["1.0"] == floats["1"] and floats["1E2"] == floats["100"] and floats["-0.0"] == floats["0"]
    assert floats["1.5"] != floats["1"]
    k1 = add("First Alert with keys whose UTF-16 order differs from code-point order",
             fa({"alert_id": "fa-keys", "\U0001F600": "emoji (surrogates D83D DE00)", "ｱ": "half-width katakana",
                 "דּ": "hebrew presentation form", "a": "ascii"}))
    k2 = add("the same keys in another order",
             fa({"ｱ": "half-width katakana", "a": "ascii", "דּ": "hebrew presentation form",
                 "alert_id": "fa-keys", "\U0001F600": "emoji (surrogates D83D DE00)"}))
    assert k1 == k2
    add("an event with no type: prefix \"unknown\"", '{"version": "2.0", "data": {"a": 1}}')
    assert v[-1]["key"].startswith("unknown:")
    add("an event whose type is not a string: prefix \"unknown\"", '{"type": 5, "data": 1}')
    assert v[-1]["key"].startswith("unknown:")

    def depth(n):  # a First Alert body nested exactly n levels (the top-level object is level 1)
        inner = "{}"
        for _ in range(n - 2):
            inner = '{"x": ' + inner + "}"
        return '{"alert_id": "fa-depth", "p": ' + inner + "}"
    add("nested 64 levels (accepted)", depth(64))
    assert not v[-1]["error"]
    for bad in ("", "..", "a/b", "a\n", " a"):
        raw = ac(lambda e, bad=bad: e["call"].update(id=bad))
        assert key_of(raw)[1], bad
        v.append({"name": f"call.id {bad!r} (refused: not a plain id)", "raw": raw, "key": None, "error": True})
    raw = ac(lambda e: e.update(location_id="a/b"))
    assert key_of(raw)[1]
    v.append({"name": "location_id 'a/b' (refused: not a plain id)", "raw": raw, "key": None, "error": True})
    for name, raw in (("nested 65 levels (refused)", depth(65)),
                      ("nested 5000 levels (refused, without a recursion error)",
                       '{"alert_id": "fa-deep", "p": ' + "[" * 5000 + "]" * 5000 + "}"),
                      ("First Alert id with a trailing newline (refused)", '{"alert_id": "fa-1\\n"}'),
                      ("lone surrogate (refused)", '{"alert_id": "fa-bad", "text": "\\ud800"}'),
                      ("lone low surrogate in an After Call field (refused)",
                       ac(lambda e: e["summary"].update(text="x")).replace('"x"', '"\\udc00"')),
                      ("duplicate object keys (refused)", '{"alert_id": "fa-dup", "alert_id": "fa-dup2"}'),
                      ("not JSON (refused)", '{"alert_id": "fa-1",'),
                      ("NaN (refused)", '{"alert_id": "fa-nan", "score": NaN}'),
                      ("Infinity (refused)", '{"alert_id": "fa-inf", "score": Infinity}')):
        key, err = key_of(raw)
        if not err:
            raise SystemExit(f"expected a refusal: {name}")
        v.append({"name": name, "raw": raw, "key": None, "error": True})
    return v


def canonical_vectors():
    cases = [
        ("RFC 8785 number 1e21", "1e21", "1e+21"), ("1e-7", "1e-7", "1e-7"), ("0.000001", "0.000001", "0.000001"),
        ("333333333.33333329", "333333333.33333329", "333333333.3333333"), ("1E30", "1E30", "1e+30"),
        ("4.50", "4.50", "4.5"), ("2e-3", "2e-3", "0.002"), ("1e-27", "0.000000000000000000000000001", "1e-27"),
        ("1.0", "1.0", "1"), ("1E2", "1E2", "100"), ("-0.0", "-0.0", "0"), ("0.1+0.2 as written", "0.30000000000000004",
                                                                              "0.30000000000000004"),
        ("2^53 + 1", "9007199254740993", "9007199254740992"), ("2^68", "295147905179352830000", "295147905179352830000"),
        ("largest double", "1.7976931348623157e308", "1.7976931348623157e+308"), ("smallest double", "5e-324", "5e-324"),
        ("-1.5", "-1.5", "-1.5"), ("1e20", "1e20", "100000000000000000000"),
        ("RFC 8785 key order", '{"\\u20ac":"Euro Sign","\\r":"Carriage Return","\\ufb33":"Hebrew Letter Dalet With Dagesh",'
         '"1":"One","\\ud83d\\ude00":"Emoji: Grinning Face","\\u0080":"Control","\\u00f6":"Latin Small Letter O With Diaeresis"}',
         '{"\\r":"Carriage Return","1":"One","\u0080":"Control","ö":"Latin Small Letter O With Diaeresis","€":"Euro Sign",'
         '"\U0001F600":"Emoji: Grinning Face","דּ":"Hebrew Letter Dalet With Dagesh"}'),
        ("escapes", '"\\" \\\\ \\/ \\b \\f \\n \\r \\t \\u0001 \\u001F \\u2028 \\u2029 \\u00e9"',
         '"\\" \\\\ / \\b \\f \\n \\r \\t \\u0001 \\u001f     é"'),
        ("literals and nesting", '[null, true, false, {}, [], {"b": [], "a": {}}]', '[null,true,false,{},[],{"a":{},"b":[]}]'),
        ("whitespace", ' { "b" : 1 ,\n "a" : [ 1 , 2 ] } ', '{"a":[1,2],"b":1}'),
    ]
    out = []
    for name, value_json, want in cases:
        got = canonical_json(loads_ijson(value_json)).decode("utf-8")
        if got != want:
            raise SystemExit(f"canonical mismatch {name}: {got!r} != {want!r}")
        out.append({"name": name, "value_json": value_json, "canonical": want, "error": False})
    for name, value_json in (("lone surrogate", '"\\ud800"'), ("duplicate key", '{"a":1,"a":2}'), ("NaN", "NaN"),
                             ("Infinity", "[Infinity]"), ("-Infinity", "-Infinity"), ("number too large", "1e400")):
        try:
            canonical_json(loads_ijson(value_json))
        except (WebhookPayloadError, ValueError):
            out.append({"name": name, "value_json": value_json, "canonical": None, "error": True})
            continue
        raise SystemExit(f"expected a refusal: {name}")
    return out


def retry_after_vectors():
    headers = ["0", "5", "5\n", "1.5", "120", "007", "999999999", "999999999.25", "1234567890", "-1", "", " 5", "5 ", "1e2",
               "INF", "NaN", "Infinity", "Wed, 21 Oct 2015 07:28:00 GMT", "1.", ".5", "+5", "0x10", "1,5", "5s"]
    return [{"header": h, "seconds": parse_retry_after(h)} for h in headers]


def parse_vectors():
    s = copy.deepcopy(SAMPLE)
    out = []

    def add(name, mutate=None, raw=None, reason=""):
        e = copy.deepcopy(s)
        if mutate:
            mutate(e)
        body = raw if raw is not None else dumps(e)
        try:
            ev = parse_after_call_event(body)
            result = "ok" if type(ev).__name__ == "AfterCallEvent" else "unknown"
        except WebhookPayloadError:
            result = "refused"
        out.append({"name": name, "raw": body, "result": result, "reason": reason})
        return result

    assert add("the sample event", reason="every required field present") == "ok"
    for f in ("version", "is_test", "location_id", "timestamp", "call", "location"):
        assert add(f"missing {f}", lambda e, f=f: e.pop(f), reason=f"{f} is required") == "refused"
    for f in ("id", "call_type", "duration_seconds", "call_date"):
        assert add(f"missing call.{f}", lambda e, f=f: e["call"].pop(f), reason=f"call.{f} is required") == "refused"
    assert add("version is a number", lambda e: e.update(version=1), reason="version must be a string") == "refused"
    assert add("is_test is the string \"true\"", lambda e: e.update(is_test="true"), reason="is_test must be a boolean") == "refused"
    assert add("call.id is a number", lambda e: e["call"].update(id=5), reason="call.id must be a string") == "refused"
    assert add("call.call_date is a number", lambda e: e["call"].update(call_date=20261102),
               reason="call.call_date must be a string") == "refused"
    assert add("duration_seconds is a string", lambda e: e["call"].update(duration_seconds="184"),
               reason="duration_seconds must be an integer") == "refused"
    assert add("duration_seconds is 184.5", lambda e: e["call"].update(duration_seconds=184.5),
               reason="an integer is a whole number") == "refused"
    assert add("duration_seconds is true", lambda e: e["call"].update(duration_seconds=True),
               reason="a boolean is not an integer") == "refused"
    assert add("duration_seconds is 184.0", lambda e: e["call"].update(duration_seconds=184.0),
               reason="a whole-number JSON number is an integer") == "ok"
    assert add("location is a string", lambda e: e.update(location="loc"), reason="location must be an object") == "refused"
    assert add("call.caller_name is a number", lambda e: e["call"].update(caller_name=5),
               reason="optional field of the wrong type: accepted, read as absent") == "ok"
    assert add("summary missing", lambda e: e.pop("summary"), reason="summary is optional") == "ok"
    assert add("summary is a string", lambda e: e.update(summary="text"), reason="optional field of the wrong type") == "ok"
    assert add("location without id", lambda e: e["location"].pop("id"), reason="location.id is optional") == "ok"
    assert add("call_date is not a date", lambda e: e["call"].update(call_date="yesterday"),
               reason="a string; the schema gives no format: call_date reads as None") == "ok"
    assert add("an unknown field", lambda e: e.update(extra=1), reason="unknown fields are dropped") == "ok"
    assert add("another event type", lambda e: e.update(type="something_new"), reason="UnknownEvent: answer 2xx") == "unknown"
    assert add("type missing", lambda e: e.pop("type"), reason="UnknownEvent: answer 2xx") == "unknown"
    for bad in ("", "..", "a/b", "a\n", " a"):
        assert add(f"call.id {bad!r}", lambda e, bad=bad: e["call"].update(id=bad),
                   reason="call.id must be a plain id: [A-Za-z0-9_-]{1,128}, whole value, not trimmed") == "refused"
    assert add("location_id 'a/b'", lambda e: e.update(location_id="a/b"), reason="location_id must be a plain id") == "refused"
    deep = copy.deepcopy(s)
    inner: dict = {}
    for _ in range(64):
        inner = {"x": inner}
    deep["summary"]["text"] = inner
    assert add("nested deeper than 64 levels", raw=dumps(deep), reason="at most 64 levels") == "refused"
    assert add("a JSON array", raw="[1, 2]", reason="not an object") == "refused"
    assert add("not JSON", raw="{", reason="not JSON") == "refused"
    return out


def strictness_vectors():
    # Placeholders {company_id} and {location_id} are filled from FakeAPI.seed_customer().
    q = [
        ("limit=+5", "GET", "/calls", {"limit": "+5"}, None, 400),
        ("limit=5_0", "GET", "/calls", {"limit": "5_0"}, None, 400),
        ("limit=05", "GET", "/calls", {"limit": "05"}, None, 400),
        ("limit=5 (valid)", "GET", "/calls", {"limit": "5"}, None, 200),
        ("date-time without seconds", "GET", "/calls", {"date_from": "2026-11-01T10:00Z"}, None, 400),
        ("date-time with a space for T", "GET", "/calls", {"date_from": "2026-11-01 10:00:00Z"}, None, 400),
        ("offset without a colon", "GET", "/calls", {"date_from": "2026-11-01T10:00:00+0000"}, None, 400),
        ("date-time on 30 February", "GET", "/calls", {"date_from": "2026-02-30T10:00:00Z"}, None, 400),
        ("date-time without a time zone", "GET", "/calls", {"date_from": "2026-11-01T10:00:00"}, None, 400),
        ("date-time with Z (valid)", "GET", "/calls", {"date_from": "2026-11-01T10:00:00Z"}, None, 200),
        ("date-time with +01:00 and fraction (valid)", "GET", "/calls", {"date_from": "2026-11-01T10:00:00.5+01:00"}, None, 200),
        ("due_on=2026-1-5", "GET", "/tasks", {"due_on": "2026-1-5"}, None, 400),
        ("due_on on 30 February", "GET", "/tasks", {"due_on": "2026-02-30"}, None, 400),
        ("due_on=2026-01-05 (valid)", "GET", "/tasks", {"due_on": "2026-01-05"}, None, 200),
        ("uuid without hyphens", "GET", "/calls", {"location_id": "0193b6c26b297a51b0e41c8f3d5e7a02"}, None, 400),
        ("uuid in mixed case", "GET", "/calls", {"location_id": "0193B6c2-6b29-7a51-b0e4-1c8f3d5e7a02"}, None, 400),
        ("uuid in upper case (valid)", "GET", "/calls", {"location_id": "0193B6C2-6B29-7A51-B0E4-1C8F3D5E7A02"}, None, 200),
        ("status outside its enum", "GET", "/calls", {"status": "bogus"}, None, 400),
        ("unknown query parameter", "GET", "/calls", {"page_size": "10"}, None, 400),
        ("body: boolean given as a string", "PATCH", "/locations/{location_id}/insights-hub/config",
         None, {"monitor_all_numbers": "yes"}, 422),
        ("body: unknown field", "PATCH", "/locations/{location_id}/insights-hub/config",
         None, {"monitor_all_numbers": False, "zzz": 1}, 422),
        ("body: valid", "PATCH", "/locations/{location_id}/insights-hub/config", None, {"monitor_all_numbers": False}, 200),
        ("body: string given as a number", "POST", "/locations/{location_id}/user-groups", None, {"group_name": 5}, 422),
        ("body: missing required field", "POST", "/locations/{location_id}/user-groups", None, {"member_ids": []}, 422),
        ("body: enum (connector type)", "POST", "/locations/{location_id}/connectors", None,
         {"name": "x", "type": "examplepbx", "config": {"api_url": "https://pbx.example.com/ns-api/v2",
                                                        "domain": "d.example.com", "api_key": "example-key"}}, 422),
        ("unknown path", "GET", "/calls/export/all", None, None, 404),
    ]
    return [{"name": n, "method": m, "path": p, "query": qq, "body": b, "status": st} for n, m, p, qq, b, st in q]


def line_vectors():
    from intelligence_cloud.accounts import _line
    from intelligence_cloud.errors import InvalidRequestError
    values = ["2101", "+15555550142", "*72", "#9", "0", "9" * 32, "9" * 33, "21 10", " 2101", "2101 ", "21-10",
              "+", "++1", "1+2", "", "x2101", "2101\n", "\uff12\uff11", "٢١"]
    out = []
    for v in values:
        try:
            _line(v)
            accepted = True
        except InvalidRequestError:
            accepted = False
        out.append({"value": v, "accepted": accepted})
    want = {"2101", "+15555550142", "*72", "#9", "0", "9" * 32}
    for e in out:
        if (e["value"] in want) != e["accepted"]:
            raise SystemExit(f"line rule mismatch for {e['value']!r}")
    return out


def path_vectors():
    from intelligence_cloud._spec import check_path_value
    from intelligence_cloud.errors import InvalidRequestError
    values = ["..", ".", "a/b", "a%2Fb", "a?b", "a#b", "a\\b", " a", "a ", "a\n", "a\r", "a\tb", "", "a" * 128,
              "a" * 129, "0193b6c2-6b29-7a51-b0e4-1c8f3d5e7a02", "a\u0085b", "\ufeffa", "a\u00a0b", "a\u2028b",
              "a\u3000b", "\U0001F600", "x\U0001F600y", "..a", "a.b", "user_1-2", "é", "a:b", "a@b"]
    out = []
    for value in values:
        try:
            check_path_value(value, "id")
            accepted = True
        except InvalidRequestError:
            accepted = False
        out.append({"value": value, "accepted": accepted, "trimmed_first": False})
    expect_refused = {"..", ".", "a/b", "a%2Fb", "a?b", "a#b", "a\\b", " a", "a ", "a\n", "a\r", "a\tb", "", "a" * 129,
                      "a\u0085b", "\ufeffa", "a\u00a0b", "a\u2028b", "a\u3000b"}
    for e in out:
        if (e["value"] in expect_refused) == e["accepted"]:
            raise SystemExit(f"path rule mismatch for {e['value']!r}")
    return out


def behaviour_vectors():
    """Scenarios of the testing module's behaviour, in the neutral form tests/unit/behaviour_runner.py reads."""
    me = {"client": "a", "call": "account.get_me", "args": {}}
    team = {"name": "Riverbend - East", "street": "9 Lake St", "city": "Springfield", "state": "IL",
            "country": "US", "zipcode": "62702", "vertical": "service-providers"}
    conn = {"type": "netsapiens", "config": {"api_url": "https://pbx.example.com/ns-api/v2", "domain": "east.example.com",
                                             "api_key": "example-key"}, "timeout": 60}
    admin = {"a": {"role": "admin"}}

    def ok(step):
        return dict(step, expect={"ok": True})
    scenarios = [
        {"name": "connect failure during sign-in: retried, then succeeds",
         "setup": {"seed": "none"},
         "steps": [{"knob": "fail_next", "args": {"network": "connect", "path": "/auth/login"}}, ok(me)],
         "expect": {"requests": 1, "auth_log": ["login", "login"]}},
        {"name": "connect failure on a read: retried up to max_retries, then NetworkError (never sent)",
         "setup": {"seed": "none", "clients": {"a": {"role": "user", "max_retries": 3}}},
         "steps": [ok(me), {"knob": "network_down", "args": {}},
                   dict(me, expect={"error": "NetworkError", "request_sent": False})],
         "expect": {"requests": 5, "auth_log": ["login"], "counts": [{"method": "GET", "path": "/me", "count": 5}]}},
        {"name": "503 four times on a read: four requests, then the 503",
         "setup": {"seed": "none", "clients": {"a": {"role": "user", "max_retries": 3}}},
         "steps": [ok(me)] + [{"knob": "fail_next", "args": {"status": 503, "path": "/me"}}] * 4
                  + [dict(me, expect={"error": "ApiError", "status": 503})],
         "expect": {"requests": 5, "counts": [{"method": "GET", "path": "/me", "count": 5}]}},
        {"name": "429 with Retry-After within the limit: waited, then retried",
         "setup": {"seed": "none"},
         "steps": [ok(me), {"knob": "fail_next", "args": {"status": 429, "retry_after": 1, "path": "/me"}}, ok(me)],
         "expect": {"requests": 3}},
        {"name": "429 with Retry-After beyond the limit: RateLimitError at once",
         "setup": {"seed": "none"},
         "steps": [ok(me), {"knob": "fail_next", "args": {"status": 429, "retry_after": 120, "path": "/me"}},
                   dict(me, expect={"error": "RateLimitError", "status": 429})],
         "expect": {"requests": 2}},
        {"name": "connect failure on token renewal: the same refresh token is sent again",
         "setup": {"seed": "none"},
         "steps": [ok(me), {"knob": "expire_access_tokens", "args": {}},
                   {"knob": "fail_next", "args": {"network": "connect", "path": "/auth/refresh"}}, ok(me)],
         "expect": {"auth_log": ["login", "refresh", "refresh"], "requests": 3}},
        {"name": "5xx on renewal before processing: not resent; the client signs in",
         "setup": {"seed": "none"},
         "steps": [ok(me), {"knob": "expire_access_tokens", "args": {}},
                   {"knob": "fail_next", "args": {"status": 502, "path": "/auth/refresh"}}, ok(me)],
         "expect": {"auth_log": ["login", "refresh", "login"], "requests": 3}},
        {"name": "5xx on renewal after processing (token rotated): not resent, no reuse; the client signs in",
         "setup": {"seed": "none"},
         "steps": [ok(me), {"knob": "expire_access_tokens", "args": {}},
                   {"knob": "fail_next", "args": {"status": 502, "path": "/auth/refresh", "after_processing": True}},
                   ok(me)],
         "expect": {"auth_log": ["login", "refresh", "login"], "requests": 3}},
        {"name": "refresh-token reuse from a second client of the same login ends every session of that login",
         "setup": {"seed": "customer", "clients": {"a": {"role": "user", "as_user": "{email:base.user11}"},
                                                   "b": {"role": "user", "as_user": "{email:base.user11}"}}},
         "steps": [ok(me), {"knob": "copy_tokens", "from": "a", "to": "b"}, {"knob": "expire_access_tokens", "args": {}},
                   ok(me), dict(me, client="b", expect={"ok": True}), dict(me, expect={"ok": True})],
         "expect": {"auth_log": ["login", "refresh", "refresh_reused", "login", "refresh", "login"]}},
        {"name": "a create after a connect failure is not retried: one request, NetworkError (never sent)",
         "setup": {"seed": "customer", "clients": admin},
         "steps": [{"knob": "fail_next", "args": {"network": "connect", "method": "POST",
                                                  "path": "/locations/[^/]+/user-groups"}},
                   {"client": "a", "call": "groups.create_user_group",
                    "args": {"location_id": "{location_id}", "body": {"group_name": "Night Shift"}},
                    "expect": {"error": "NetworkError", "request_sent": False}}],
         "expect": {"counts": [{"method": "POST", "path": "/locations/[^/]+/user-groups", "count": 1}]}},
        {"name": "strict: a connector type the spec does not list is refused (422)",
         "setup": {"seed": "customer", "clients": admin},
         "steps": [{"client": "a", "call": "connectors.create_connector",
                    "args": {"location_id": "{location_id}", "wait": False,
                             "body": {"name": "x", "type": "examplepbx", "config": {"host": "pbx.example.com"}}},
                    "expect": {"error": "ValidationError", "status": 422}}]},
        {"name": "non-strict: a connector type the spec does not list goes through",
         "setup": {"seed": "customer", "strict": False, "clients": admin},
         "steps": [{"client": "a", "call": "connectors.create_connector",
                    "args": {"location_id": "{location_id}", "wait": False,
                             "body": {"name": "x", "type": "examplepbx", "config": {"host": "pbx.example.com"}}},
                    "expect": {"ok": True}}]},
        {"name": "strict: an unknown query parameter is refused (400)",
         "setup": {"seed": "customer"},
         "steps": [{"call": "raw", "args": {"method": "GET", "path": "/calls", "query": {"page_size": "10"}},
                    "expect": {"status": 400}}]},
        {"name": "non-strict: an unknown query parameter is ignored",
         "setup": {"seed": "customer", "strict": False},
         "steps": [{"call": "raw", "args": {"method": "GET", "path": "/calls", "query": {"page_size": "10"}},
                    "expect": {"status": 200}}]},
        {"name": "strict: an unknown body field is refused (422)",
         "setup": {"seed": "customer"},
         "steps": [{"call": "raw", "args": {"method": "PATCH", "path": "/locations/{location_id}/insights-hub/config",
                                            "body": {"monitor_all_numbers": False, "zzz": 1}}, "expect": {"status": 422}}]},
        {"name": "non-strict: an unknown body field is ignored",
         "setup": {"seed": "customer", "strict": False},
         "steps": [{"call": "raw", "args": {"method": "PATCH", "path": "/locations/{location_id}/insights-hub/config",
                                            "body": {"monitor_all_numbers": False, "zzz": 1}}, "expect": {"status": 200}}]},
        {"name": "connector ends in error, then a re-run with the outcome active completes",
         "setup": {"seed": "customer", "clients": admin},
         "steps": [{"knob": "connector_outcome", "args": {"value": "error"}},
                   {"client": "a", "call": "accounts.add_team", "args": {"company_id": "{company_id}", "team": team, "connector": conn},
                    "expect": {"error": "AccountError", "cause": "ConnectorError"}},
                   {"knob": "connector_outcome", "args": {"value": "active"}},
                   {"client": "a", "call": "accounts.add_team", "args": {"company_id": "{company_id}", "team": team, "connector": conn},
                    "expect": {"ok": True, "connector_status": "active"}}]},
        {"name": "sign-in answers mfa_required",
         "setup": {"seed": "none"},
         "steps": [{"knob": "fail_next", "args": {"sign_in": "mfa_required"}},
                   {"client": "a", "call": "login", "args": {}, "expect": {"error": "MfaRequiredError"}}],
         "expect": {"auth_log": ["login"], "requests": 0}},
        {"name": "sign-in answers password_expired",
         "setup": {"seed": "none"},
         "steps": [{"knob": "fail_next", "args": {"sign_in": "password_expired"}},
                   {"client": "a", "call": "login", "args": {}, "expect": {"error": "PasswordExpiredError"}}]},
        {"name": "sign-in answers invalid_credentials (401)",
         "setup": {"seed": "none"},
         "steps": [{"knob": "fail_next", "args": {"sign_in": "invalid_credentials"}},
                   {"client": "a", "call": "login", "args": {}, "expect": {"error": "AuthError", "status": 401}}]},
        {"name": "a person sees only their own calls; a manager sees the team's",
         "setup": {"seed": "customer+calls", "clients": {"a": {"role": "user", "as_user": "{email:base.user11}"},
                                                         "b": {"role": "user", "as_user": "{email:dana.cho}"}}},
         "steps": [{"client": "a", "call": "conversations.calls", "args": {}, "expect": {"ok": True, "count": 1}},
                   {"client": "b", "call": "conversations.calls", "args": {}, "expect": {"ok": True, "count": 2}}]},
    ]
    import sys as _sys
    _sys.path.insert(0, str(HERE / "tests" / "unit"))
    from behaviour_runner import check  # noqa: E402
    for sc in scenarios:
        check(sc)
    return scenarios


def main() -> None:
    files = {
        "delivery_key_vectors.json": delivery_vectors(),
        "canonical_vectors.json": canonical_vectors(),
        "retry_after_vectors.json": retry_after_vectors(),
        "after_call_parse_vectors.json": parse_vectors(),
        "fake_strictness_vectors.json": strictness_vectors(),
        "path_argument_vectors.json": path_vectors(),
        "line_vectors.json": line_vectors(),
        "fake_behaviour_vectors.json": behaviour_vectors(),
    }
    dirs = [OUT] + [pathlib.Path(a) for a in sys.argv[1:]]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (d / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    counts = (HERE / "tests" / "unit" / "test_request_counts.py").read_text().split("\n\n\ndef _spec")[0]
    for d in dirs[1:]:
        (d / "request_counts_reference.py.txt").write_text(counts + "\n", encoding="utf-8")
        (d / "SHARED_VECTORS_VERSION").write_text("4\n", encoding="utf-8")
    for name, data in files.items():
        print(f"{name}: {len(data)} entries")


if __name__ == "__main__":
    main()
