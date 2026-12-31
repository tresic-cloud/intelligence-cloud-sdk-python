"""The conversation layer: what a signed-in person does with their own calls, tasks and alerts.

Use the person's own API key, or sign in as them (a user login). The platform decides what each call returns: a Base User gets
their own calls, a Base Manager their teams'. An administrator login raises :class:`WrongLoginError`.

Careful defaults: caller numbers are shown as their last four digits unless the client was created
with ``mask_numbers=False``; windows are at most 31 days; lists are capped (``limit``); the printed
form of a brief shows only its id and time; nothing here writes call content to logs. There is no
helper that walks every call: for a bounded daily job use ``client.intelligence.iter_calls``.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from urllib.parse import quote

from ._base import Namespace, Page, unwrap
from ._spec import check_path_value, check_text, is_uuid
from .errors import InvalidRequestError, WrongLoginError
from .intelligence import RecordingLink, _search_term
from .receiver import ID_RE, FirstAlertEvent, parse_first_alert_event

MAX_WINDOW_DAYS = 31
MAX_LIMIT = 200
MAX_HISTORY = 50
_PAGE = 100  # the API's largest page

When = Union[datetime, str]


def mask_number(number: Optional[str]) -> Optional[str]:
    """``***`` and the last four digits. Extensions (four digits or fewer) are shown as they are."""
    if not number:
        return number
    digits = "".join(ch for ch in str(number) if ch.isdigit())
    if len(digits) <= 4:
        return number
    return "***" + digits[-4:]


def _local_midnight(day: date) -> datetime:
    """00:00 on ``day`` in this machine's time zone, with that date's own offset (daylight saving)."""
    return datetime.combine(day, time()).astimezone()


def _digit(ch: str) -> Optional[int]:
    """The value of a digit in any script (ASCII, fullwidth, Arabic-Indic, Devanagari, mathematical, superscript,
    circled ...), or None."""
    value = unicodedata.digit(ch, None)
    if value is None:
        norm = unicodedata.normalize("NFKC", ch)
        if len(norm) == 1 and norm != ch:
            value = unicodedata.digit(norm, None)
    return value


_JOINERS = frozenset(" \u00a0\u202f/_.()[]+")


def _joins(name: str, i: int) -> bool:
    """Whether the character at ``i`` joins the digits around it into one run: a plain or non-breaking space,
    slash, underscore, dot, bracket, ``+``, any dash, an invisible joiner, or a comma not followed by a space
    ("555,123,4567"). A colon, a comma followed by a space, a letter or any other character ends the run."""
    ch = name[i]
    if ch in _JOINERS:
        return True
    cat = unicodedata.category(ch)
    if cat in ("Pd", "Cf"):
        return True
    if ch == ",":
        return i + 1 < len(name) and not name[i + 1].isspace()
    return False


def digit_runs(name: str) -> List[Tuple[int, int, str]]:
    """``(start, end, digits)`` for each run of digits joined only by the separators :func:`_joins` accepts.
    ``digits`` holds the run's digits as ASCII. A leading ``+`` belongs to the run. Linear time."""
    runs: List[Tuple[int, int, str]] = []
    start = last = -1
    digits: List[str] = []
    for i, ch in enumerate(name):
        d = _digit(ch)
        if d is not None:
            if start < 0:
                start = i - 1 if i > 0 and name[i - 1] == "+" else i
            digits.append(str(d))
            last = i + 1
        elif start >= 0 and not _joins(name, i):
            runs.append((start, last, "".join(digits)))
            start, digits = -1, []
    if start >= 0:
        runs.append((start, last, "".join(digits)))
    return runs


def mask_name(name: Optional[str]) -> Optional[str]:
    """A name with a phone number in it, shown masked. A run of digits joined by spaces, dashes, dots, slashes,
    underscores or brackets (``555-123-4567``, ``555/123/4567``, ``(555) 123 4567``) that holds five or more
    digits is shown as ``***`` and its last four digits: "Cell 555/123/4567" -> "Cell ***4567". Runs of four
    digits or fewer stay as they are, so "123 Main St Apt 45", "Suite 200, 1500 Elm St", "Shift 9:00-17:00"
    and extensions are unchanged; a letter, a colon or a comma followed by a space ends a run. Digits in any
    script count."""
    if not name:
        return name
    out, pos = [], 0
    for start, end, digits in digit_runs(name):
        if len(digits) >= 5:
            out.append(name[pos:start])
            out.append("***" + digits[-4:])
            pos = end
    out.append(name[pos:])
    return "".join(out)


def _parse_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.combine(date.fromisoformat(value[:10]), time(), tzinfo=timezone.utc)
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class TeamRef:
    """A team (location) this person can see."""

    location_id: str
    name: str
    kind: str = "team"  # "team" or "management"


@dataclass
class Me:
    user_id: str
    email: Optional[str]
    name: Optional[str]
    role: Optional[str]
    company_id: Optional[str]
    teams: List[TeamRef] = field(default_factory=list)
    # The person's own lines. The API gives a user login no way to read them yet: None.
    lines: Optional[List[str]] = None


@dataclass(repr=False)
class TaskBrief:
    id: str
    title: Optional[str] = None
    status: Optional[str] = None
    due_date: Optional[str] = None
    call_id: Optional[str] = None
    description: Optional[str] = None

    def __repr__(self) -> str:
        return f"TaskBrief(id={self.id!r}, status={self.status!r}, due_date={self.due_date!r})"


@dataclass(repr=False)
class CallBrief:
    """One call, without transcript or recording. Printing it shows only the id and time."""

    id: str
    when: Optional[datetime] = None
    direction: Optional[str] = None  # inbound, outbound, internal, missed, forwarded or unknown
    status: Optional[str] = None
    duration_seconds: Optional[int] = None
    caller_name: Optional[str] = None
    caller_number: Optional[str] = None  # last four digits unless the client has mask_numbers=False
    callee_name: Optional[str] = None
    callee_number: Optional[str] = None
    summary: Optional[str] = None
    key_points: List[str] = field(default_factory=list)  # from brief(); empty in list results
    tasks: List[TaskBrief] = field(default_factory=list)  # from brief(); see task_count in list results
    task_count: Optional[int] = None
    sentiment: Optional[str] = None
    sentiment_score: Optional[int] = None
    topics: List[str] = field(default_factory=list)
    alerts: List[str] = field(default_factory=list)  # names of the alerts the call raised (brief() only)
    location_id: Optional[str] = None
    link: Optional[str] = None  # the call's page in the app (an id-only address)

    def __repr__(self) -> str:
        return f"CallBrief(id={self.id!r}, when={self.when.isoformat() if self.when else None!r})"

    __str__ = __repr__


@dataclass(repr=False)
class AlertBrief:
    """One First Alert hit. Printing it shows only the id and time."""

    id: str
    call_id: Optional[str] = None
    when: Optional[datetime] = None
    alerts: List[str] = field(default_factory=list)  # the alert (rule) names that fired
    caller_name: Optional[str] = None
    caller_number: Optional[str] = None
    callee_name: Optional[str] = None
    callee_number: Optional[str] = None
    summary: Optional[str] = None
    sentiment: Optional[str] = None
    sentiment_score: Optional[int] = None
    topics: List[str] = field(default_factory=list)
    holder: Optional[str] = None  # not filled in by this helper: always None
    call: Optional[CallBrief] = None  # set by alert()
    link: Optional[str] = None  # the alert's page in the app (an id-only address)

    def __repr__(self) -> str:
        return f"AlertBrief(id={self.id!r}, when={self.when.isoformat() if self.when else None!r})"

    __str__ = __repr__


@dataclass
class TeamView:
    team: str  # location id
    since: datetime
    until: datetime
    counts: Dict[str, int] = field(default_factory=dict)
    alerts: List[AlertBrief] = field(default_factory=list)
    open_tasks: List[TaskBrief] = field(default_factory=list)
    briefs: List[CallBrief] = field(default_factory=list)


@dataclass
class TopicsView:
    since: datetime
    until: datetime
    calls: Dict[str, int] = field(default_factory=dict)  # total, answered, unanswered
    topics: List[Dict[str, Any]] = field(default_factory=list)  # name, slug, call_count
    rising: List[Dict[str, Any]] = field(default_factory=list)  # name, slug, call_count, percentage_change


@dataclass
class Reference:
    """An id to pass to another system in place of content."""

    kind: str  # "call" or "alert"
    id: str
    link: Optional[str] = None  # the page in the app: <app_url>/after-call-copilot/calls/<id> or .../first-alert-copilot/alerts/<id>


def _id(value: Any, name: str) -> str:
    """An id argument: the path rule, with nothing trimmed (" a" is a caller bug and is refused)."""
    return check_path_value(value, name)


def _check_team(team: Any) -> None:
    if team is None or isinstance(team, TeamRef) or hasattr(team, "location_id"):
        return
    if not isinstance(team, str) or not team.strip():
        raise InvalidRequestError("team: a TeamRef, a location id or a team name")


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_due(due: Any) -> None:
    """A date or "YYYY-MM-DD", the same on every Python version (3.11 also parses "20261102")."""
    if due is None or (isinstance(due, date) and not isinstance(due, datetime)):
        return
    if isinstance(due, str) and _DATE_RE.fullmatch(due):
        try:
            date.fromisoformat(due)
            return
        except ValueError:
            pass
    raise InvalidRequestError("due: a date (YYYY-MM-DD)")


class Conversations(Namespace):
    """A signed-in person's calls, tasks and alerts (user login)."""

    def __init__(self, client: Any):
        super().__init__(client)
        self._me: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ plumbing

    def _require_user(self) -> Dict[str, Any]:
        if self._me is None:
            self._me = unwrap(self._c.account.get_me()) or {}
        if self._me.get("role") != "frontline_user":
            raise WrongLoginError(self._me.get("role"), "user")
        return self._me

    def _mask(self, number: Optional[str]) -> Optional[str]:
        return mask_number(number) if self._c.mask_numbers else number

    def _mask_name(self, name: Optional[str]) -> Optional[str]:
        return mask_name(name) if self._c.mask_numbers else name

    def _link(self, kind: str, item_id: str) -> Optional[str]:
        if not isinstance(item_id, str) or not ID_RE.fullmatch(item_id):
            return None  # only plain ids go into an app link
        page = "after-call-copilot/calls" if kind == "call" else "first-alert-copilot/alerts"
        return f"{self._c.app_url}/{page}/{quote(item_id, safe='')}"

    @staticmethod
    def _limit(limit: int, top: int) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= top:
            raise InvalidRequestError(f"limit: 1 to {top}")
        return limit

    @staticmethod
    def _when(value: When, name: str) -> datetime:
        if isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is None or parsed.tzinfo is None:
                raise InvalidRequestError(f"{name}: an RFC 3339 date-time with a time zone")
            return parsed
        if not isinstance(value, datetime):
            raise InvalidRequestError(f"{name}: a datetime")
        if value.tzinfo is None:
            raise InvalidRequestError(f"{name}: a datetime with a time zone")
        return value

    def _window(self, day: Optional[Union[date, datetime]], since: Optional[When], until: Optional[When],
                default_days: Optional[int] = None) -> tuple:
        """(start, end). Default: today (local time), or the last ``default_days`` days. At most 31 days."""
        if day is not None and (since is not None or until is not None):
            raise InvalidRequestError("Pass day, or since/until, not both")
        if day is not None:
            if isinstance(day, datetime):
                d = self._when(day, "day")
                start = d.replace(hour=0, minute=0, second=0, microsecond=0)
            elif isinstance(day, date):
                start = _local_midnight(day)
            else:
                raise InvalidRequestError("day: a date")
            if isinstance(day, datetime):
                return start, start + timedelta(days=1) - timedelta(seconds=1)
            return start, _local_midnight(day + timedelta(days=1)) - timedelta(seconds=1)
        end = self._when(until, "until") if until is not None else datetime.now().astimezone()
        if since is not None:
            start = self._when(since, "since")
        elif default_days:
            start = end - timedelta(days=default_days)
        else:
            start = _local_midnight(end.astimezone().date())
        if end <= start:
            raise InvalidRequestError("until: must be after since")
        if end - start > timedelta(days=MAX_WINDOW_DAYS):
            raise InvalidRequestError(f"since/until: the window is at most {MAX_WINDOW_DAYS} days")
        return start, end

    def _team_id(self, team: Optional[Union[str, TeamRef]]) -> Optional[str]:
        if team is None:
            return None
        if isinstance(team, TeamRef):
            return team.location_id
        if hasattr(team, "location_id"):
            return getattr(team, "location_id")
        if isinstance(team, str) and is_uuid(team.strip()):
            return team.strip().lower()
        if isinstance(team, str):
            for t in self.teams():
                if t.name == team:
                    return t.location_id
        raise InvalidRequestError(f"Unknown team {team!r}: use a TeamRef, its location id or its name")

    def _pages(self, fetch, limit: int) -> List[Any]:
        out: List[Any] = []
        cursor = None
        while len(out) < limit:
            page: Page = fetch(min(_PAGE, limit - len(out)), cursor)
            out.extend(page.items)
            if not page.has_more or not page.next_cursor:
                break
            cursor = page.next_cursor
        return out[:limit]

    def _brief_from_row(self, row: Mapping[str, Any]) -> CallBrief:
        return CallBrief(
            id=row.get("id") or "",
            when=_parse_time(row.get("call_date")),
            direction=row.get("call_type"),
            status=row.get("status"),
            duration_seconds=row.get("duration"),
            caller_name=self._mask_name(row.get("caller_name")),
            caller_number=self._mask(row.get("caller_number")),
            callee_name=self._mask_name(row.get("callee_name")),
            callee_number=self._mask(row.get("callee_number")),
            summary=row.get("summary"),
            task_count=row.get("task_count"),
            sentiment=row.get("sentiment") or row.get("sentiment_label"),
            sentiment_score=row.get("sentiment_score"),
            location_id=row.get("location_id"),
            link=self._link("call", row.get("id") or ""),
        )

    def _alert_from_row(self, row: Mapping[str, Any]) -> AlertBrief:
        return AlertBrief(
            id=row.get("id") or "",
            call_id=row.get("call_id"),
            when=_parse_time(row.get("call_date")),
            alerts=list(row.get("keywords") or []),
            caller_name=self._mask_name(row.get("caller_name")),
            caller_number=self._mask(row.get("caller_number")),
            callee_name=self._mask_name(row.get("callee_name")),
            callee_number=self._mask(row.get("callee_number")),
            summary=row.get("summary"),
            sentiment=row.get("sentiment") or row.get("sentiment_label"),
            sentiment_score=row.get("sentiment_score"),
            topics=list(row.get("topics") or []),
            link=self._link("alert", row.get("id") or ""),
        )

    @staticmethod
    def _task_from_row(row: Mapping[str, Any]) -> TaskBrief:
        return TaskBrief(id=row.get("id") or "", title=row.get("title"), status=row.get("status"),
                         due_date=row.get("due_date"), call_id=row.get("call_id"), description=row.get("description"))

    # ------------------------------------------------------------------ who

    def me(self) -> Me:
        """Who is signed in, and their teams. (Their own lines are not readable with a user login yet.)"""
        me = self._require_user()
        name = me.get("display_name") or " ".join(x for x in (me.get("first_name"), me.get("last_name")) if x) or None
        return Me(user_id=me.get("id") or "", email=me.get("email"), name=name, role=me.get("role"),
                  company_id=me.get("company_id"), teams=self.teams())

    def teams(self) -> List[TeamRef]:
        """The teams (locations) this person can see: those with ``kind == "team"`` first, in name order, then
        Management (``kind == "management"``) last. Pick "my team" by ``kind == "team"``."""
        self._require_user()
        out = []
        for loc in self._c.account.iter_visible_locations():
            name = loc.get("location_name") or ""
            out.append(TeamRef(location_id=loc.get("id") or "", name=name,
                               kind="management" if name.endswith(" - Management") else "team"))
        return sorted(out, key=lambda t: (t.kind != "team", t.name))

    # ------------------------------------------------------------------ calls

    def calls(self, *, day: Optional[Union[date, datetime]] = None, since: Optional[When] = None,
              until: Optional[When] = None, team: Optional[Union[str, TeamRef]] = None,
              number: Optional[str] = None, search: Optional[str] = None, limit: int = 50) -> List[CallBrief]:
        """Calls, newest first, as briefs. Default: today. The window is at most 31 days and ``limit`` at
        most 200. ``number`` and ``search`` share the API's one search field: pass one or the other."""
        limit = self._limit(limit, MAX_LIMIT)
        start, end = self._window(day, since, until)
        term = _search_term(number, search, ("number", "search"))
        _check_team(team)
        self._require_user()
        lid = self._team_id(team)
        rows = self._pages(lambda n, cur: self._c.calls.list_calls(
            date_from=start, date_to=end, search=term, location_id=lid, limit=n, cursor=cur), limit)
        return [self._brief_from_row(r) for r in rows]

    def brief(self, call_id: str) -> CallBrief:
        """One call: when, direction, parties, summary, key points, tasks, sentiment, topics and the alerts
        it raised. No transcript and no recording."""
        call_id = _id(call_id, "call_id")
        self._require_user()
        data = unwrap(self._c.calls.get_call(call_id)) or {}
        b = self._brief_from_row(data)
        analysis = data.get("analysis") or {}
        summ = analysis.get("summary") or {}
        b.summary = b.summary or summ.get("text")
        b.key_points = list(summ.get("key_points") or [])
        b.sentiment = b.sentiment or (analysis.get("sentiment") or {}).get("overall")
        b.topics = [t.get("name") for t in analysis.get("topics") or [] if isinstance(t, dict) and t.get("name")]
        b.tasks = [self._task_from_row(dict(t, call_id=b.id)) for t in data.get("tasks") or []]
        b.task_count = data.get("task_count", len(b.tasks))
        if b.when is not None:
            day0 = b.when.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            page = self._c.alerts.list_alerts(date_from=day0, date_to=day0 + timedelta(days=1) - timedelta(seconds=1),
                                              limit=_PAGE)
            names: List[str] = []
            for a in page.items:
                if a.get("call_id") == b.id:
                    names.extend(k for k in a.get("keywords") or [] if k not in names)
            b.alerts = names
        return b

    def transcript(self, call_id: str) -> List[Dict[str, Any]]:
        """The transcript of one call: segments with ``time``, ``speaker``, ``name`` and ``text``."""
        call_id = _id(call_id, "call_id")
        self._require_user()
        data = unwrap(self._c.calls.get_call_transcript(call_id)) or {}
        return data.get("transcript") or []

    def recording_link(self, call_id: str) -> Optional[RecordingLink]:
        """A link to the call's audio that expires, or None when the call has no recording. The SDK
        never downloads the audio. Treat the link as a secret: never log or store it."""
        call_id = _id(call_id, "call_id")
        self._require_user()
        return self._c.intelligence.get_recording_url(call_id)

    def caller_history(self, number: str, *, limit: int = 10) -> List[CallBrief]:
        """Recent briefs for one caller (the last 31 days), for use before a callback. ``limit`` at most 50."""
        limit = self._limit(limit, MAX_HISTORY)
        term = _search_term(check_text(number, "number", min_len=2), None, ("number", "search"))
        start, end = self._window(None, None, None, default_days=MAX_WINDOW_DAYS)
        self._require_user()
        rows = self._pages(lambda n, cur: self._c.calls.list_calls(
            date_from=start, date_to=end, search=term, limit=n, cursor=cur), limit)
        return [self._brief_from_row(r) for r in rows]

    # ------------------------------------------------------------------ tasks and alerts

    def open_tasks(self, *, due: Optional[Union[date, str]] = None,
                   team: Optional[Union[str, TeamRef]] = None) -> List[TaskBrief]:
        """Open tasks (up to 200), each with the id of the call it came from. ``due``: only tasks due that day."""
        _check_due(due)
        _check_team(team)
        self._require_user()
        lid = self._team_id(team)
        rows = self._pages(lambda n, cur: self._c.tasks.list_tasks(
            status="open", due_on=due, location_id=lid, limit=n, cursor=cur), MAX_LIMIT)
        return [self._task_from_row(r) for r in rows]

    def alerts(self, *, since: Optional[When] = None, until: Optional[When] = None,
               team: Optional[Union[str, TeamRef]] = None, status: Optional[str] = None,
               limit: int = 50) -> List[AlertBrief]:
        """Alerts on this person's teams, newest first. Default: today; at most 31 days and 200 alerts.
        ``status`` is refused: filter by status or assignee with ``client.alerts.list_alerts``."""
        if status is not None:
            raise InvalidRequestError("status: not a filter of this helper; use client.alerts.list_alerts(status=...)")
        limit = self._limit(limit, MAX_LIMIT)
        start, end = self._window(None, since, until)
        _check_team(team)
        self._require_user()
        lid = self._team_id(team)
        rows = self._pages(lambda n, cur: self._c.alerts.list_alerts(
            date_from=start, date_to=end, location_id=lid, limit=n, cursor=cur), limit)
        return [self._alert_from_row(r) for r in rows]

    def alert(self, alert_id: str) -> Optional[AlertBrief]:
        """One alert with its call brief, or None when this login cannot see it."""
        aid = _id(alert_id, "alert_id").lower()
        self._require_user()
        page = self._c.alerts.list_alerts(search=aid, limit=10)
        row = next((a for a in page.items if a.get("id") == aid), None)
        if row is None:
            return None
        out = self._alert_from_row(row)
        if out.call_id:
            out.call = self.brief(out.call_id)
        return out

    def team_view(self, team: Union[str, TeamRef], *, day: Optional[Union[date, datetime]] = None,
                  since: Optional[When] = None, until: Optional[When] = None) -> TeamView:
        """For a manager: one team's counts, alerts, open tasks and briefs (up to 200) for a day or a
        window of at most 31 days. Default: today."""
        if team is None:
            raise InvalidRequestError("team is required")
        _check_team(team)
        start, end = self._window(day, since, until)
        self._require_user()
        lid = self._team_id(team)
        first = self._c.calls.list_calls(date_from=start, date_to=end, location_id=lid, limit=_PAGE)
        rows = list(first.items)
        if first.has_more and first.next_cursor:
            rows += self._c.calls.list_calls(date_from=start, date_to=end, location_id=lid, limit=_PAGE,
                                             cursor=first.next_cursor).items
        data = first.raw.get("data") if isinstance(first.raw, dict) else None
        summary = (data or {}).get("summary") if isinstance(data, dict) else None
        counts = {k: v for k, v in (summary or {}).items() if isinstance(v, int)}
        alerts = self._pages(lambda n, cur: self._c.alerts.list_alerts(
            date_from=start, date_to=end, location_id=lid, limit=n, cursor=cur), MAX_LIMIT)
        tasks = self._pages(lambda n, cur: self._c.tasks.list_tasks(
            status="open", location_id=lid, limit=n, cursor=cur), MAX_LIMIT)
        return TeamView(team=lid, since=start, until=end, counts=counts,
                        alerts=[self._alert_from_row(a) for a in alerts],
                        open_tasks=[self._task_from_row(t) for t in tasks],
                        briefs=[self._brief_from_row(r) for r in rows[:MAX_LIMIT]])

    def topics(self, *, since: Optional[When] = None, until: Optional[When] = None,
               team: Optional[Union[str, TeamRef]] = None) -> TopicsView:
        """What customers are raising and which topics are rising. Default: the last 7 days; at most 31.
        Needs Insights Hub access."""
        start, end = self._window(None, since, until, default_days=7)
        _check_team(team)
        self._require_user()
        lid = self._team_id(team)
        data = unwrap(self._c.insights.get_insights_dashboard(start=start, end=end, location_id=lid)) or {}
        stats = data.get("stats") or {}
        rising = [dict(t) for t in data.get("trending_topics") or [] if (t.get("percentage_change") or 0) > 0]
        rising.sort(key=lambda t: t.get("percentage_change") or 0, reverse=True)
        for t in rising:
            t.pop("trend_data", None)
        return TopicsView(
            since=start, until=end,
            calls={"total": stats.get("total_calls", 0), "answered": stats.get("answered_calls", 0),
                   "unanswered": stats.get("unanswered_calls", 0)},
            topics=[dict(t) for t in data.get("topic_call_volumes") or []],
            rising=rising)

    # ------------------------------------------------------------------ passing on

    def reference(self, call_or_alert: Union[CallBrief, AlertBrief, FirstAlertEvent, str]) -> Reference:
        """The id and its page in the app, for passing to another system in place of content. A string is
        taken as a call id. The link uses the client's ``app_url`` (default https://app.intelligence.cloud)."""
        if isinstance(call_or_alert, CallBrief):
            kind, item = "call", call_or_alert.id
        elif isinstance(call_or_alert, AlertBrief):
            kind, item = "alert", call_or_alert.id
        elif isinstance(call_or_alert, FirstAlertEvent):
            kind, item = "alert", call_or_alert.alert_id
        elif isinstance(call_or_alert, str) and call_or_alert:
            kind, item = "call", call_or_alert
        else:
            raise InvalidRequestError("call_or_alert: a CallBrief, an AlertBrief, a FirstAlertEvent or a call id")
        if not ID_RE.fullmatch(item):
            raise InvalidRequestError("call_or_alert: an id of letters, digits, '-' and '_' (at most 128)")
        return Reference(kind=kind, id=item, link=self._link(kind, item))

    @staticmethod
    def parse_first_alert_event(payload: Any) -> FirstAlertEvent:
        """A typed First Alert event, beside ``parse_after_call_event``. See
        :func:`intelligence_cloud.parse_first_alert_event`."""
        return parse_first_alert_event(payload)
