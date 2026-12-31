"""Argument checks and the shapes tools share. Messages here never repeat the value that was passed."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ...conversations import AlertBrief, CallBrief, TaskBrief, digit_runs, mask_name
from ..errors import ConnectorError
from .registry import SCALAR, ToolSpec

MAX_TEXT = 200
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def bad(message: str) -> ConnectorError:
    return ConnectorError("invalid_argument", message, 400)


def check_args(spec: ToolSpec, args: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The arguments, checked against the tool's schema. Unknown names, wrong types, out-of-range numbers and
    text longer than 200 characters are refused."""
    args = dict(args or {})
    unknown = sorted(set(args) - set(spec.params))
    if unknown:
        raise bad(f"{spec.name} takes: {', '.join(sorted(spec.params)) or 'no arguments'}.")
    for name in spec.required:
        if args.get(name) in (None, ""):
            raise bad(f"{spec.name} needs {name}.")
    out: Dict[str, Any] = {}
    for name, value in args.items():
        if value is None:
            continue
        schema = spec.params[name]
        kind = schema.get("type")
        if kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise bad(f"{name}: a whole number.")
            lo, hi = schema.get("minimum"), schema.get("maximum")
            if (lo is not None and value < lo) or (hi is not None and value > hi):
                raise bad(f"{name}: from {lo} to {hi}.")
        elif kind == "boolean":
            if not isinstance(value, bool):
                raise bad(f"{name}: true or false.")
        elif kind == "string":
            if not isinstance(value, str) or not value.strip():
                raise bad(f"{name}: text.")
            if len(value) > MAX_TEXT:
                raise bad(f"{name}: at most {MAX_TEXT} characters.")
            if "enum" in schema and value not in schema["enum"]:
                raise bad(f"{name}: one of {', '.join(schema['enum'])}.")
        out[name] = value
    for group in spec.one_of:
        given = [g for g in group if g in out]
        if len(given) > 1:
            raise bad(f"Pass only one of {', '.join(group)}.")
    return out


def day_arg(value: Optional[str]) -> Optional[date]:
    if value is None:
        return None
    if not _DAY.fullmatch(value):
        raise bad("day: a date, YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise bad("day: a real date, YYYY-MM-DD.") from None


def iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if isinstance(value, datetime) else None


# ---------------------------------------------------------------------------------------------- shapes

DAY = {"type": "string", "description": "A day, YYYY-MM-DD (midnight to midnight, this computer's time zone)."}
SINCE = {"type": "string", "description": "Start, RFC 3339 with a time zone (2026-12-01T08:00:00-05:00)."}
UNTIL = {"type": "string", "description": "End, RFC 3339 with a time zone. Default: now. At most 31 days after since."}
TEAM = {"type": "string", "description": "A team's name or id, from my_setup. Default: every team you can see."}
CALL_ID = {"type": "string", "description": "A call id, from find_calls, alerts or caller_history."}


def limit_param(default: int, top: int) -> Dict[str, Any]:
    return {"type": "integer", "minimum": 1, "maximum": top, "default": default,
            "description": f"How many to return, 1 to {top} (default {default})."}


BRIEF_FIELDS = {
    "id": SCALAR, "when": SCALAR, "direction": SCALAR, "status": SCALAR, "duration_seconds": SCALAR,
    "caller_name": SCALAR, "caller_number": SCALAR, "callee_name": SCALAR, "callee_number": SCALAR,
    "summary": SCALAR, "sentiment": SCALAR, "task_count": SCALAR, "team_id": SCALAR, "link": SCALAR,
}
TASK_FIELDS = {"id": SCALAR, "title": SCALAR, "status": SCALAR, "due_date": SCALAR, "call_id": SCALAR,
               "description": SCALAR}
CALL_FIELDS = dict(BRIEF_FIELDS, key_points=[SCALAR], tasks=[TASK_FIELDS], topics=[SCALAR], alerts=[SCALAR])
ALERT_FIELDS = {"id": SCALAR, "call_id": SCALAR, "when": SCALAR, "alerts": [SCALAR], "caller_name": SCALAR,
                "caller_number": SCALAR, "callee_name": SCALAR, "callee_number": SCALAR, "summary": SCALAR,
                "sentiment": SCALAR, "link": SCALAR}


def mask_label(name: Any) -> Any:
    """The connector's stricter rule for names and speaker labels: a name that holds five or more digits in
    total has every digit run replaced by ``***``, the last run keeping its last four digits ("five5five
    1234567" -> "five***five ***4567"). The SDK's own rule masks only runs of five or more."""
    if not isinstance(name, str) or not name:
        return name
    runs = digit_runs(name)
    if sum(len(d) for _, _, d in runs) < 5:
        return name
    out, pos = [], 0
    for i, (start, end, digits) in enumerate(runs):
        before = name[pos:start]
        marker = "" if before.endswith("***") else "***"  # already masked once (by the SDK's rule)
        out.append(before)
        out.append(marker + (digits[-4:] if i == len(runs) - 1 else ""))
        pos = end
    out.append(name[pos:])
    return "".join(out)


def name_label(name: Any) -> Any:
    """An alert or topic name as the connector shows it: digit runs masked by both rules."""
    return mask_label(mask_name(name)) if isinstance(name, str) else name


def name_labels(names: Any) -> List[Any]:
    return [name_label(n) for n in names or []]


def brief_dict(b: CallBrief) -> Dict[str, Any]:
    return {"id": b.id, "when": iso(b.when), "direction": b.direction, "status": b.status,
            "duration_seconds": b.duration_seconds, "caller_name": mask_label(b.caller_name),
            "caller_number": b.caller_number,
            "callee_name": mask_label(b.callee_name), "callee_number": b.callee_number, "summary": b.summary,
            "sentiment": b.sentiment, "task_count": b.task_count, "team_id": b.location_id, "link": b.link}


def task_dict(t: TaskBrief) -> Dict[str, Any]:
    return {"id": t.id, "title": t.title, "status": t.status, "due_date": t.due_date, "call_id": t.call_id,
            "description": t.description}


def call_dict(b: CallBrief) -> Dict[str, Any]:
    d = brief_dict(b)
    d.update(key_points=list(b.key_points), tasks=[task_dict(t) for t in b.tasks], topics=name_labels(b.topics),
             alerts=name_labels(b.alerts))
    return d


def alert_dict(a: AlertBrief) -> Dict[str, Any]:
    return {"id": a.id, "call_id": a.call_id, "when": iso(a.when), "alerts": name_labels(a.alerts),
            "caller_name": mask_label(a.caller_name), "caller_number": a.caller_number,
            "callee_name": mask_label(a.callee_name),
            "callee_number": a.callee_number, "summary": a.summary, "sentiment": a.sentiment, "link": a.link}


def capped(items: List[Any], allowed: int) -> List[Any]:
    return items[:max(0, allowed)]
