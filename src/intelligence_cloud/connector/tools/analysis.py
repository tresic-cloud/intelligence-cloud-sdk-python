"""The analysis layer: trends and call facts, with no free text and no identities.

**Level 1, ``trends``** (counts only): calls by day or ISO week (this computer's local time zone) over up to
92 days, split by one of team, direction, status, sentiment, topic or alert name, optionally compared with
the previous window of the same length. It never returns a call id, a name, a number or any text other than
team names (configuration), topic and alert names (masked, marked untrusted) and fixed values. There is no
split by person, agent, caller or callee, and no parameter that could produce one; a one-person team is one
person, though.

**Small cells.** With a split, a count below ``SMALL_CELL`` is shown as ``SMALL_CELL_TEXT``, and every total
(per period, per key, overall, and in the comparison) is the sum of the counts *shown*, so a hidden count can
never be recovered by subtracting shown numbers within one result. Percentage changes and the rising/falling
lists use only keys whose counts are shown in both windows. (Two different requests, such as one with a split
and one without, can still be compared by hand: see docs/connector.md.)

**Level 2, ``call_facts``**: one row per call over up to 31 days: id, start time, team, direction, status,
duration, sentiment, task count, alert names and the app link. No summary, key points, task text, names or
numbers (not even masked). Topics are not included: they need one detail read per call.

**Scanning.** The call list (and the alert list) is read 100 rows a page, in windows of at most 31 days,
newest first. One tool call reads at most ``SCAN_PER_REQUEST`` rows in at most ``REQUESTS_PER_CALL`` list
reads; a page that comes back empty but says more follow ends the scan. The service must list rows newest
first: a scan that stops early only claims what it read completely, and a page out of order means nothing
is claimed beyond the windows already completed (call facts refuse to page). ``coverage.covered_since`` is
the start of what was read completely, rounded up to a whole local day, or null when nothing was.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from ...conversations import _parse_time
from ...errors import ApiError, AuthError
from .. import budget as budgets
from .. import policy
from ..errors import ConnectorError
from .common import bad, day_arg, iso, name_label
from .registry import ANALYSIS, SCALAR, Allowance, Output, ToolSpec

SPLITS = ("none", "team", "direction", "status", "sentiment", "topic", "alert")
BY = ("day", "week")
CHUNK_DAYS = 31
DIRECTIONS = ("inbound", "outbound", "internal", "missed", "forwarded", "unknown")  # the published enum
STATUSES = ("completed", "missed", "voicemail", "failed", "cancelled")
SENTIMENTS = ("positive", "neutral", "negative")
ONE_SECOND = timedelta(seconds=1)
TINY = timedelta(microseconds=1)


def label(name: Any) -> Optional[str]:
    """An alert or topic name as the connector shows it: digit runs masked (both rules)."""
    return name_label(name) if isinstance(name, str) and name else None


def allowed(value: Any, values: Tuple[str, ...]) -> str:
    return value if isinstance(value, str) and value in values else "other"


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
    """[since, until): ``until`` is exclusive."""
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
    """Each period's label and its part of the window [start, end), newest first, in local time."""
    out: List[Tuple[str, datetime, datetime]] = []
    d: date = (until - TINY).astimezone().date()
    first = since.astimezone().date()
    while d >= first:
        start_day = d - timedelta(days=d.weekday()) if by == "week" else d
        start = max(since, datetime.combine(start_day, datetime.min.time()).astimezone())
        end = min(until, datetime.combine(start_day + timedelta(days=7 if by == "week" else 1),
                                          datetime.min.time()).astimezone())
        if end > start:
            out.append((period_of(start, by), start, end))
        d = start_day - timedelta(days=1)
    return out


def day_ceiling(dt: datetime) -> datetime:
    """The next local midnight at or after ``dt``: a covered point never names a call's exact time."""
    local = dt.astimezone()
    midnight = datetime.combine(local.date(), datetime.min.time()).astimezone()
    return midnight if midnight == local else datetime.combine(local.date() + timedelta(days=1),
                                                               datetime.min.time()).astimezone()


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
class Meter:
    """What one tool call has read so far, shared by its scans; the server charges it even on failure."""

    allowance: Allowance
    requests: int = 0

    def read(self, rows: int) -> None:
        m = self.allowance.meter
        m[budgets.SCANNED] = m.get(budgets.SCANNED, 0) + rows

    @property
    def scanned(self) -> int:
        return self.allowance.meter.get(budgets.SCANNED, 0)


@dataclass
class Scan:
    rows: List[Dict[str, Any]] = field(default_factory=list)
    scanned: int = 0
    requests: int = 0
    truncated: bool = False
    reason: Optional[str] = None
    covered: Optional[datetime] = None   # everything in [covered, until) was read completely
    unordered: bool = False


def scan(page: Callable[..., Any], since: datetime, until: datetime, team_id: Optional[str], cap: int,
         keep: Callable[[Dict[str, Any]], Dict[str, Any]], meter: Meter,
         want: Optional[Callable[[List[Dict[str, Any]]], bool]] = None) -> Scan:
    """Read a list newest first, in windows of at most 31 days and pages of 100. Stops at ``cap`` rows, at the
    per-call request cap, at an empty page that claims more, or when ``want(rows)`` says enough. Rows whose time
    falls outside the window are read (and charged) but not kept."""
    out = Scan()

    def stop(reason: str) -> Scan:
        out.truncated, out.reason = True, reason
        return out

    for start, end in chunks(since, until):
        cursor = None
        last: Optional[datetime] = None
        while True:
            if want is not None and want(out.rows):
                return stop("limit")
            if out.scanned >= cap:
                return stop("row_cap")
            if meter.requests >= policy.REQUESTS_PER_CALL:
                return stop("request_cap")
            size = min(policy.LIST_PAGE, cap - out.scanned)
            try:
                pg = page(start, end - TINY, team_id, cursor, size)
            except AuthError:
                raise
            except ApiError as exc:
                if meter.requests == 0:
                    raise
                return stop("rate_limited" if exc.status == 429 else "service_error")
            meter.requests += 1
            out.requests += 1
            items = list(pg.items)
            out.scanned += len(items)  # every row read is charged, even when the service sent more than asked
            meter.read(len(items))
            for row in items:
                when = _parse_time(row.get("call_date"))
                if when is not None and last is not None and when > last:
                    out.unordered = True
                if when is not None:
                    last = when if last is None else min(last, when)
                if when is not None and start <= when < end:
                    out.rows.append(keep(row))
            if pg.has_more and pg.next_cursor and not items:
                return stop("empty_page")
            if not pg.has_more or not pg.next_cursor:
                break
            cursor = pg.next_cursor
            if not out.unordered and last is not None:
                # rows at ``last`` may continue on the next page: only what is newer is complete
                out.covered = max(start, last + TINY)
        if out.unordered:
            out.covered = None
        else:
            out.covered = start  # this window was read to its end
    return out


def coverage_since(s: Scan, since: datetime) -> Optional[str]:
    if not s.truncated:
        return iso(since)
    if s.covered is None or s.unordered:
        return None
    return iso(day_ceiling(s.covered))


def _call_keep(row: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": row.get("id"), "when": _parse_time(row.get("call_date")),
            "direction": allowed(row.get("call_type"), DIRECTIONS), "status": allowed(row.get("status"), STATUSES),
            "duration": row.get("duration") if isinstance(row.get("duration"), int) else None,
            "sentiment": row.get("sentiment") if row.get("sentiment") in SENTIMENTS else None,
            "tasks": row.get("task_count") if isinstance(row.get("task_count"), int) else None,
            "team_id": row.get("location_id")}


def _alert_keep(row: Dict[str, Any]) -> Dict[str, Any]:
    names: List[str] = []
    for k in row.get("keywords") or []:
        lbl = label(k)
        if lbl and lbl not in names:
            names.append(lbl)
    return {"call_id": row.get("call_id"), "when": _parse_time(row.get("call_date")), "names": names}


# ---------------------------------------------------------------------------------------------- level 1: trends

def _keys(row: Dict[str, Any], split: str, teams: Dict[str, str]) -> List[str]:
    if split == "none":
        return ["calls"]
    if split == "team":
        return [teams.get(row.get("team_id") or "", "Another team")]
    if split == "direction":
        return [row["direction"]]
    if split == "status":
        return [row["status"]]
    if split == "sentiment":
        return [row.get("sentiment") or "none"]
    return []


def _count(rows: List[Dict[str, Any]], split: str, teams: Dict[str, str], by: str,
           labels: List[str]) -> Dict[str, Dict[str, int]]:
    buckets: Dict[str, Dict[str, int]] = {lbl: {} for lbl in labels}
    if split == "alert":
        seen = set()  # one call counts once per distinct alert name
        for n, row in enumerate(rows):
            when = row.get("when")
            if when is None:
                continue
            p = period_of(when, by)
            for name in row["names"]:
                key = (row.get("call_id") or f"row-{n}", name)
                if p in buckets and key not in seen:
                    seen.add(key)
                    buckets[p][name] = buckets[p].get(name, 0) + 1
        return buckets
    for row in rows:
        when = row.get("when")
        if when is None:
            continue
        p = period_of(when, by)
        if p in buckets:
            for key in _keys(row, split, teams):
                buckets[p][key] = buckets[p].get(key, 0) + 1
    return buckets


def _show(n: int, suppress: bool) -> Any:
    return policy.SMALL_CELL_TEXT if suppress and 0 < n < policy.SMALL_CELL else n


def _shown(n: Any) -> int:
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


def present(buckets: Dict[str, Dict[str, int]], labels: List[str], suppress: bool) -> Dict[str, Any]:
    """Buckets, per-key totals and the overall total as shown. With ``suppress``, small cells are hidden and
    every total is the sum of the counts shown (see the module text)."""
    out_buckets, key_totals, hidden = [], {}, 0
    for lbl in labels:
        cells = []
        for k, n in sorted(buckets.get(lbl, {}).items(), key=lambda kv: (-kv[1], kv[0])):
            v = _show(n, suppress)
            hidden += 0 if isinstance(v, int) else 1
            cells.append({"key": k, "count": v})
            key_totals[k] = key_totals.get(k, 0) + _shown(v)
        out_buckets.append({"period": lbl, "total": sum(_shown(c["count"]) for c in cells), "counts": cells})
    totals = []
    for k, n in sorted(key_totals.items(), key=lambda kv: (-kv[1], kv[0])):
        v = _show(n, suppress)
        hidden += 0 if isinstance(v, int) else 1
        totals.append({"key": k, "count": v})
    return {"buckets": out_buckets, "totals": totals, "total": sum(_shown(t["count"]) for t in totals),
            "suppressed_cells": hidden}


def compare_totals(current: Dict[str, Any], previous: Dict[str, Any]) -> Dict[str, Any]:
    """Change per key; ``change_pct`` is None when the previous count was 0 or either count is hidden. Rising:
    higher than before (new keys included); falling: lower (gone keys included); each at most ``RISING_TOP``,
    largest change first, from keys whose counts are shown in both windows."""
    keys = sorted(set(current) | set(previous), key=lambda k: (-_shown(current.get(k, 0)), k))
    change = []
    for k in keys:
        cur, prev = current.get(k, 0), previous.get(k, 0)
        both = isinstance(cur, int) and isinstance(prev, int)
        pct = round((cur - prev) * 100.0 / prev, 1) if both and prev else None
        change.append({"key": k, "current": cur, "previous": prev, "change_pct": pct, "_both": both})
    rising = sorted((c for c in change if c["_both"] and c["current"] > c["previous"]),
                    key=lambda c: (-(c["current"] - c["previous"]), c["key"]))
    falling = sorted((c for c in change if c["_both"] and c["current"] < c["previous"]),
                     key=lambda c: (-(c["previous"] - c["current"]), c["key"]))
    for c in change:
        c.pop("_both")
    return {"change": change, "rising": [c["key"] for c in rising[:policy.RISING_TOP]],
            "falling": [c["key"] for c in falling[:policy.RISING_TOP]]}


def _topic_counts(reads: Any, ranges: List[Tuple[str, datetime, datetime]],
                  team_id: Optional[str]) -> Dict[str, Dict[str, int]]:
    buckets: Dict[str, Dict[str, int]] = {}
    for lbl, start, end in ranges:
        # the dashboard's bounds are inclusive: end one second early so adjacent periods never share a call
        view = reads.topics(since=start.isoformat(), until=(end - ONE_SECOND).isoformat(), team=team_id)
        counts: Dict[str, int] = {}
        for t in view.topics:
            name, n = label(t.get("name")), t.get("call_count")
            if name and isinstance(n, int) and not isinstance(n, bool):
                counts[name] = counts.get(name, 0) + n
        buckets[lbl] = counts
    return buckets


def _unavailable(prev_since: datetime, prev_until: datetime, reason: str) -> Dict[str, Any]:
    return {"since": iso(prev_since), "until": iso(prev_until), "available": False, "reason": reason,
            "total": None, "totals": [], "change": [], "rising": [], "falling": [], "truncated": True}


def _compared(prev_since: datetime, prev_until: datetime, shown: Dict[str, Any],
              prev_shown: Dict[str, Any]) -> Dict[str, Any]:
    out = {"since": iso(prev_since), "until": iso(prev_until), "available": True, "reason": None,
           "total": prev_shown["total"], "totals": prev_shown["totals"], "truncated": False}
    out.update(compare_totals({t["key"]: t["count"] for t in shown["totals"]},
                              {t["key"]: t["count"] for t in prev_shown["totals"]}))
    return out


def _failure(exc: ApiError) -> str:
    return "rate_limited" if exc.status == 429 else "service_error"


def trends(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    since, until = window(args, policy.ANALYSIS_MAX_DAYS, 28)
    by, split = args.get("by", "day"), args.get("split", "none")
    compare = args.get("compare", False)
    suppress = split != "none"
    team_id, teams = resolve_team(reads, args.get("team"))
    cur_periods = periods(since, until, by)
    labels = [p[0] for p in cur_periods]
    prev_since, prev_until = since - (until - since), since
    prev_periods = periods(prev_since, prev_until, by) if compare else []
    plabels = [p[0] for p in prev_periods]
    meter = Meter(allowance)
    coverage: Dict[str, Any] = {"truncated": False, "reason": None, "scanned": 0, "requests": 0,
                                "covered_since": iso(since)}
    previous: Optional[Dict[str, Any]] = None
    unit = {"alert": "calls with this alert", "topic": "calls with this topic"}.get(split, "calls")
    if split == "topic":
        if len(cur_periods) + len(prev_periods) > policy.TOPIC_BUCKET_REQUESTS:
            raise bad(f"Topic trends read the Insights Hub once per period, at most {policy.TOPIC_BUCKET_REQUESTS} "
                      "times: use by=week, a shorter window, or no compare.")
        shown = present(_topic_counts(reads, cur_periods, team_id), labels, suppress)
        coverage["requests"] += len(cur_periods)
        if compare:
            try:
                prev_shown = present(_topic_counts(reads, prev_periods, team_id), plabels, suppress)
                coverage["requests"] += len(prev_periods)
                previous = _compared(prev_since, prev_until, shown, prev_shown)
            except AuthError:
                raise
            except ApiError as exc:
                previous = _unavailable(prev_since, prev_until, _failure(exc))
    else:
        cap = allowance.budget.get(budgets.SCANNED, 0)
        page = reads.alert_page if split == "alert" else reads.call_page
        keep = _alert_keep if split == "alert" else _call_keep
        cur = scan(page, since, until, team_id, cap, keep, meter)
        shown = present(_count(cur.rows, split, teams, by, labels), labels, suppress)
        coverage.update(truncated=cur.truncated, reason=cur.reason, scanned=cur.scanned, requests=cur.requests,
                        covered_since=coverage_since(cur, since))
        if compare:
            if cur.truncated:
                previous = _unavailable(prev_since, prev_until, "current_window_truncated")
            else:
                try:
                    prev = scan(page, prev_since, prev_until, team_id, max(0, cap - meter.scanned), keep, meter)
                except AuthError:
                    raise
                except ApiError as exc:
                    prev = None
                    previous = _unavailable(prev_since, prev_until, _failure(exc))
                if prev is not None:
                    coverage["scanned"] += prev.scanned
                    coverage["requests"] += prev.requests
                    if prev.truncated:
                        previous = _unavailable(prev_since, prev_until, prev.reason or "truncated")
                    else:
                        prev_shown = present(_count(prev.rows, split, teams, by, plabels), plabels, suppress)
                        previous = _compared(prev_since, prev_until, shown, prev_shown)
    data: Dict[str, Any] = {
        "since": iso(since), "until": iso(until), "by": by, "time_zone": "local", "split": split, "unit": unit,
        "total": shown["total"], "totals": shown["totals"], "buckets": shown["buckets"],
        "suppressed_cells": shown["suppressed_cells"], "coverage": coverage}
    if previous is not None:
        data["compare"] = previous
    return Output(data, content=split in ("topic", "alert"), used={budgets.SCANNED: meter.scanned})


def trends_charges(args: Dict[str, Any]) -> Dict[str, Tuple[int, int]]:
    if args.get("split") == "topic":
        return {}
    return {budgets.SCANNED: (policy.SCAN_PER_REQUEST, 1)}


# ---------------------------------------------------------------------------------------------- level 2: facts

def call_facts(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    since, until = window(args, policy.FACTS_MAX_DAYS, 7)
    team_id, teams = resolve_team(reads, args.get("team"))
    hard = min(policy.FACTS_PER_REQUEST, allowance.budget.get(budgets.FACTS, 0))
    limit = min(args.get("limit", policy.DEFAULT_FACTS), hard)
    with_alerts = args.get("alerts", True)
    cap = allowance.budget.get(budgets.SCANNED, 0)
    meter = Meter(allowance)

    def enough(rows: List[Dict[str, Any]]) -> bool:
        # one row past the limit tells whether more follow; when the first ``limit`` rows share one instant,
        # keep reading that instant (up to the hard cap) so it can be returned whole
        if len(rows) <= limit:
            return False
        first = rows[limit - 1]["when"]
        if any(r["when"] != first for r in rows[:limit]) or rows[limit]["when"] != first:
            return True
        return len(rows) > hard or rows[-1]["when"] != first

    calls = scan(reads.call_page, since, until, team_id, cap, _call_keep, meter, want=enough)
    if calls.unordered:
        if calls.truncated:
            raise ConnectorError("unordered", "The service listed calls out of order, so the connector cannot "
                                              "page them safely. Ask for a shorter window.", 502)
        calls.rows.sort(key=lambda r: r["when"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    rows = calls.rows
    stopped = calls.truncated and calls.reason != "limit"
    note = None
    next_until: Optional[datetime] = None
    more = stopped or len(rows) > limit
    # ``until`` is exclusive: next_until = t leaves the instant t out (all of it is in this page);
    # next_until = t + 1 microsecond starts the next page with the whole instant t.
    if len(rows) > limit:
        head = rows[:limit]
        t = head[-1]["when"]
        if rows[limit]["when"] != t:
            next_until = t
        else:
            trimmed = [r for r in head if r["when"] != t]
            if trimmed:
                head, next_until = trimmed, (t + TINY if t else None)
            else:
                same = [r for r in rows if r["when"] == t]
                head = same[:hard]
                next_until = t
                note = "over_limit" if len(same) <= hard else "instant_over_cap"
        rows = head
    elif stopped and rows:
        t = rows[-1]["when"]
        trimmed = [r for r in rows if r["when"] != t]
        if trimmed:
            rows, next_until = trimmed, (t + TINY if t else None)
        else:
            next_until, note = t, "instant_incomplete"
    alerts_complete: Optional[bool] = None
    names: Dict[str, List[str]] = {}
    if with_alerts and rows:
        oldest = min((r["when"] for r in rows if r["when"] is not None), default=since)
        alert_cap = max(0, min(policy.FACTS_ALERT_SCAN, cap - meter.scanned))
        alerts_complete = False
        if alert_cap:
            try:
                found = scan(reads.alert_page, max(since, oldest), until, team_id, alert_cap, _alert_keep, meter)
                alerts_complete = not found.truncated
                for a in found.rows:
                    if a["call_id"]:
                        have = names.setdefault(a["call_id"], [])
                        have.extend(n for n in a["names"] if n not in have)
            except AuthError:
                raise
            except ApiError:
                alerts_complete = False
    out_rows = []
    for r in rows:
        try:
            link = reads.reference(r["id"]).link if r["id"] else None
        except ValueError:
            link = None
        out_rows.append({"id": r["id"], "start": iso(r["when"]), "team_id": r["team_id"],
                         "team": teams.get(r["team_id"] or "", "Another team"), "direction": r["direction"],
                         "status": r["status"], "duration_seconds": r["duration"], "sentiment": r["sentiment"],
                         "task_count": r["tasks"], "alerts": names.get(r["id"], []) if with_alerts else None,
                         "link": link})
    data = {"since": iso(since), "until": iso(until), "rows": out_rows, "count": len(out_rows),
            "truncated": bool(more), "next_until": iso(next_until) if more and next_until else None,
            "note": note, "alerts_included": bool(with_alerts), "alerts_complete": alerts_complete,
            "coverage": {"scanned": meter.scanned, "requests": meter.requests,
                         "reason": (calls.reason if stopped else "limit") if more else None}}
    return Output(data, content=bool(with_alerts),
                  used={budgets.SCANNED: meter.scanned, budgets.FACTS: len(out_rows)})


def facts_charges(args: Dict[str, Any]) -> Dict[str, Tuple[int, int]]:
    alerts = policy.FACTS_ALERT_SCAN if args.get("alerts", True) else 0
    return {budgets.FACTS: (policy.FACTS_PER_REQUEST, 1),
            budgets.SCANNED: (policy.FACTS_PER_REQUEST + 1 + alerts, 1)}


# ---------------------------------------------------------------------------------------------- the tools

PAIRS = [{"key": SCALAR, "count": SCALAR}]
SINCE = {"type": "string", "description": "Start, RFC 3339 with a time zone."}
UNTIL = {"type": "string", "description": "End (not included), RFC 3339 with a time zone. Default: now."}
TEAM = {"type": "string", "description": "Only this team (a name or id from whoami). Default: all your teams."}

TOOLS = [
    ToolSpec(
        name="trends",
        description=("Counts of your calls by day or ISO week (in this computer's local time zone) over up to 92 "
                     "days (default: the last 28), split by one of team, direction, status, sentiment, topic or "
                     "alert name (calls with that alert), optionally compared with the previous window of the same "
                     "length. Counts only: no ids, names, numbers or call text; team level only. With a split, "
                     "counts below 3 show as \"<3\" and totals are sums of the counts shown."),
        params={"since": SINCE, "until": UNTIL, "team": TEAM,
                "by": {"type": "string", "enum": list(BY), "description": "day (default) or week."},
                "split": {"type": "string", "enum": list(SPLITS),
                          "description": "One breakdown: none (default), team, direction, status, sentiment, "
                                         "topic (needs Insights Hub) or alert."},
                "compare": {"type": "boolean", "description": "Also count the previous window of the same length."}},
        run=trends, kind=ANALYSIS, charges=trends_charges,
        fields={"since": SCALAR, "until": SCALAR, "by": SCALAR, "time_zone": SCALAR, "split": SCALAR,
                "unit": SCALAR, "total": SCALAR, "suppressed_cells": SCALAR,
                "totals": PAIRS, "buckets": [{"period": SCALAR, "total": SCALAR, "counts": PAIRS}],
                "compare": {"since": SCALAR, "until": SCALAR, "available": SCALAR, "reason": SCALAR,
                            "total": SCALAR, "totals": PAIRS, "truncated": SCALAR, "rising": [SCALAR],
                            "falling": [SCALAR],
                            "change": [{"key": SCALAR, "current": SCALAR, "previous": SCALAR,
                                        "change_pct": SCALAR}]},
                "coverage": {"truncated": SCALAR, "reason": SCALAR, "scanned": SCALAR, "requests": SCALAR,
                             "covered_since": SCALAR}}),
    ToolSpec(
        name="call_facts",
        description=("One row per call over up to 31 days (default: the last 7), newest first, to join with data "
                     "you already have: call id, start, team, direction, status, duration, sentiment, task count, "
                     "alert names and the app link. No summaries, names or numbers. Up to 500 rows; when there are "
                     "more, pass next_until as until (each call appears exactly once across pages)."),
        params={"day": {"type": "string", "description": "A day, YYYY-MM-DD, in place of since/until."},
                "since": SINCE, "until": UNTIL, "team": TEAM,
                "limit": {"type": "integer", "minimum": 1, "maximum": policy.FACTS_PER_REQUEST,
                          "default": policy.DEFAULT_FACTS,
                          "description": f"Rows, 1 to {policy.FACTS_PER_REQUEST} (default {policy.DEFAULT_FACTS})."},
                "alerts": {"type": "boolean", "description": "Attach alert names (default true)."}},
        one_of=(("day", "since"), ("day", "until")),
        run=call_facts, kind=ANALYSIS, charges=facts_charges,
        fields={"since": SCALAR, "until": SCALAR, "count": SCALAR, "truncated": SCALAR, "next_until": SCALAR,
                "note": SCALAR, "alerts_included": SCALAR, "alerts_complete": SCALAR,
                "rows": [{"id": SCALAR, "start": SCALAR, "team_id": SCALAR, "team": SCALAR, "direction": SCALAR,
                          "status": SCALAR, "duration_seconds": SCALAR, "sentiment": SCALAR, "task_count": SCALAR,
                          "alerts": [SCALAR], "link": SCALAR}],
                "coverage": {"scanned": SCALAR, "requests": SCALAR, "reason": SCALAR}}),
]
