"""Fourth review: order never reveals a hidden count, sentiment detail, consistency flags, alert-count
mismatches, per-window alert caps, one plan per call and a hard read guard, topic slivers, defaults that fit,
what a topic or alert total means, one teams read per call, and period boundaries across a daylight-saving
change."""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone
import httpx
import pytest

from intelligence_cloud.connector import budget as budgets
from intelligence_cloud.connector import policy
from intelligence_cloud.connector.errors import ConnectorError
from intelligence_cloud.connector.tools import analysis
from intelligence_cloud.connector.tools.registry import Allowance

from .conftest import World
from .test_analysis import AnalysisWorld, _ago, err, ok

NOW = datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def aw(tmp_path):
    w = AnalysisWorld(tmp_path)
    assert w.login() == 0
    return w


class Adjust(httpx.BaseTransport):
    """Adds ``calls`` to every unfiltered call count and ``alerts`` to every alert count (limit=1 reads)."""

    def __init__(self, inner, calls=0, alerts=0):
        self.inner, self.calls, self.alerts = inner, calls, alerts

    def handle_request(self, r):
        resp = self.inner.handle_request(r)
        q = r.url.params
        if q.get("limit") != "1":
            return resp
        if r.url.path.endswith("/calls") and "sentiment" not in q and "status" not in q:
            body = json.loads(resp.read())
            body["data"]["summary"]["total_calls"] += self.calls
            return httpx.Response(resp.status_code, json=body)
        if r.url.path.endswith("/alerts") and self.alerts:
            body = json.loads(resp.read())
            body["data"]["summary"]["total"] += self.alerts
            return httpx.Response(resp.status_code, json=body)
        return resp


# ---------------------------------------------------------------------------------------------- 1. order

def test_two_results_differing_only_in_hidden_values_are_identical():
    a = {"d1": {"A": 1, "B": 2, "C": 7, "D": 0}, "d2": {"A": 2, "B": 1, "C": 3}}
    b = {"d1": {"A": 2, "B": 1, "C": 7, "D": 0}, "d2": {"A": 1, "B": 2, "C": 3}}
    out_a = analysis.present(a, ["d1", "d2"], suppress=True)
    out_b = analysis.present(b, ["d1", "d2"], suppress=True)
    assert json.dumps(out_a) == json.dumps(out_b)
    # hidden cells come together, ordered by key, between the shown counts of 3 and above and 0
    assert [c["key"] for c in out_a["buckets"][0]["counts"]] == ["C", "A", "B", "D"]
    ca = analysis.compare_totals({"A": "<3", "B": "<3", "C": 9}, {"A": 5, "B": 4, "C": 3})
    cb = analysis.compare_totals({"B": "<3", "A": "<3", "C": 9}, {"A": 5, "B": 4, "C": 3})
    assert json.dumps(ca) == json.dumps(cb) and [c["key"] for c in ca["change"]] == ["C", "A", "B"]


# ---------------------------------------------------------------------------------------------- 2. detail

def test_sentiment_detail_returns_the_eight_bands_and_negative_is_their_sum(aw):
    for r in aw.api._call_rows:
        r.update(sentiment="positive", sentiment_label=None)  # only the calls below are negative
    ids = aw.api.seed_calls(12, location_id=aw.team.location_id, day=date.today())
    fine = ["crisis"] * 3 + ["very_negative"] * 4 + ["below_neutral"] * 3 + ["positive"] * 2
    for cid, band in zip(ids, fine):
        row = next(r for r in aw.api._call_rows if r["id"] == cid)
        three = analysis.SENTIMENT_ROW[band]
        row.update(sentiment=None if three == "none" else three, sentiment_label=band)
    start = datetime.combine(date.today(), datetime.min.time()).astimezone()
    args = {"split": "sentiment", "by": "day", "since": start.isoformat(),
            "until": (start + timedelta(days=1)).isoformat()}
    c = aw.connector()
    plain = ok(c.call("trends", args))
    detail = ok(c.call("trends", dict(args, detail=True)))
    p = {t["key"]: t["count"] for t in plain["totals"]}
    d = {t["key"]: t["count"] for t in detail["totals"]}
    assert d["crisis"] == 3 and d["very_negative"] == 4 and d["below_neutral"] == 3  # separately
    family = sum(v for k, v in d.items() if k in analysis.NEGATIVE_FAMILY and isinstance(v, int))
    assert p["negative"] == family == 10
    assert "crisis" not in p and "negative" not in d
    assert plain["totals"] != detail["totals"]


# ---------------------------------------------------------------------------------------------- 3. consistency

@pytest.mark.parametrize("extra", [3, -3])
def test_keys_that_do_not_match_the_total_are_flagged_both_ways(aw, extra):
    if extra < 0:
        aw.api.seed_calls(6, location_id=aw.team.location_id, day=date.today())
        aw.into_the_past()
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    data = ok(aw.connector(transport=Adjust(aw.transport, calls=extra)).call(
        "trends", {"split": "status", "by": "day", "since": midnight.isoformat(), "until": _ago(0)}))  # one period, never empty
    cov = data["coverage"]
    assert cov["consistent"] is False and cov["complete"] is False
    assert cov["difference"] == extra * len(data["buckets"])
    keys = {t["key"] for t in data["totals"]}
    assert ("other" in keys) is (extra > 0)


def test_matching_keys_are_consistent(aw):
    cov = ok(aw.connector().call("trends", {"split": "status", "by": "week"}))["coverage"]
    assert cov["consistent"] is True and cov["complete"] is True and cov["difference"] == 0


# ---------------------------------------------------------------------------------------------- 4/5. alerts

def test_an_alert_count_that_disagrees_with_the_rows_is_incomplete(aw):
    data = ok(aw.connector(transport=Adjust(aw.transport, alerts=2)).call(
        "trends", {"split": "alert", "since": _ago(31), "until": _ago(0)}))
    cov = data["coverage"]
    assert cov["complete"] is False and cov["reason"] == "count_mismatch" and cov["difference"] == 2


def test_each_alert_window_has_its_own_cap(aw, monkeypatch):
    n = len([a for a in aw.api._alert_rows
             if datetime.fromisoformat(a["call_date"].replace("Z", "+00:00")) > NOW - timedelta(days=31)])
    monkeypatch.setattr(policy, "ALERT_SCAN_ROWS", n)  # each window fits on its own; both together would not
    data = ok(aw.connector().call("trends", {"split": "alert", "since": _ago(31), "until": _ago(0),
                                             "compare": True}))
    assert data["compare"]["available"] is True
    monkeypatch.setattr(policy, "ALERT_SCAN_ROWS", n - 1)
    e = err(aw.connector().call("trends", {"split": "alert", "since": _ago(31), "until": _ago(0)}))
    assert f"more than the {n - 1} one trend reads per window" in e["message"]


def test_the_alert_refusal_names_the_daily_budget_when_that_is_the_limit(aw):
    c = aw.connector()
    ok(c.call("whoami"))
    c.budget.spend(c._me.user_id, "scanned", policy.DAILY_SCANNED_ROWS - 1)
    e = err(c.call("trends", {"split": "alert", "since": _ago(31), "until": _ago(0)}))
    assert "left in today's budget" in e["message"]


# ---------------------------------------------------------------------------------------------- 6. one plan, hard guard

def test_the_window_is_computed_once_per_call(aw, monkeypatch):
    calls = []
    real = analysis.window

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)
    monkeypatch.setattr(analysis, "window", counting)
    ok(aw.connector().call("trends", {}))
    assert len(calls) == 1


def test_a_plan_made_before_midnight_is_the_one_that_runs(aw, monkeypatch):
    """The reservation and the run use the same window even if the clock moves between them."""
    times = iter([datetime(2026, 11, 29, 23, 59, 59, tzinfo=timezone.utc).astimezone(),
                  datetime(2026, 11, 30, 0, 0, 1, tzinfo=timezone.utc).astimezone()])
    real = analysis.make_plan
    monkeypatch.setattr(analysis, "make_plan", lambda args, teams, team_id=None, now=None:
                        real(args, teams, team_id, now=lambda: next(times)))
    data = ok(aw.connector().call("trends", {}))
    assert data["coverage"]["requests"] == len(data["buckets"])


def test_the_meter_refuses_any_read_beyond_the_reservation():
    allowance = Allowance(items=0, budget={budgets.ANALYSIS: 2})
    meter = analysis.Meter(allowance)
    meter.request()
    meter.request()
    with pytest.raises(ConnectorError) as e:
        meter.request()
    assert e.value.code == "over_plan" and meter.requests == 2


def test_short_pages_stop_honestly_at_the_reserved_reads(tmp_path):
    w = World(tmp_path, teams=1, calls=0)
    assert w.login() == 0
    inner = w.transport
    n = [0]

    class OneRowPages(httpx.BaseTransport):
        def handle_request(self, r):
            if not r.url.path.endswith("/calls"):
                return inner.handle_request(r)
            n[0] += 1
            row = {"id": str(uuid.uuid4()), "call_date": (NOW - timedelta(seconds=n[0])).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "call_type": "inbound", "status": "completed"}
            return httpx.Response(200, json={"data": {"calls": [row], "summary": {"total_calls": 1}},
                                             "meta": {"has_more": True, "next_cursor": str(n[0])}})
    c = w.connector(transport=OneRowPages())
    ok(c.call("whoami"))
    c.budget.spend(c._me.user_id, "analysis", policy.DAILY_ANALYSIS_READS - 5)
    d = ok(c.call("call_facts", {"alerts": False, "limit": 500}))
    assert d["truncated"] is True and d["coverage"]["reason"] == "read_budget" and n[0] == 5


# ---------------------------------------------------------------------------------------------- 7. topic slivers

def test_a_sliver_period_is_merged_into_its_neighbour():
    base = datetime(2026, 11, 2, tzinfo=timezone.utc)
    ranges = [("d3", base + timedelta(days=2), base + timedelta(days=2, microseconds=500_000)),
              ("d2", base + timedelta(days=1), base + timedelta(days=2)),
              ("d1", base + timedelta(days=1) - timedelta(seconds=1), base + timedelta(days=1))]
    merged = analysis.topic_ranges(ranges)
    assert [r[0] for r in merged] == ["d2"]
    assert merged[0][1] == base + timedelta(days=1) - timedelta(seconds=1)
    assert merged[0][2] == base + timedelta(days=2, microseconds=500_000)


def test_a_topic_trend_with_a_sliver_does_not_fail(aw):
    midnight = datetime.combine(date.today(), datetime.min.time()).astimezone()
    args = {"split": "topic", "by": "day", "since": (midnight - timedelta(days=3)).isoformat(),
            "until": (midnight + timedelta(milliseconds=500)).isoformat()}
    data = ok(aw.connector().call("trends", args))
    assert data["buckets"][0]["period"] == date.today().isoformat()


# ---------------------------------------------------------------------------------------------- 8/9/10

@pytest.mark.parametrize("split", ["status", "sentiment", "team"])
def test_plain_calls_fit_and_say_which_period_was_used(aw, split):
    data = ok(aw.connector().call("trends", {"split": split}))
    assert data["by"] == "week" and data["by_default"] is True


def test_an_explicit_period_is_kept(aw):
    data = ok(aw.connector().call("trends", {"split": "none", "by": "day"}))
    assert data["by"] == "day" and data["by_default"] is False


@pytest.mark.parametrize("split", ["alert", "topic"])
def test_topic_and_alert_totals_say_what_they_mean(aw, split):
    data = ok(aw.connector().call("trends", {"split": split, "by": "week"}))
    assert "counts twice" in data["total_meaning"] and isinstance(data["distinct_calls"], int)


def test_a_trend_reads_the_teams_once(aw):
    inner = aw.transport
    seen = []

    class Count(httpx.BaseTransport):
        def handle_request(self, r):
            seen.append(r.url.path)
            return inner.handle_request(r)
    c = aw.connector(transport=Count())
    ok(c.call("whoami"))
    seen.clear()
    ok(c.call("trends", {"split": "team", "by": "week"}))
    assert sum(1 for p in seen if p.endswith("/locations")) == 1


# ---------------------------------------------------------------------------------------------- 11. boundaries

@pytest.fixture
def new_york(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_period_boundaries_across_a_daylight_saving_change(tmp_path, new_york):
    """Calls exactly at each local midnight, one second either side, and at the window edges, from
    2026-10-28 to 2026-11-04 (clocks go back on 2026-11-01): bucket sums equal the window total, and the
    comparison never counts the ``since`` instant twice."""
    w = World(tmp_path, teams=1, calls=0)
    w.api.filter_dates = True
    assert w.login() == 0
    lid = w.team.location_id
    since = datetime(2026, 10, 28).astimezone()
    until = datetime(2026, 11, 4).astimezone()
    instants = [since - timedelta(seconds=1), since, until - timedelta(seconds=1), until]
    d = date(2026, 10, 27)
    while d <= date(2026, 11, 5):
        m = datetime.combine(d, datetime.min.time()).astimezone()
        instants += [m - timedelta(seconds=1), m, m + timedelta(seconds=1)]
        d += timedelta(days=1)
    rows = []
    for when in sorted(set(instants), reverse=True):
        rows.append({"id": str(uuid.uuid4()), "location_id": lid, "call_type": "inbound", "status": "completed",
                     "call_date": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    w.api._call_rows[:0] = rows
    for r in rows:
        w.api._call_details[r["id"]] = dict(r)

    def between(a: datetime, b: datetime) -> int:
        return sum(1 for x in set(instants) if a <= x < b)
    c = w.connector()
    data = ok(c.call("trends", {"since": since.isoformat(), "until": until.isoformat(), "by": "day",
                                "compare": True}))
    assert len(data["buckets"]) == 7
    assert sum(b["total"] for b in data["buckets"]) == data["total"] == between(since, until)
    for b in data["buckets"]:
        start = datetime.combine(date.fromisoformat(b["period"]), datetime.min.time()).astimezone()
        end = datetime.combine(date.fromisoformat(b["period"]) + timedelta(days=1), datetime.min.time()).astimezone()
        assert b["total"] == between(max(start, since), min(end, until)), b["period"]
    prev_since = since - (until - since)
    assert data["compare"]["total"] == between(prev_since, since)  # the ``since`` instant belongs to the current
    weekly = ok(c.call("trends", {"since": since.isoformat(), "until": until.isoformat(), "by": "week"}))
    assert sum(b["total"] for b in weekly["buckets"]) == between(since, until)
    assert os.environ["TZ"] == "America/New_York"
