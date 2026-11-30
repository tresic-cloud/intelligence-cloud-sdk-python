"""Daily budgets, per signed-in user, kept in a small local counter file that survives restarts.

The file holds only the date, a hash of the user id and two counts::

    {"date": "2026-12-01", "users": {"<sha256 of user id, 16 hex>": {"content": 42, "aggregate": 7}}}

It is read and written under a lock file, so several connector processes share one budget. A new local day
starts every count at zero. Limits live in :mod:`.policy`.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict

from . import policy
from .config import file_lock, read_json, write_json
from .errors import ConnectorError

BUDGET_FILE = "budget.json"
CONTENT = "content"
AGGREGATE = "aggregate"
LIMITS = {CONTENT: policy.DAILY_CONTENT_ITEMS, AGGREGATE: policy.DAILY_AGGREGATE_REQUESTS}


def user_key(user_id: str) -> str:
    return hashlib.sha256(("ic-connector:" + str(user_id)).encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Usage:
    used: int
    limit: int

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)


class BudgetExhausted(ConnectorError):
    def __init__(self, kind: str, limit: int, now: datetime):
        midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
        hours = max(1, round((midnight - now.replace(tzinfo=None)).total_seconds() / 3600))
        what = ("call items (a call, alert or task = 1, a transcript or recording = 10)" if kind == CONTENT
                else "summary requests (topics, who am I, links)")
        super().__init__("budget_exhausted",
                         f"Today's limit of {limit} {what} for this sign-in is used up. It resets at midnight, "
                         f"local time (in about {hours} hour{'s' if hours != 1 else ''}).", 429)


class Budget:
    def __init__(self, folder: Path, clock: Callable[[], datetime] = datetime.now):
        self.path = folder / BUDGET_FILE
        self.lock_path = folder / "budget.lock"
        self._clock = clock

    def _today(self) -> str:
        return self._clock().date().isoformat()

    def _load(self) -> Dict:
        data = read_json(self.path)
        if data.get("date") != self._today() or not isinstance(data.get("users"), dict):
            return {"date": self._today(), "users": {}}
        return data

    def usage(self, user_id: str, kind: str) -> Usage:
        with file_lock(self.lock_path):
            row = self._load()["users"].get(user_key(user_id)) or {}
        used = row.get(kind, 0)
        return Usage(used if isinstance(used, int) and used >= 0 else LIMITS[kind], LIMITS[kind])

    def available(self, user_id: str, kind: str, need: int = 1) -> int:
        """How many items may be spent now (at most what is left). Raises BudgetExhausted when fewer than
        ``need`` are left."""
        u = self.usage(user_id, kind)
        if u.left < need:
            raise BudgetExhausted(kind, u.limit, self._clock())
        return u.left

    def spend(self, user_id: str, kind: str, n: int) -> Usage:
        if n <= 0:
            return self.usage(user_id, kind)
        with file_lock(self.lock_path):
            data = self._load()
            row = data["users"].setdefault(user_key(user_id), {})
            used = row.get(kind, 0)
            used = used if isinstance(used, int) and used >= 0 else LIMITS[kind]
            row[kind] = min(LIMITS[kind], used + n)
            write_json(self.path, {"date": data["date"],
                                   "users": {k: {kk: vv for kk, vv in v.items() if kk in LIMITS and isinstance(vv, int)}
                                             for k, v in data["users"].items() if isinstance(v, dict)}})
            return Usage(row[kind], LIMITS[kind])
