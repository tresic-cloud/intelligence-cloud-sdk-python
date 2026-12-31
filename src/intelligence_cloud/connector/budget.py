"""Daily budgets, per signed-in user, kept in a small local counter file that survives restarts.

The file holds only the date, a hash of the user id and two counts::

    {"date": "2026-12-01", "users": {"<sha256 of user id, 16 hex>": {"content": 42, "aggregate": 7}}}

**Atomic.** A tool call first *reserves* the most it could cost (its ``limit`` times its cost per item, or
what is left if that is less), under the lock file, before it runs; afterwards the unused part is refunded
(all of it when the tool fails). Parallel calls therefore never spend more than the budget: a call that
finds nothing left is refused before it reaches the service. A process that stops between the two keeps the
reservation spent.

**The day** follows this computer's local date: a file dated before today starts a new day.

**Fails closed.** A file that exists but cannot be read, has a date that is not exactly YYYY-MM-DD on a real
day, or is dated in the future, closes the budget for
the rest of today (the file is rewritten as ``{"date": today, "closed": true}``). A missing file is a fresh
day: it cannot be told apart from first use. Limits live in :mod:`.policy`.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import policy
from .config import file_lock, write_json
from .errors import ConnectorError

BUDGET_FILE = "budget.json"
CONTENT = "content"
AGGREGATE = "aggregate"
ANALYSIS = "analysis"
SCANNED = "scanned"
FACTS = "facts"
LIMITS = {CONTENT: policy.DAILY_CONTENT_ITEMS, AGGREGATE: policy.DAILY_AGGREGATE_REQUESTS,
          ANALYSIS: policy.DAILY_ANALYSIS_READS, SCANNED: policy.DAILY_SCANNED_ROWS, FACTS: policy.DAILY_FACT_ROWS}


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _valid_day(value: Any) -> bool:
    """A real calendar date written exactly as YYYY-MM-DD; anything else closes the day."""
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def user_key(user_id: str) -> str:
    return hashlib.sha256(("ic-connector:" + str(user_id)).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Usage:
    used: int
    limit: int

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)


@dataclass(frozen=True)
class Reservation:
    user_id: str
    kind: str
    day: str
    amount: int


def _until_midnight(now: datetime) -> str:
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
    hours = max(1, round((midnight - now.replace(tzinfo=None)).total_seconds() / 3600))
    return f"in about {hours} hour{'s' if hours != 1 else ''}"


WHAT = {CONTENT: f"call items (a call, alert or task = 1, a transcript or recording = {policy.TRANSCRIPT_COST})",
        AGGREGATE: "summary requests (topics, who am I, links)",
        ANALYSIS: "analysis reads (counts and list pages for trends and call facts)",
        SCANNED: "call and alert rows read for analysis",
        FACTS: "call fact rows"}


class BudgetExhausted(ConnectorError):
    def __init__(self, kind: str, limit: int, now: datetime):
        what = WHAT[kind]
        super().__init__("budget_exhausted",
                         f"Today's limit of {limit:,} {what} for this person is used up. It resets at midnight, "
                         f"local time ({_until_midnight(now)}).", 429)


class BudgetClosed(ConnectorError):
    def __init__(self, now: datetime):
        super().__init__("budget_unavailable",
                         "The connector's daily counter could not be read, so it returns no call data for the rest "
                         f"of today. It opens again at midnight, local time ({_until_midnight(now)}).", 429)


class Budget:
    def __init__(self, folder: Path, clock: Callable[[], datetime] = datetime.now):
        self.path = folder / BUDGET_FILE
        self.lock_path = folder / "budget.lock"
        self._clock = clock

    def _today(self) -> str:
        return self._clock().date().isoformat()

    def _close(self) -> None:
        write_json(self.path, {"date": self._today(), "closed": True})
        raise BudgetClosed(self._clock())

    def _load(self) -> Dict:
        """Today's data. Call with the lock held. Raises BudgetClosed when the day is closed."""
        today = self._today()
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"date": today, "users": {}}  # missing (even if the folder vanished): a fresh day, as documented
        except (OSError, UnicodeDecodeError):
            self._close()
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not _valid_day(data.get("date")):
            self._close()
        if data["date"] > today:
            self._close()
        if data["date"] < today:
            return {"date": today, "users": {}}
        if data.get("closed") is True:
            raise BudgetClosed(self._clock())
        if not isinstance(data.get("users"), dict):
            self._close()
        return data

    def _save(self, data: Dict) -> None:
        write_json(self.path, {"date": data["date"],
                               "users": {k: {kk: vv for kk, vv in v.items() if kk in LIMITS and isinstance(vv, int)}
                                         for k, v in data["users"].items() if isinstance(v, dict)}})

    @staticmethod
    def _used(data: Dict, user_id: str, kind: str) -> int:
        row = data["users"].get(user_key(user_id)) or {}
        used = row.get(kind, 0) if isinstance(row, dict) else LIMITS[kind]
        return used if isinstance(used, int) and not isinstance(used, bool) and used >= 0 else LIMITS[kind]

    def _set(self, data: Dict, user_id: str, kind: str, used: int) -> None:
        row = data["users"].get(user_key(user_id))
        if not isinstance(row, dict):
            row = data["users"][user_key(user_id)] = {}
        row[kind] = used
        self._save(data)

    def usage(self, user_id: str, kind: str) -> Usage:
        with file_lock(self.lock_path):
            try:
                data = self._load()
            except BudgetClosed:
                return Usage(LIMITS[kind], LIMITS[kind])
            return Usage(self._used(data, user_id, kind), LIMITS[kind])

    def only_user(self) -> Optional[str]:
        """The hash of the one person the counter holds today, or None (read only; for status when the signed-in
        person cannot be read)."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        users = data.get("users") if isinstance(data, dict) and data.get("date") == self._today() else None
        return next(iter(users)) if isinstance(users, dict) and len(users) == 1 else None

    def usage_by_key(self, key: str, kind: str) -> Usage:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        row = data["users"].get(key) or {}
        used = row.get(kind, 0)
        return Usage(used if isinstance(used, int) and not isinstance(used, bool) and used >= 0 else LIMITS[kind],
                     LIMITS[kind])

    def reserve(self, user_id: str, kind: str, most: int, need: int = 1) -> Reservation:
        """Reserve up to ``most`` (at least ``need``) under the lock, before the tool runs. Raises
        BudgetExhausted when fewer than ``need`` are left, BudgetClosed when the day is closed."""
        with file_lock(self.lock_path):
            data = self._load()
            used = self._used(data, user_id, kind)
            left = max(0, LIMITS[kind] - used)
            if left < need:
                raise BudgetExhausted(kind, LIMITS[kind], self._clock())
            amount = min(max(most, need), left)
            self._set(data, user_id, kind, used + amount)
            return Reservation(user_id, kind, data["date"], amount)

    def refund(self, reservation: Reservation, n: Optional[int] = None) -> Usage:
        """Give back ``n`` (default: all) of a reservation, if it is still the same day."""
        n = reservation.amount if n is None else max(0, min(n, reservation.amount))
        with file_lock(self.lock_path):
            try:
                data = self._load()
            except BudgetClosed:
                return Usage(LIMITS[reservation.kind], LIMITS[reservation.kind])
            used = self._used(data, reservation.user_id, reservation.kind)
            if n and data["date"] == reservation.day:
                used = max(0, used - n)
                self._set(data, reservation.user_id, reservation.kind, used)
            return Usage(used, LIMITS[reservation.kind])

    def spend(self, user_id: str, kind: str, n: int) -> Usage:
        """Spend ``n`` at once, up to the limit (for tests and status tools)."""
        with file_lock(self.lock_path):
            data = self._load()
            used = min(LIMITS[kind], self._used(data, user_id, kind) + max(0, n))
            self._set(data, user_id, kind, used)
            return Usage(used, LIMITS[kind])
