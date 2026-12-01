"""The analysis layer: trends and call facts, with no free text and no identities.

**Level 1, ``trends``** (counts only): calls by day or ISO week (this computer's local time zone) over up to
92 days, split by one of team, status, sentiment, topic or alert name, optionally compared with the previous
window of the same length. **Counts come from the service, never from reading calls:** one call-list read
with ``limit=1`` per period and key, whose page total is the full number of matching calls, for any window
length. Sentiment reads the service's eight bands and shows them as the row's own bands (negative = the five
negative-family bands) unless ``detail`` is set. Status and sentiment also read each period's total as a
consistency check: a difference shows as ``other``. Direction is
not a split: the list has no direction filter. Topic trends read the Insights Hub once per period; alert
trends count the alerts, then read them (alerts are few) and refuse a window with more than
``ALERT_SCAN_ROWS``. Every trend is planned before anything is sent and refused when it needs more than
``REQUESTS_PER_CALL`` reads, so a trend is complete or an error, never silently partial; a failed comparison
leaves the current window and marks the comparison unavailable. The comparison is counted over the whole
previous window (one read per key).

It never returns a call id, a name, a number or any text other than team names (configuration), topic and
alert names (masked, marked untrusted) and fixed values. There is no split by person, agent, caller or
callee, and no parameter that could produce one; a one-person team is one person, though.

**Small cells.** With a split, a count below ``SMALL_CELL`` is shown as ``SMALL_CELL_TEXT``, and every total
(per period, per key, overall, and in the comparison) is the sum of the counts *shown*, so a hidden count can
never be recovered by subtracting shown numbers within one result. Percentage changes and the rising/falling
lists use only keys whose counts are shown in both windows. (Two different requests, such as one with a split
and one without, can still be compared by hand: see docs/connector.md.)

**Level 2, ``call_facts``**: one row per call over up to 31 days: id, start time, team, direction, status,
duration, sentiment, task count, alert names and the app link. No summary, key points, task text, names or
numbers (not even masked). Topics are not included: they need one detail read per call.

**Scanning** (call facts, alert trends). The call list (and the alert list) is read 100 rows a page,
in windows of at most 31 days, newest first. One tool call makes at most ``REQUESTS_PER_CALL`` reads and
never more than it reserved; a page that comes back empty but says more follow ends the scan.
The service lists rows newest first (confirmed); call facts refuse to page a window whose pages come
back out of order, and an alert trend whose scan is cut short is an error, not a partial count.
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

SPLITS = ("none", "team", "status", "sentiment", "topic", "alert")  # direction: the list has no filter for it
# The list's sentiment filter has eight values; a call row's own ``sentiment`` has three (and null). The row's
# "negative" is the five negative-family filter values together (confirmed live: counts sum exactly).
SENTIMENT_BANDS = ("crisis", "very_negative", "negative", "mildly_negative", "below_neutral", "neutral", "positive",
                   "none")
NEGATIVE_FAMILY = ("crisis", "very_negative", "negative", "mildly_negative", "below_neutral")
SENTIMENT_ROW = {**{b: "negative" for b in NEGATIVE_FAMILY}, "neutral": "neutral", "positive": "positive",
                 "none": "none"}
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
    """What one tool call has used so far (service reads, rows read), shared by its scans and counts; the server
    charges it even when the call fails."""

    allowance: Allowance

    def can_request(self) -> bool:
        limit = self.allowance.budget.get(budgets.ANALYSIS)
        return limit is None or self.requests < limit

    def request(self) -> None:
        """Count one service read; refuse a read beyond what was reserved (a hard guard on every path)."""
        if not self.can_request():
            raise ConnectorError("over_plan", "The connector stopped: this request had used every read reserved "
                                              "for it.", 500)
        m = self.allowance.meter
        m[budgets.ANALYSIS] = m.get(budgets.ANALYSIS, 0) + 1

    def read(self, rows: int) -> None:
        m = self.allowance.meter
        m[budgets.SCANNED] = m.get(budgets.SCANNED, 0) + rows

    @property
    def requests(self) -> int:
        return self.allowance.meter.get(budgets.ANALYSIS, 0)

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
            if not meter.can_request():
                return stop("read_budget")
            size = min(policy.LIST_PAGE, cap - out.scanned)
            meter.request()  # counted before the read: a failed read is charged too
            try:
                pg = page(start, end - TINY, team_id, cursor, size)
            except AuthError:
                raise
            except ApiError as exc:
                if meter.requests <= 1:
                    raise
                return stop("rate_limited" if exc.status == 429 else "service_error")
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
    return out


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

def _alert_buckets(rows: List[Dict[str, Any]], by: str, labels: List[str]) -> Dict[str, Dict[str, int]]:
    """Alert rows into periods: a call counts once per distinct alert name."""
    buckets: Dict[str, Dict[str, int]] = {lbl: {} for lbl in labels}
    seen = set()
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


def _show(n: int, suppress: bool) -> Any:
    return policy.SMALL_CELL_TEXT if suppress and 0 < n < policy.SMALL_CELL else n


def _shown(n: Any) -> int:
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


def rank(value: Any) -> float:
    """Order by the value as shown: every hidden "<3" has one rank (between 3 and 0), so the order of cells
    never tells a hidden 1 from a hidden 2."""
    return float(value) if isinstance(value, int) and not isinstance(value, bool) else 2.5


def _ordered(pairs: List[Tuple[str, Any]]) -> List[Tuple[str, Any]]:
    return sorted(pairs, key=lambda kv: (-rank(kv[1]), kv[0]))


def present(buckets: Dict[str, Dict[str, int]], labels: List[str], suppress: bool) -> Dict[str, Any]:
    """Buckets, per-key totals and the overall total as shown. With ``suppress``, small cells are hidden, every
    total is the sum of the counts shown, and every list is ordered by the shown values (see the module text),
    so two results that differ only in hidden values are identical."""
    out_buckets, key_totals, hidden = [], {}, 0
    for lbl in labels:
        shown = [(k, _show(n, suppress)) for k, n in buckets.get(lbl, {}).items()]
        cells = [{"key": k, "count": v} for k, v in _ordered(shown)]
        for k, v in shown:
            hidden += 0 if isinstance(v, int) else 1
            key_totals[k] = key_totals.get(k, 0) + _shown(v)
        out_buckets.append({"period": lbl, "total": sum(_shown(c["count"]) for c in cells), "counts": cells})
    shown_totals = [(k, _show(n, suppress)) for k, n in key_totals.items()]
    hidden += sum(0 if isinstance(v, int) else 1 for _, v in shown_totals)
    totals = [{"key": k, "count": v} for k, v in _ordered(shown_totals)]
    return {"buckets": out_buckets, "totals": totals, "total": sum(_shown(t["count"]) for t in totals),
            "suppressed_cells": hidden}


def compare_totals(current: Dict[str, Any], previous: Dict[str, Any]) -> Dict[str, Any]:
    """Change per key; ``change_pct`` is None when the previous count was 0 or either count is hidden. Rising:
    higher than before (new keys included); falling: lower (gone keys included); each at most ``RISING_TOP``,
    largest change first, from keys whose counts are shown in both windows. Ordered by shown values only."""
    keys = sorted(set(current) | set(previous), key=lambda k: (-rank(current.get(k, 0)), k))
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


def topic_ranges(ranges: List[Tuple[str, datetime, datetime]]) -> List[Tuple[str, datetime, datetime]]:
    """Periods to read from the Insights Hub. Its bounds are inclusive and to the second, so a period of one
    second or less cannot be read on its own: it is merged into its neighbour (its calls are counted there)."""
    out: List[Tuple[str, datetime, datetime]] = []
    pending: Optional[Tuple[datetime, datetime]] = None
    for lbl, start, end in ranges:  # newest first
        if pending is not None:
            end, pending = max(end, pending[1]), None
        if end - start <= ONE_SECOND:
            if out:
                last_lbl, last_start, last_end = out[-1]
                out[-1] = (last_lbl, min(last_start, start), last_end)
            else:
                pending = (start, end)
            continue
        out.append((lbl, start, end))
    if pending is not None and out:  # only slivers: nothing to merge into
        last_lbl, last_start, last_end = out[-1]
        out[-1] = (last_lbl, last_start, max(last_end, pending[1]))
    return out


def _topic_counts(reads: Any, ranges: List[Tuple[str, datetime, datetime]], team_id: Optional[str],
                  meter: Meter) -> Tuple[Dict[str, Dict[str, int]], int]:
    """Per-period topic counts and the number of distinct calls (the dashboard's own call total)."""
    buckets: Dict[str, Dict[str, int]] = {}
    calls = 0
    for lbl, start, end in topic_ranges(ranges):
        # the dashboard's bounds are inclusive: end one second early so adjacent periods never share a call
        meter.request()
        view = reads.topics(since=start.isoformat(), until=(end - ONE_SECOND).isoformat(), team=team_id)
        counts: Dict[str, int] = buckets.setdefault(lbl, {})
        for t in view.topics:
            name, n = label(t.get("name")), t.get("call_count")
            if name and isinstance(n, int) and not isinstance(n, bool):
                counts[name] = counts.get(name, 0) + n
        total = (view.calls or {}).get("total")
        calls += total if isinstance(total, int) and not isinstance(total, bool) else 0
    return buckets, calls


def _unavailable(prev_since: datetime, prev_until: datetime, reason: str) -> Dict[str, Any]:
    return {"since": iso(prev_since), "until": iso(prev_until), "available": False, "reason": reason,
            "total": None, "totals": [], "change": [], "rising": [], "falling": []}


def _merged(buckets: Dict[str, Dict[str, int]]) -> Dict[str, Dict[str, int]]:
    merged: Dict[str, int] = {}
    for cells in buckets.values():
        for k, v in cells.items():
            merged[k] = merged.get(k, 0) + v
    return {"window": merged}


def _compared(prev_since: datetime, prev_until: datetime, shown: Dict[str, Any],
              prev_buckets: Dict[str, Dict[str, int]], suppress: bool) -> Dict[str, Any]:
    prev_shown = present(_merged(prev_buckets), ["window"], suppress)
    out = {"since": iso(prev_since), "until": iso(prev_until), "available": True, "reason": None,
           "total": prev_shown["total"], "totals": prev_shown["totals"]}
    out.update(compare_totals({t["key"]: t["count"] for t in shown["totals"]},
                              {t["key"]: t["count"] for t in prev_shown["totals"]}))
    return out


def _failure(exc: ApiError) -> str:
    return "rate_limited" if exc.status == 429 else "service_error"


# ---- counted on the service: one list read with limit=1 per period and key; the page's total is the count

Filters = Dict[str, Optional[str]]


def _count_keys(split: str, teams: Dict[str, str], team_id: Optional[str],
                detail: bool = False) -> List[Tuple[Optional[str], Filters]]:
    """The reads one period needs: (key, filters). ``None`` key: the period's total, read as a consistency
    check (see ``Consistency``). Sentiment reads the eight service bands; by default they are folded into the
    row's own bands (positive, neutral, negative = the five negative-family bands, none), with ``detail`` they
    are returned as they are."""
    if split == "none":
        return [("calls", {})]
    if split == "team":
        ids = [team_id] if team_id else list(teams)
        return [(teams.get(lid, "Another team"), {"team_id": lid}) for lid in ids]
    if split == "status":
        return [(k, {"status": k}) for k in STATUSES] + [(None, {})]  # type: ignore[list-item]
    if split == "sentiment":
        return [(b if detail else SENTIMENT_ROW[b], {"sentiment": b}) for b in SENTIMENT_BANDS] + [(None, {})]
    return []


@dataclass
class Consistency:
    """Whether the keys of each period added up to the period's total. ``difference`` is total minus keys,
    summed over the periods that did not match (signed); a positive difference is also shown as "other"."""

    periods: int = 0
    difference: int = 0

    def add(self, total: int, keys: int) -> None:
        if total != keys:
            self.periods += 1
            self.difference += total - keys


def _counted(reads: Any, meter: Meter, start: datetime, end: datetime, team_id: Optional[str],
             filters: Filters) -> int:
    meter.request()
    n = reads.call_count(start, end - TINY, filters.get("team_id") or team_id, filters.get("status"),
                         filters.get("sentiment"))
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ConnectorError("no_count", "The service did not return a count, so no trend was made.", 502)
    return n


def _count_window(reads: Any, meter: Meter, ranges: List[Tuple[str, datetime, datetime]],
                  keys: List[Tuple[Optional[str], Filters]], team_id: Optional[str],
                  check: Consistency) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for lbl, start, end in ranges:
        cells: Dict[str, int] = {}
        total = None
        for key, filters in keys:
            n = _counted(reads, meter, start, end, team_id, filters)
            if key is None:
                total = n
            elif n:
                cells[key] = cells.get(key, 0) + n  # several reads can add into one key (negative)
        if total is not None:
            check.add(total, sum(cells.values()))
            if total > sum(cells.values()):
                cells["other"] = total - sum(cells.values())
        out[lbl] = cells
    return out


def default_by(split: str, teams: Dict[str, str], team_given: bool) -> str:
    """The period a plain call uses, so that it fits the read cap: weeks for status, sentiment and a team split
    over several teams; days otherwise."""
    if split in ("status", "sentiment") or (split == "team" and not team_given and len(teams) > 1):
        return "week"
    return "day"


@dataclass
class Plan:
    """Everything a trends call decides before it reads: worked out once, used for both the reservation and
    the run, so the window (and its clock reading) is the same in both."""

    since: datetime
    until: datetime
    by: str
    by_default: bool
    split: str
    compare: bool
    detail: bool
    team_id: Optional[str]
    teams: Dict[str, str]
    reads: int
    periods: List[Tuple[str, datetime, datetime]]


PLAN_KEY = "__plan"  # an internal argument: check_args refuses any name the schema does not list


def make_plan(args: Dict[str, Any], teams: Dict[str, str], team_id: Optional[str] = None,
              now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> Plan:
    since, until = window(args, policy.ANALYSIS_MAX_DAYS, 28, now)
    split = args.get("split", "none")
    by_default = "by" not in args
    by = args.get("by") or default_by(split, teams, args.get("team") is not None)
    compare, detail = bool(args.get("compare", False)), bool(args.get("detail", False))
    cur = periods(since, until, by)
    prev_since = since - (until - since)
    if split == "topic":
        prev = list(chunks(prev_since, since)) if compare else []
        reads = len(topic_ranges(cur)) + len(topic_ranges([("w", a, b) for a, b in prev]))
    elif split == "alert":
        reads = (1 + -(-policy.ALERT_SCAN_ROWS // policy.LIST_PAGE) + len(list(chunks(since, until)))) * \
            (2 if compare else 1)
    else:
        per = len(_count_keys(split, teams, team_id, detail))
        reads = len(cur) * per + (per if compare else 0)
    return Plan(since, until, by, by_default, split, compare, detail, team_id, teams, reads, cur)


def plan(args: Dict[str, Any], teams: Dict[str, str]) -> Dict[str, Any]:
    """The plan's numbers (for tests and docs)."""
    team_id = None
    if args.get("team"):
        want = args["team"].strip().lower()
        team_id = next((lid for lid, n in teams.items() if want in (lid.lower(), n.lower())), None)
    p = make_plan(args, teams, team_id)
    return {"since": p.since, "until": p.until, "reads": p.reads, "periods": len(p.periods), "by": p.by}


def trends(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    p: Optional[Plan] = args.get(PLAN_KEY)
    if p is None:
        team_id, teams = resolve_team(reads, args.get("team"))
        p = make_plan(args, teams, team_id)
    since, until, by, split, compare = p.since, p.until, p.by, p.split, p.compare
    suppress = split != "none"
    team_id, teams = p.team_id, p.teams
    labels = [x[0] for x in p.periods]
    prev_since, prev_until = since - (until - since), since
    meter = Meter(allowance)
    method = {"topic": "insights", "alert": "alert scan"}.get(split, "counts")
    coverage: Dict[str, Any] = {"method": method, "complete": True, "consistent": True, "difference": 0,
                                "requests": 0, "scanned": 0, "reason": None}
    previous: Optional[Dict[str, Any]] = None
    unit = {"alert": "calls with this alert", "topic": "calls with this topic"}.get(split, "calls")
    distinct: Optional[int] = None
    check = Consistency()
    if split == "alert":
        reserved_rows = allowance.budget.get(budgets.SCANNED, 0)

        def alert_window(a: datetime, b: datetime, lbls: List[str]) -> Tuple[Dict[str, Dict[str, int]], int]:
            meter.request()
            n = reads.alert_count(a, b - TINY, team_id)
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                raise ConnectorError("no_count", "The service did not return a count, so no trend was made.", 502)
            if n > policy.ALERT_SCAN_ROWS:
                raise bad(f"This window has {n} alerts, more than the {policy.ALERT_SCAN_ROWS} one trend reads per "
                          "window: use a shorter window or one team.")
            left = reserved_rows - meter.scanned
            if n > left:
                raise bad(f"This window has {n} alerts, more than the {max(0, left)} alert rows left in today's "
                          "budget: try a shorter window or one team, or try again tomorrow.")
            found = scan(reads.alert_page, a, b, team_id, n + policy.LIST_PAGE, _alert_keep, meter)
            kept = len(found.rows)
            if found.truncated or found.unordered or kept != n:
                coverage["complete"] = False
                coverage["reason"] = found.reason or ("unordered" if found.unordered else "count_mismatch")
                coverage["difference"] += n - kept
            return _alert_buckets(found.rows, by, lbls), len({r["call_id"] for r in found.rows if r["call_id"]})
        cur_buckets, distinct = alert_window(since, until, labels)
        shown = present(cur_buckets, labels, suppress)
        if compare:
            try:
                prev, _ = alert_window(prev_since, prev_until, [x[0] for x in periods(prev_since, prev_until, by)])
                previous = _compared(prev_since, prev_until, shown, prev, suppress)
            except AuthError:
                raise
            except (ApiError, ConnectorError) as exc:
                previous = _unavailable(prev_since, prev_until,
                                        _failure(exc) if isinstance(exc, ApiError) else exc.code)
    elif split == "topic":
        if p.reads > policy.TOPIC_BUCKET_REQUESTS:
            raise bad(f"Topic trends read the Insights Hub once per period, at most {policy.TOPIC_BUCKET_REQUESTS} "
                      "times: use by=week, a shorter window, or no compare.")
        cur_buckets, distinct = _topic_counts(reads, p.periods, team_id, meter)
        shown = present({lbl: cur_buckets.get(lbl, {}) for lbl in labels}, labels, suppress)
        if compare:
            try:
                prev, _ = _topic_counts(reads, [(f"w{i}", a, b) for i, (a, b) in
                                                enumerate(chunks(prev_since, prev_until))], team_id, meter)
                previous = _compared(prev_since, prev_until, shown, prev, suppress)
            except AuthError:
                raise
            except ApiError as exc:
                previous = _unavailable(prev_since, prev_until, _failure(exc))
    else:
        keys = _count_keys(split, teams, team_id, p.detail)
        shown = present(_count_window(reads, meter, p.periods, keys, team_id, check), labels, suppress)
        if compare:
            try:
                prev = _count_window(reads, meter, [("window", prev_since, prev_until)], keys, team_id, Consistency())
                previous = _compared(prev_since, prev_until, shown, prev, suppress)
            except AuthError:
                raise
            except (ApiError, ConnectorError) as exc:
                previous = _unavailable(prev_since, prev_until,
                                        _failure(exc) if isinstance(exc, ApiError) else exc.code)
    if check.periods:
        coverage.update(consistent=False, complete=False, reason="keys_do_not_match_total",
                        difference=check.difference)
    coverage.update(requests=meter.requests, scanned=meter.scanned)
    data: Dict[str, Any] = {
        "since": iso(since), "until": iso(until), "by": by, "by_default": p.by_default, "time_zone": "local",
        "split": split, "unit": unit, "total": shown["total"], "totals": shown["totals"],
        "buckets": shown["buckets"], "suppressed_cells": shown["suppressed_cells"], "coverage": coverage}
    if split in ("topic", "alert"):
        data["total_meaning"] = ("the sum of the per-name counts shown: a call with two names counts twice; "
                                 "distinct_calls counts each call once")
        data["distinct_calls"] = distinct
    if previous is not None:
        data["compare"] = previous
    return Output(data, content=split in ("topic", "alert"),
                  used={budgets.ANALYSIS: meter.requests, budgets.SCANNED: meter.scanned})


def trends_charges(args: Dict[str, Any], reads: Any) -> Dict[str, Tuple[int, int]]:
    """Plan once (the window, the period, the teams), keep the plan for the run, and reserve exactly what it
    says; refuse a plan over the per-call cap before anything is read."""
    team_id, teams = resolve_team(reads, args.get("team"))
    p = make_plan(args, teams, team_id)
    if p.reads > policy.REQUESTS_PER_CALL:
        raise bad(f"This trend needs {p.reads} reads, more than the {policy.REQUESTS_PER_CALL} one request may "
                  "make: use by=week instead of day, a shorter window, one team, or no compare.")
    args[PLAN_KEY] = p
    out = {budgets.ANALYSIS: (p.reads, p.reads)}  # all or nothing: a counted trend is never partial
    if p.split == "alert":
        windows = 2 if p.compare else 1
        out[budgets.SCANNED] = ((policy.ALERT_SCAN_ROWS + policy.LIST_PAGE) * windows, 1)
    return out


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


def facts_charges(args: Dict[str, Any], reads: Any = None) -> Dict[str, Tuple[int, int]]:
    alerts = policy.FACTS_ALERT_SCAN if args.get("alerts", True) else 0
    # the worst case the page size allows is one row a page: reserve up to the per-call cap, refund the rest
    return {budgets.ANALYSIS: (policy.REQUESTS_PER_CALL, 1), budgets.FACTS: (policy.FACTS_PER_REQUEST, 1),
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
                     "days (default: the last 28), split by one of team, status, sentiment, topic or alert name "
                     "(calls with that alert), optionally compared with the previous window of the same length. "
                     "Counted by the service: one read per period and key, at most 150 per request; a larger trend "
                     "is refused (use weeks, a shorter window or one team). Counts only: no ids, names, numbers or "
                     "call text; team level only. With a split, counts below 3 show as \"<3\" and totals are sums "
                     "of the counts shown."),
        params={"since": SINCE, "until": UNTIL, "team": TEAM,
                "by": {"type": "string", "enum": list(BY),
                       "description": "day or week. Default: week for status, sentiment and a team split over "
                                      "several teams (so they fit the read cap), day otherwise."},
                "split": {"type": "string", "enum": list(SPLITS),
                          "description": "One breakdown: none (default), team, status, sentiment, topic (needs "
                                         "Insights Hub) or alert."},
                "compare": {"type": "boolean", "description": "Also count the previous window of the same length."},
                "detail": {"type": "boolean",
                           "description": "With split=sentiment: the service's eight sentiment bands as they are, in "
                                          "place of positive, neutral, negative and none."}},
        run=trends, kind=ANALYSIS, charges=trends_charges,
        fields={"since": SCALAR, "until": SCALAR, "by": SCALAR, "by_default": SCALAR, "time_zone": SCALAR,
                "split": SCALAR, "unit": SCALAR, "total": SCALAR, "total_meaning": SCALAR, "distinct_calls": SCALAR,
                "suppressed_cells": SCALAR,
                "totals": PAIRS, "buckets": [{"period": SCALAR, "total": SCALAR, "counts": PAIRS}],
                "compare": {"since": SCALAR, "until": SCALAR, "available": SCALAR, "reason": SCALAR,
                            "total": SCALAR, "totals": PAIRS, "rising": [SCALAR], "falling": [SCALAR],
                            "change": [{"key": SCALAR, "current": SCALAR, "previous": SCALAR,
                                        "change_pct": SCALAR}]},
                "coverage": {"method": SCALAR, "complete": SCALAR, "consistent": SCALAR, "difference": SCALAR,
                             "reason": SCALAR, "requests": SCALAR, "scanned": SCALAR}}),
    ToolSpec(
        name="call_facts",
        description=("One row per call over up to 31 days (default: the last 7), newest first, to join with data "
                     "you already have: call id, start, team, direction, status, duration, sentiment, task count, "
                     "alert names and the app link. No summaries, names or numbers. Up to 500 rows per request, "
                     "which can be under two days for a busy team: narrow by team or day. When truncated is true, "
                     "pass next_until as until for the next rows (each call appears exactly once across pages)."),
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
