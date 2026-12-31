"""The analysis layer: trends (level 1, counts only) and call_facts (level 2, no free text), against the fake as
a manager and as a Base User, with several days and teams. Planted sentinels in summaries, names, numbers,
key points and tasks must never appear in any result."""
from __future__ import annotations

import json
import re
import threading
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from intelligence_cloud.connector import policy
from intelligence_cloud.connector.tools.analysis import compare_totals, periods

from .conftest import World

SENTINELS = ["SENTINEL-SUMMARY", "SENTINEL-CALLER", "SENTINEL-CALLEE", "5550009999", "0009999", "SENTINEL-KP",
             "SENTINEL-TASK", "SENTINEL-ACTION", "SENTINEL-HIGHLIGHT"]
FORBIDDEN_FIELDS = {"summary", "caller_name", "caller_number", "callee_name", "callee_number", "key_points",
                    "tasks", "title", "description", "name", "number", "transcript", "text", "url", "user_id",
                    "agent", "caller", "callee", "highlights", "top_highlight"}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TODAY = date.today()


def ok(result):
    data, is_error = result
    assert not is_error, data
    return data


def err(result):
    data, is_error = result
    assert is_error, data
    return data["error"]


def keys_of(value, out=None):
    out = set() if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(k)
            keys_of(v, out)
    elif isinstance(value, list):
        for v in value:
            keys_of(v, out)
    return out


def assert_clean(result, level):
    text = json.dumps(result)
    for s in SENTINELS:
        assert s not in text, s
    assert not (keys_of(result) & FORBIDDEN_FIELDS), keys_of(result) & FORBIDDEN_FIELDS
    if level == 1:
        assert not UUID.search(text)  # no call id, no team id, no link


class AnalysisWorld(World):
    """Two teams; calls on several days (today, 3, 10, 20 and 40 days ago) with varied direction, status,
    sentiment and topics; sentinels planted in every free-text and identity field."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path, teams=2, calls=0)
        self.api.filter_dates = True
        self.api._insights = {}
        t1, t2 = (t.location_id for t in self.seeded.customer.teams)
        self.team_names = [t.name for t in self.seeded.customer.teams]
        self.plan = [(0, t1, 4), (0, t2, 2), (3, t1, 3), (10, t2, 5), (20, t1, 2), (40, t1, 6)]
        for days_ago, lid, n in self.plan:
            self.api.seed_calls(n, location_id=lid, day=TODAY - timedelta(days=days_ago))
        directions = ["inbound", "outbound", "missed"]
        sentiments = ["positive", "neutral", "negative", None]
        for i, row in enumerate(self.api._call_rows):
            row.update(call_type=directions[i % 3], sentiment=sentiments[i % 4],
                       status="missed" if i % 3 == 2 else "completed",
                       summary="SENTINEL-SUMMARY", caller_name="SENTINEL-CALLER 5550009999",
                       caller_number="+15550009999", callee_name="SENTINEL-CALLEE",
                       highlights=["SENTINEL-HIGHLIGHT"], top_highlight="SENTINEL-HIGHLIGHT")
            d = self.api._call_details[row["id"]]
            d.update(row)
            d["analysis"]["summary"].update(text="SENTINEL-SUMMARY", key_points=["SENTINEL-KP"],
                                            action_items=["SENTINEL-ACTION"])
            d["analysis"]["topics"] = [{"name": "Billing" if i % 2 else "Service"}]
            d["tasks"] = [{"id": t["id"], "title": "SENTINEL-TASK", "status": "pending"} for t in d.get("tasks", [])]
        for a in self.api._alert_rows:
            a.update(summary="SENTINEL-SUMMARY", caller_name="SENTINEL-CALLER", caller_number="+15550009999")
        for t in self.api._task_rows:
            t["title"] = "SENTINEL-TASK"
        self.into_the_past()

    def into_the_past(self):
        """Calls are seeded at a fixed hour. When that is still ahead of the clock today, squeeze every day's calls into
        the part of the day that has passed: each call stays on its day and in its order, so a test means the same at
        any time of day. Call it after seeding more."""
        def at(value):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
        rows = list({id(r): r for r in (*self.api._call_rows, *self.api._call_details.values(),
                                        *self.api._alert_rows)}.values())
        now = datetime.now().astimezone()
        if max(at(r["call_date"]) for r in rows) < now:
            return
        passed = (now - now.replace(hour=0, minute=0, second=0, microsecond=0)) / timedelta(days=1)
        for r in rows:
            when = at(r["call_date"])
            midnight = when.replace(hour=0, minute=0, second=0, microsecond=0)
            r["call_date"] = (midnight + (when - midnight) * passed).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def total_within(self, days):
        return sum(n for ago, _, n in self.plan if ago < days)


@pytest.fixture
def aw(tmp_path):
    w = AnalysisWorld(tmp_path)
    assert w.login() == 0, w.output()
    return w


def test_both_tools_are_in_strict_mode(aw):
    names = [t.name for t in aw.connector().tools]
    assert "trends" in names and "call_facts" in names


# ---------------------------------------------------------------------------------------------- level 1

def test_trends_counts_by_day(aw):
    data = ok(aw.connector().call("trends"))
    assert data["unit"] == "calls" and data["split"] == "none"
    assert data["total"] == aw.total_within(28)
    assert len(data["buckets"]) in (28, 29)  # 28 days back from now, by local date
    assert data["buckets"][0]["period"] == TODAY.isoformat() and data["buckets"][0]["total"] == 6
    assert sum(b["total"] for b in data["buckets"]) == data["total"]
    assert data["coverage"]["complete"] is True and data["coverage"]["method"] == "counts"
    assert "untrusted_content" not in data
    assert_clean(data, 1)


@pytest.mark.parametrize("split", ["team", "status", "sentiment"])
def test_trends_splits(aw, split):
    data = ok(aw.connector().call("trends", {"split": split, "by": "week"}))
    shown = [p["count"] for p in data["totals"]]
    assert sum(n for n in shown if isinstance(n, int)) == data["total"] <= aw.total_within(28)
    assert all(n in ("<3", 0) or n >= 3 for n in shown)  # small cells hidden
    for b in data["buckets"]:
        assert b["total"] == sum(c["count"] for c in b["counts"] if isinstance(c["count"], int))
    assert all(re.fullmatch(r"\d{4}-W\d{2}", b["period"]) for b in data["buckets"])
    keys = {p["key"] for p in data["totals"]}
    expected = {"team": set(aw.team_names), "status": {"completed", "missed", "other"},
                "sentiment": {"positive", "neutral", "negative", "none", "other"}}[split]
    assert keys <= expected and keys
    assert_clean(data, 1)


def test_trends_split_by_alert_counts_alerts_and_is_marked(aw):
    data = ok(aw.connector().call("trends", {"split": "alert"}))
    assert data["unit"] == "calls with this alert" and data["untrusted_content"] is True
    calls_with_alert = len({a["call_id"] for a in aw.api._alert_rows
                            if datetime.fromisoformat(a["call_date"].replace("Z", "+00:00"))
                            > datetime.now(timezone.utc) - timedelta(days=28)})
    [total] = data["totals"]
    assert total["key"] == "Upset Customer"
    shown = sum(c["count"] for b in data["buckets"] for c in b["counts"] if isinstance(c["count"], int))
    assert total["count"] in (shown, "<3") and shown <= calls_with_alert
    assert_clean(data, 1)


def test_trends_split_by_topic_reads_the_insights_hub_per_period(aw):
    aw.api.reset_log()
    data = ok(aw.connector().call("trends", {"split": "topic", "by": "week", "since": _ago(14), "until": _ago(0)}))
    assert data["untrusted_content"] is True
    assert {p["key"] for p in data["totals"]} <= {"Billing", "Service"}
    assert data["total"] == sum(p["count"] for p in data["totals"] if isinstance(p["count"], int))
    assert data["total"] <= aw.total_within(14)
    assert data["coverage"]["requests"] == len(data["buckets"]) == aw.api.count("GET", "/insights/dashboard")
    assert_clean(data, 1)


def test_topic_trends_refuse_too_many_periods(aw):
    e = err(aw.connector().call("trends", {"split": "topic", "since": _ago(60), "until": _ago(0)}))
    assert e["code"] == "invalid_argument" and "by=week" in e["message"]


def test_a_base_user_gets_their_own_counts_and_no_topics(tmp_path):
    w = AnalysisWorld(tmp_path)
    assert w.login(w.user) == 0
    c = w.connector()
    data = ok(c.call("trends"))
    assert 0 < data["total"] < w.total_within(28)
    assert err(c.call("trends", {"split": "topic", "by": "week"}))["code"] == "forbidden"
    facts = ok(c.call("call_facts", {"since": _ago(31), "until": _ago(0)}))
    assert 0 < facts["count"] < w.total_within(31)
    assert_clean(data, 1)
    assert_clean(facts, 2)


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


def test_compare_with_the_previous_window(aw):
    data = ok(aw.connector().call("trends", {"since": _ago(14), "until": _ago(0), "compare": True}))
    cmp_ = data["compare"]
    assert data["total"] == aw.total_within(14)
    assert cmp_["total"] == aw.total_within(28) - aw.total_within(14)
    by_key = {c["key"]: c for c in cmp_["change"]}
    for c in by_key.values():
        if c["previous"]:
            assert c["change_pct"] == round((c["current"] - c["previous"]) * 100.0 / c["previous"], 1)
        else:
            assert c["change_pct"] is None
    assert set(cmp_["rising"]) | set(cmp_["falling"]) <= set(by_key)
    assert_clean(data, 1)


def test_compare_arithmetic():
    out = compare_totals({"a": 10, "b": 5, "c": 3}, {"a": 5, "b": 10, "d": 2})
    rows = {c["key"]: c for c in out["change"]}
    assert rows["a"] == {"key": "a", "current": 10, "previous": 5, "change_pct": 100.0}
    assert rows["b"]["change_pct"] == -50.0 and rows["c"]["change_pct"] is None
    assert rows["d"] == {"key": "d", "current": 0, "previous": 2, "change_pct": -100.0}
    assert out["rising"] == ["a", "c"] and out["falling"] == ["b", "d"]
    empty = compare_totals({"a": 4}, {})
    assert empty["change"] == [{"key": "a", "current": 4, "previous": 0, "change_pct": None}]
    assert empty["rising"] == ["a"] and empty["falling"] == []
    assert compare_totals({}, {}) == {"change": [], "rising": [], "falling": []}


def test_compare_with_an_empty_previous_window(aw):
    data = ok(aw.connector().call("trends", {"since": _ago(30), "until": _ago(0), "compare": True}))
    # nothing was seeded 31 to 60 days ago except the 40-days-ago calls
    assert data["compare"]["total"] == 6


@pytest.mark.parametrize("args", [
    {"since": _ago(93), "until": _ago(0)}, {"since": _ago(1), "until": _ago(2)}, {"by": "month"},
    {"split": "caller"}, {"split": "agent"}, {"compare": "yes"}, {"user": "x"}, {"caller": "x"},
    {"number": "5550009999"}, {"team": "No Such Team"}, {"since": "2026-11-01"},
])
def test_trends_refusals(aw, args):
    assert err(aw.connector().call("trends", args))["code"] == "invalid_argument"


def test_no_parameter_can_break_down_by_person():
    from intelligence_cloud.connector.tools.analysis import SPLITS, TOOLS
    assert set(SPLITS) == {"none", "team", "status", "sentiment", "topic", "alert"}
    for t in TOOLS:
        assert not set(t.params) & {"user", "agent", "caller", "callee", "number", "person", "user_id", "search"}

# ---------------------------------------------------------------------------------------------- level 2

def test_call_facts_rows(aw):
    data = ok(aw.connector().call("call_facts", {"since": _ago(31), "until": _ago(0)}))
    assert data["count"] == aw.total_within(31) and data["truncated"] is False and data["next_until"] is None
    row = data["rows"][0]
    assert set(row) == {"id", "start", "team_id", "team", "direction", "status", "duration_seconds", "sentiment",
                        "task_count", "alerts", "link"}
    assert row["team"] in aw.team_names and row["link"].endswith(row["id"])
    alerting = {a["call_id"] for a in aw.api._alert_rows}
    for r in data["rows"]:
        assert r["alerts"] == (["Upset Customer"] if r["id"] in alerting else [])
    assert data["alerts_complete"] is True and data["untrusted_content"] is True
    assert_clean(data, 2)


def test_call_facts_without_alerts_is_not_marked(aw):
    data = ok(aw.connector().call("call_facts", {"alerts": False}))
    assert "untrusted_content" not in data and all(r["alerts"] == [] for r in data["rows"])
    assert_clean(data, 2)


def test_call_facts_pages_by_next_until(aw):
    c = aw.connector()
    first = ok(c.call("call_facts", {"since": _ago(31), "until": _ago(0), "limit": 5}))
    assert first["count"] == 5 and first["truncated"] is True and first["next_until"]
    second = ok(c.call("call_facts", {"since": _ago(31), "until": first["next_until"], "limit": 500}))
    ids = [r["id"] for r in first["rows"]] + [r["id"] for r in second["rows"]]
    assert len(set(ids)) >= aw.total_within(31) - 1  # the boundary row may repeat


@pytest.mark.parametrize("args", [{"limit": 501}, {"limit": 0}, {"since": _ago(32), "until": _ago(0)},
                                  {"day": "2026-13-01"}, {"day": TODAY.isoformat(), "since": _ago(1)},
                                  {"alerts": 1}, {"search": "x"}])
def test_call_facts_refusals(aw, args):
    assert err(aw.connector().call("call_facts", args))["code"] == "invalid_argument"


def test_call_facts_budget_and_per_request_cap(aw):
    c = aw.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    c.budget.spend(uid, "facts", policy.DAILY_FACT_ROWS - 3)
    data = ok(c.call("call_facts", {"since": _ago(31), "until": _ago(0)}))
    assert 1 <= data["count"] <= 3 and data["truncated"] is True
    assert data["budget_left_today"]["fact_rows_left"] == 3 - data["count"]
    c.budget.spend(uid, "facts", 3)
    assert err(c.call("call_facts"))["code"] == "budget_exhausted"

def test_parallel_fact_requests_stay_within_the_budget(aw):
    import time
    inner = aw.transport

    class Slow(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/calls"):
                time.sleep(0.05)
            return inner.handle_request(r)
    c = aw.connector(transport=Slow())
    ok(c.call("whoami"))
    uid = c._me.user_id
    c.budget.spend(uid, "facts", policy.DAILY_FACT_ROWS - 10)
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        c.call("call_facts", {"since": _ago(31), "until": _ago(0), "limit": 10}))) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    rows = sum(d["count"] for d, e in results if not e)
    assert rows <= 10
    assert c.budget.usage(uid, "facts").used <= policy.DAILY_FACT_ROWS


def test_a_failed_analysis_call_is_charged_only_what_it_read(aw):
    c = aw.connector()
    ok(c.call("whoami"))
    uid = c._me.user_id
    before = {k: c.budget.usage(uid, k).used for k in ("analysis", "scanned", "facts")}
    aw.api.fail_next(404, path="/calls")
    err(c.call("call_facts"))
    after = {k: c.budget.usage(uid, k).used for k in before}
    assert after == dict(before, analysis=before["analysis"] + 1)  # the one failed read; no rows, no facts


def test_call_facts_request_count(aw):
    c = aw.connector()
    ok(c.call("whoami"))
    aw.api.reset_log()
    data = ok(c.call("call_facts", {"since": _ago(31), "until": _ago(0), "limit": 500}))
    assert data["coverage"]["requests"] == aw.api.count("GET", "/calls") + aw.api.count("GET", "/alerts") == 2


def test_periods_cover_the_window():
    since = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
    until = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
    days = periods(since, until, "day")
    assert days[0][2] == until and days[-1][1] == since
    weeks = periods(since, until, "week")
    assert all(re.fullmatch(r"\d{4}-W\d{2}", p[0]) for p in weeks) and len(weeks) in (3, 4)
