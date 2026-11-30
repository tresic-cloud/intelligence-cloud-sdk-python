"""The analysis layer: trends and call facts, with no free text and no identities.

**Level 1, ``trends``** (counts only): calls (or alerts) by day or ISO week over up to 92 days, split by one of
team, direction, status, sentiment, topic or alert name, optionally compared with the previous window of the
same length. It never returns a call id, a name, a number or any text other than team, topic and alert names
and the API's own enum values. There is no split by person, agent, caller or callee, and no parameter that
could produce one.

**Level 2, ``call_facts``**: one row per call over up to 31 days: id, start time, team, direction, status,
duration, sentiment, task count, alert names and the app link, for joining with data the person already has.
No summary, key points, task text, names or numbers (not even masked). Topics are not included: they need one
detail read per call, which a 500-row request would turn into 500 requests.

**Cost.** Both read the call list (and the alert list for alert names) 100 rows a page, in windows of at most
31 days, newest first. One tool call reads at most ``SCAN_PER_REQUEST`` rows; topic trends read the Insights
Hub once per period, at most ``TOPIC_BUCKET_REQUESTS`` times. When a cap, the daily budget, a rate limit or a
failure stops a scan, the result says so (``coverage.truncated``) and from when the counts are complete
(``coverage.covered_since``). The SDK already waits out short 429s; a longer one ends the scan.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from ...conversations import _parse_time
from ...errors import ApiError, AuthError
from .. import budget as budgets
from .. import policy
from .common import bad, day_arg, iso
from .registry import ANALYSIS, SCALAR, Allowance, Output, ToolSpec

SPLITS = ("none", "team", "direction", "status", "sentiment", "topic", "alert")
BY = ("day", "week")
CHUNK_DAYS = 31


# ---------------------------------------------------------------------------------------------- windows

def parse_when(value: str, name: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise bad(f"{name}: an RFC 3339 date-time with a time zone.") from None
    if dt.tzinfo is None:
        raise bad(f"{name}: an RFC 3339 date-time with a time zone.")
    return dt


def window(args: Dict[str, Any], max_days: int, default_days: int,
           now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Tuple[datetime, datetime]:
    day = day_arg(args.get("day")) if "day" in args else None
    if day is not None:
        start = datetime.combine(day, datetime.min.time()).astimezone()
        return start, datetime.combine(day + timedelta(days=1), datetime.min.time()).astimezone()
    until = parse_when(args["until"], "until") if args.get("until") else now()
    since = parse_when(args["since"], "since") if args.get("since") else until - timedelta(days=default_days)
    if until <= since:
        raise bad("until: must be after since.")
    if until - since > timedelta(days=max_days):
        raise bad(f"since/until: the window is at most {max_days} days.")
    return since, until


def chunks(since: datetime, until: datetime, days: int = CHUNK_DAYS) -> Iterator[Tuple[datetime, datetime]]:
    """[since, until) in pieces of at most ``days`` days, newest first (the API's window limit)."""
    end = until
    while end > since:
        start = max(since, end - timedelta(days=days))
        yield start, end
        end = start


def period_of(dt: datetime, by: str) -> str:
    d = dt.astimezone().date()
    if by == "week":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    return d.isoformat()


def periods(since: datetime, until: datetime, by: str) -> List[Tuple[str, datetime, datetime]]:
    """Each period's label and its part of the window, newest first."""
    out: List[Tuple[str, datetime, datetime]] = []
    d: date = (until - timedelta(microseconds=1)).astimezone().date()
    first = since.astimezone().date()
    while d >= first:
        if by == "week":
            start_day = d - timedelta(days=d.weekday())
        else:
            start_day = d
        start = max(since, datetime.combine(start_day, datetime.min.time()).astimezone())
        end = min(until, datetime.combine((start_day + timedelta(days=7 if by == "week" else 1)),
                                          datetime.min.time()).astimezone())
        if end > start:
            out.append((period_of(start, by), start, end))
        d = start_day - timedelta(days=1)
    return out


# ---------------------------------------------------------------------------------------------- teams

def resolve_team(reads: Any, team: Optional[str]) -> Tuple[Optional[str], Dict[str, str]]:
    names = {t.location_id: t.name for t in reads.teams()}
    if team is None:
        return None, names
    want = team.strip().lower()
    for lid, name in names.items():
        if want in (lid.lower(), name.lower()):
            return lid, names
    raise bad("team: a team name or id from whoami.")


# ---------------------------------------------------------------------------------------------- scanning

@dataclass
class Scan:
    rows: List[Dict[str, Any]] = field(default_factory=list)
    scanned: int = 0
    requests: int = 0
    truncated: bool = False
    reason: Optional[str] = None
    oldest: Optional[datetime] = None  # the oldest row read, when the scan stopped early


def scan(page: Callable[..., Any], since: datetime, until: datetime, team_id: Optional[str], cap: int,
         keep: Callable[[Dict[str, Any]], Dict[str, Any]], stop_at: Optional[int] = None) -> Scan:
    """Read a list newest first, in windows of at most 31 days and pages of 100, keeping ``keep(row)`` of each
    row. Stops at ``cap`` rows read (truncated) or ``stop_at`` rows kept (not truncated if nothing is left)."""
    out = Scan()
    for start, end in chunks(since, until):
        cursor = None
        while True:
            if out.scanned >= cap:
                out.truncated, out.reason = True, "row_cap"
                return out
            if stop_at is not None and len(out.rows) >= stop_at:
                out.truncated, out.reason = True, "limit"
                return out
            size = min(policy.LIST_PAGE, cap - out.scanned,
                       (stop_at - len(out.rows)) if stop_at is not None else policy.LIST_PAGE)
            try:
                pg = page(start, end - timedelta(microseconds=1), team_id, cursor, size)
            except AuthError:
                raise
            except ApiError as exc:
                if out.requests == 0:
                    raise
                out.truncated = True
                out.reason = "rate_limited" if exc.status == 429 else "service_error"
                return out
            out.requests += 1
            for row in pg.items:
                out.scanned += 1
                when = _parse_time(row.get("call_date"))
                if when is not None and (out.oldest is None or when < out.oldest):
                    out.oldest = when
                out.rows.append(keep(row))
            if not pg.has_more or not pg.next_cursor:
                break
            cursor = pg.next_cursor
    if stop_at is not None and len(out.rows) >= stop_at:
        out.rows = out.rows[:stop_at]
    return out


def _call_keep(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": row.get("id"), "when": _parse_time(row.get("call_date")), "direction": row.get("call_type"),
            "status": row.get("status"), "duration": row.get("duration"),
            "sentiment": row.get("sentiment") if row.get("sentiment") in ("positive", "neutral", "negative") else None,
            "tasks": row.get("task_count"), "team_id": row.get("location_id")}


def _alert_keep(row: Dict[str, Any]) -> Dict[str, Any]:
    names = [k for k in row.get("keywords") or [] if isinstance(k, str)]
    return {"call_id": row.get("call_id"), "when": _parse_time(row.get("call_date")), "names": names}


# ---------------------------------------------------------------------------------------------- level 1: trends

def _keys(row: Dict[str, Any], split: str, teams: Dict[str, str]) -> List[str]:
    if split == "none":
        return ["calls"]
    if split == "team":
        return [teams.get(row.get("team_id") or "", "Another team")]
    if split == "direction":
        return [row.get("direction") or "unknown"]
    if split == "status":
        return [row.get("status") or "unknown"]
    if split == "sentiment":
        return [row.get("sentiment") or "none"]
    if split == "alert":
        return row.get("names") or []
    return []


def _count(rows: List[Dict[str, Any]], split: str, teams: Dict[str, str], by: str,
           labels: List[str]) -> Tuple[Dict[str, Dict[str, int]], Dict[str, int]]:
    buckets: Dict[str, Dict[str, int]] = {label: {} for label in labels}
    totals: Dict[str, int] = {}
    for row in rows:
        when = row.get("when")
        if when is None:
            continue
        label = period_of(when, by)
        if label not in buckets:
            continue
        for key in _keys(row, split, teams):
            buckets[label][key] = buckets[label].get(key, 0) + 1
            totals[key] = totals.get(key, 0) + 1
    return buckets, totals


def _pairs(counts: Dict[str, int]) -> List[Dict[str, Any]]:
    return [{"key": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def compare_totals(current: Dict[str, int], previous: Dict[str, int]) -> Dict[str, Any]:
    """Change per key; ``change_pct`` is None when the previous count was 0. Rising: higher than before
    (new keys included); falling: lower (gone keys included); each at most ``RISING_TOP``, largest first."""
    keys = sorted(set(current) | set(previous), key=lambda k: (-current.get(k, 0), k))
    change = []
    for k in keys:
        cur, prev = current.get(k, 0), previous.get(k, 0)
        pct = round((cur - prev) * 100.0 / prev, 1) if prev else None
        change.append({"key": k, "current": cur, "previous": prev, "change_pct": pct})
    rising = sorted((c for c in change if c["current"] > c["previous"]),
                    key=lambda c: (-(c["current"] - c["previous"]), c["key"]))
    falling = sorted((c for c in change if c["current"] < c["previous"]),
                     key=lambda c: (-(c["previous"] - c["current"]), c["key"]))
    return {"change": change, "rising": [c["key"] for c in rising[:policy.RISING_TOP]],
            "falling": [c["key"] for c in falling[:policy.RISING_TOP]]}


def _topic_counts(reads: Any, ranges: List[Tuple[str, datetime, datetime]],
                  team_id: Optional[str]) -> Tuple[Dict[str, Dict[str, int]], Dict[str, int], int]:
    buckets: Dict[str, Dict[str, int]] = {}
    totals: Dict[str, int] = {}
    for label, start, end in ranges:
        view = reads.topics(since=start.isoformat(), until=end.isoformat(), team=team_id)
        counts: Dict[str, int] = {}
        for t in view.topics:
            name, n = t.get("name"), t.get("call_count")
            if isinstance(name, str) and isinstance(n, int) and not isinstance(n, bool):
                counts[name] = counts.get(name, 0) + n
                totals[name] = totals.get(name, 0) + n
        buckets[label] = counts
    return buckets, totals, len(ranges)


def trends(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    since, until = window(args, policy.ANALYSIS_MAX_DAYS, 28)
    by, split = args.get("by", "day"), args.get("split", "none")
    compare = args.get("compare", False)
    team_id, teams = resolve_team(reads, args.get("team"))
    cur_periods = periods(since, until, by)
    labels = [p[0] for p in cur_periods]
    prev_since, prev_until = since - (until - since), since
    prev_periods = periods(prev_since, prev_until, by) if compare else []
    coverage: Dict[str, Any] = {"truncated": False, "reason": None, "scanned": 0, "requests": 0,
                                "covered_since": iso(since)}
    previous: Optional[Dict[str, Any]] = None
    unit = "alerts" if split == "alert" else "calls"
    if split == "topic":
        unit = "calls per topic"
        if len(cur_periods) + len(prev_periods) > policy.TOPIC_BUCKET_REQUESTS:
            raise bad(f"Topic trends read the Insights Hub once per period, at most {policy.TOPIC_BUCKET_REQUESTS} "
                      "times: use by=week, a shorter window, or no compare.")
        buckets, totals, n = _topic_counts(reads, cur_periods, team_id)
        coverage["requests"] += n
        if compare:
            _, prev_totals, n = _topic_counts(reads, prev_periods, team_id)
            coverage["requests"] += n
            previous = {"since": iso(prev_since), "until": iso(prev_until),
                        "total": sum(prev_totals.values()), "totals": _pairs(prev_totals), "truncated": False}
            previous.update(compare_totals(totals, prev_totals))
        used = 0
    else:
        cap = allowance.budget.get(budgets.SCANNED, 0)
        page = reads.alert_page if split == "alert" else reads.call_page
        keep = _alert_keep if split == "alert" else _call_keep
        cur = scan(page, since, until, team_id, cap, keep)
        buckets, totals = _count(cur.rows, split, teams, by, labels)
        coverage.update(truncated=cur.truncated, reason=cur.reason, scanned=cur.scanned, requests=cur.requests)
        if cur.truncated and cur.oldest is not None:
            coverage["covered_since"] = iso(cur.oldest)
        used = cur.scanned
        if compare:
            if cur.truncated:
                previous = {"since": iso(prev_since), "until": iso(prev_until), "total": None, "totals": [],
                            "truncated": True, "change": [], "rising": [], "falling": []}
            else:
                prev = scan(page, prev_since, prev_until, team_id, max(0, cap - used), keep)
                used += prev.scanned
                coverage["scanned"] += prev.scanned
                coverage["requests"] += prev.requests
                _, prev_totals = _count(prev.rows, split, teams, by, [p[0] for p in prev_periods])
                previous = {"since": iso(prev_since), "until": iso(prev_until), "total": sum(prev_totals.values()),
                            "totals": _pairs(prev_totals), "truncated": prev.truncated}
                previous.update(compare_totals(totals, prev_totals) if not prev.truncated
                                else {"change": [], "rising": [], "falling": []})
    data: Dict[str, Any] = {
        "since": iso(since), "until": iso(until), "by": by, "split": split, "unit": unit,
        "total": sum(totals.values()), "totals": _pairs(totals),
        "buckets": [{"period": label, "total": sum(buckets.get(label, {}).values()),
                     "counts": _pairs(buckets.get(label, {}))} for label in labels],
        "coverage": coverage}
    if previous is not None:
        data["compare"] = previous
    return Output(data, content=split in ("topic", "alert"), used={budgets.SCANNED: used})


def trends_charges(args: Dict[str, Any]) -> Dict[str, Tuple[int, int]]:
    if args.get("split") == "topic":
        return {}
    return {budgets.SCANNED: (policy.SCAN_PER_REQUEST, 1)}


# ---------------------------------------------------------------------------------------------- level 2: facts

def call_facts(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    since, until = window(args, policy.FACTS_MAX_DAYS, 7)
    team_id, teams = resolve_team(reads, args.get("team"))
    limit = min(args.get("limit", policy.DEFAULT_FACTS), allowance.budget.get(budgets.FACTS, 0))
    with_alerts = args.get("alerts", True)
    cap = allowance.budget.get(budgets.SCANNED, 0)
    calls = scan(reads.call_page, since, until, team_id, cap, _call_keep, stop_at=limit)
    rows = calls.rows[:limit]
    scanned, requests = calls.scanned, calls.requests
    alerts_complete: Optional[bool] = None
    names: Dict[str, List[str]] = {}
    if with_alerts and rows:
        oldest = min((r["when"] for r in rows if r["when"] is not None), default=since)
        alert_cap = max(0, min(policy.FACTS_ALERT_SCAN, cap - scanned))
        if alert_cap:
            found = scan(reads.alert_page, max(since, oldest), until, team_id, alert_cap, _alert_keep)
            scanned += found.scanned
            requests += found.requests
            alerts_complete = not found.truncated
            for a in found.rows:
                if a["call_id"]:
                    names.setdefault(a["call_id"], [])
                    names[a["call_id"]].extend(n for n in a["names"] if n not in names[a["call_id"]])
        else:
            alerts_complete = False
    out_rows = []
    for r in rows:
        link = None
        try:
            link = reads.reference(r["id"]).link if r["id"] else None
        except ValueError:
            link = None
        out_rows.append({"id": r["id"], "start": iso(r["when"]), "team_id": r["team_id"],
                         "team": teams.get(r["team_id"] or "", "Another team"), "direction": r["direction"],
                         "status": r["status"], "duration_seconds": r["duration"], "sentiment": r["sentiment"],
                         "task_count": r["tasks"], "alerts": names.get(r["id"], []) if with_alerts else None,
                         "link": link})
    more = calls.truncated
    data = {"since": iso(since), "until": iso(until), "rows": out_rows, "count": len(out_rows),
            "truncated": more, "next_until": out_rows[-1]["start"] if more and out_rows else None,
            "alerts_included": bool(with_alerts), "alerts_complete": alerts_complete,
            "coverage": {"scanned": scanned, "requests": requests,
                         "reason": calls.reason if more else None}}
    return Output(data, content=bool(with_alerts), used={budgets.SCANNED: scanned, budgets.FACTS: len(out_rows)})


def facts_charges(args: Dict[str, Any]) -> Dict[str, Tuple[int, int]]:
    limit = args.get("limit", policy.DEFAULT_FACTS)
    alerts = policy.FACTS_ALERT_SCAN if args.get("alerts", True) else 0
    return {budgets.FACTS: (limit, 1), budgets.SCANNED: (limit + alerts, 1)}


# ---------------------------------------------------------------------------------------------- the tools

PAIRS = [{"key": SCALAR, "count": SCALAR}]
SINCE = {"type": "string", "description": "Start, RFC 3339 with a time zone."}
UNTIL = {"type": "string", "description": "End, RFC 3339 with a time zone. Default: now."}
TEAM = {"type": "string", "description": "Only this team (a name or id from whoami). Default: all your teams."}

TOOLS = [
    ToolSpec(
        name="trends",
        description=("Counts of your calls (or alerts) by day or ISO week over up to 92 days (default: the last 28), "
                     "split by one of team, direction, status, sentiment, topic or alert name, optionally compared "
                     "with the previous window of the same length. Counts only: no ids, names, numbers or call "
                     "text. Team-level only."),
        params={"since": SINCE, "until": UNTIL, "team": TEAM,
                "by": {"type": "string", "enum": list(BY), "description": "day (default) or week."},
                "split": {"type": "string", "enum": list(SPLITS),
                          "description": "One breakdown: none (default), team, direction, status, sentiment, "
                                         "topic (needs Insights Hub) or alert (counts alerts)."},
                "compare": {"type": "boolean", "description": "Also count the previous window of the same length."}},
        run=trends, kind=ANALYSIS, charges=trends_charges,
        fields={"since": SCALAR, "until": SCALAR, "by": SCALAR, "split": SCALAR, "unit": SCALAR, "total": SCALAR,
                "totals": PAIRS, "buckets": [{"period": SCALAR, "total": SCALAR, "counts": PAIRS}],
                "compare": {"since": SCALAR, "until": SCALAR, "total": SCALAR, "totals": PAIRS,
                            "truncated": SCALAR, "rising": [SCALAR], "falling": [SCALAR],
                            "change": [{"key": SCALAR, "current": SCALAR, "previous": SCALAR,
                                        "change_pct": SCALAR}]},
                "coverage": {"truncated": SCALAR, "reason": SCALAR, "scanned": SCALAR, "requests": SCALAR,
                             "covered_since": SCALAR}}),
    ToolSpec(
        name="call_facts",
        description=("One row per call over up to 31 days (default: the last 7), newest first, to join with data "
                     "you already have: call id, start, team, direction, status, duration, sentiment, task count, "
                     "alert names and the app link. No summaries, names or numbers. Up to 500 rows; when there are "
                     "more, pass next_until as until."),
        params={"day": {"type": "string", "description": "A day, YYYY-MM-DD, in place of since/until."},
                "since": SINCE, "until": UNTIL, "team": TEAM,
                "limit": {"type": "integer", "minimum": 1, "maximum": policy.FACTS_PER_REQUEST,
                          "default": policy.DEFAULT_FACTS,
                          "description": f"Rows, 1 to {policy.FACTS_PER_REQUEST} (default {policy.DEFAULT_FACTS})."},
                "alerts": {"type": "boolean", "description": "Attach alert names (default true)."}},
        one_of=(("day", "since"), ("day", "until")),
        run=call_facts, kind=ANALYSIS, charges=facts_charges,
        fields={"since": SCALAR, "until": SCALAR, "count": SCALAR, "truncated": SCALAR, "next_until": SCALAR,
                "alerts_included": SCALAR, "alerts_complete": SCALAR,
                "rows": [{"id": SCALAR, "start": SCALAR, "team_id": SCALAR, "team": SCALAR, "direction": SCALAR,
                          "status": SCALAR, "duration_seconds": SCALAR, "sentiment": SCALAR, "task_count": SCALAR,
                          "alerts": [SCALAR], "link": SCALAR}],
                "coverage": {"scanned": SCALAR, "requests": SCALAR, "reason": SCALAR}}),
]
