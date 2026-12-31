"""Tools that return call content. Each spends call-content items from the daily budget.

``transcript`` and ``recording_link`` are registered only when strict mode is off.
"""
from __future__ import annotations

from typing import Any, Dict

from .. import policy
from ..errors import ConnectorError
from .common import (
    ALERT_FIELDS, BRIEF_FIELDS, mask_label, CALL_FIELDS, CALL_ID, DAY, SINCE, TASK_FIELDS, TEAM, UNTIL, alert_dict, bad,
    brief_dict, call_dict, day_arg, iso, limit_param, task_dict,
)
from ...conversations import mask_name, mask_number
from .registry import SCALAR, Allowance, Output, ToolSpec, limit_or

HOLDER_NOTE = ("Who holds this alert is not available from the API. Open the link to see it, and to take or "
               "pass it, in the app.")


def _limit(args: Dict[str, Any], default: int, allowance: Allowance) -> int:
    return max(1, min(args.get("limit", default), allowance.items))


def find_calls(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    limit = _limit(args, policy.DEFAULT_LIST, allowance)
    briefs = reads.calls(day=day_arg(args.get("day")), since=args.get("since"), until=args.get("until"),
                         team=args.get("team"), search=args.get("search"), number=args.get("number"), limit=limit)
    calls = [brief_dict(b) for b in briefs]
    return Output({"calls": calls, "count": len(calls)}, items=len(calls))


def call(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    return Output({"call": call_dict(reads.brief(args["call_id"]))}, items=1)


def caller_history(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    number = args["number"]
    digits = sum(ch.isdigit() for ch in number)
    if digits < 2:
        raise bad("number: a phone number or extension, at least two digits.")
    limit = _limit(args, policy.DEFAULT_HISTORY, allowance)
    briefs = reads.caller_history(number, limit=limit)
    calls = [brief_dict(b) for b in briefs]
    return Output({"number": _echo(number), "calls": calls, "count": len(calls)}, items=len(calls))


def _echo(number: str) -> str:
    """The typed number, masked; a value too short to mask is never echoed."""
    masked = mask_number(number)
    return masked if isinstance(masked, str) and masked.startswith("***") else policy.NUMBER_NOT_SHOWN


def open_tasks(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    limit = _limit(args, policy.MAX_LIST, allowance)
    due = day_arg(args.get("due"))
    tasks = [task_dict(t) for t in reads.open_tasks(due=due, team=args.get("team"))][:limit]
    return Output({"tasks": tasks, "count": len(tasks)}, items=len(tasks))


def alerts(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    limit = _limit(args, policy.DEFAULT_LIST, allowance)
    rows = [alert_dict(a) for a in reads.alerts(since=args.get("since"), until=args.get("until"),
                                                team=args.get("team"), limit=limit)]
    return Output({"alerts": rows, "count": len(rows)}, items=len(rows))


def alert(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    a = reads.alert(args["alert_id"])
    if a is None:
        raise ConnectorError("not_found", "No alert with that id that this login can see.", 404)
    return Output({"alert": alert_dict(a), "call": call_dict(a.call) if a.call is not None else None,
                   "holder": None, "holder_note": HOLDER_NOTE, "link": a.link}, items=1)


def transcript(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    segments = reads.transcript(args["call_id"])
    # Names and speaker labels can hold a number: masked like caller names. Numbers spoken in the text are not.
    rows = [{"time": s.get("time"), "speaker": _masked_label(s.get("speaker")), "name": _masked_label(s.get("name")),
             "text": s.get("text")} for s in segments if isinstance(s, dict)]
    return Output({"call_id": args["call_id"], "segments": rows}, items=1)


def _masked_label(value: Any) -> Any:
    return mask_label(mask_name(value)) if isinstance(value, str) else value


def recording_link(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    link = reads.recording_link(args["call_id"])
    if link is None:
        return Output({"call_id": args["call_id"], "url": None, "expires_at": None,
                       "note": "This call has no recording."}, items=0)
    return Output({"call_id": args["call_id"], "url": link.url, "expires_at": iso(link.expires_at),
                   "note": "The link expires. Anyone with it can play the audio: do not share or store it."},
                  items=1)


TOOLS = [
    ToolSpec(
        name="find_calls",
        description=("Your calls, newest first, as short briefs (summary, parties with masked numbers, sentiment, "
                     "app link). Default: today. Filter by day or since/until (at most 31 days), team, and "
                     "search text or a number (one or the other)."),
        params={"day": DAY, "since": SINCE, "until": UNTIL, "team": TEAM,
                "search": {"type": "string", "description": "Words to look for in names and summaries."},
                "number": {"type": "string", "description": "A caller's number or an extension."},
                "limit": limit_param(policy.DEFAULT_LIST, policy.MAX_LIST)},
        one_of=(("day", "since"), ("day", "until"), ("search", "number")),
        most=limit_or(policy.DEFAULT_LIST), run=find_calls, fields={"calls": [BRIEF_FIELDS], "count": SCALAR}),
    ToolSpec(
        name="call",
        description=("One call: summary, key points, tasks, topics, sentiment, the alerts it raised and its app "
                     "link. No transcript."),
        params={"call_id": CALL_ID}, required=("call_id",), run=call, fields={"call": CALL_FIELDS}),
    ToolSpec(
        name="caller_history",
        description="Recent calls (last 31 days) with one number you give, before calling them back.",
        params={"number": {"type": "string", "description": "The caller's number."},
                "limit": limit_param(policy.DEFAULT_HISTORY, policy.MAX_LIST)},
        required=("number",), most=limit_or(policy.DEFAULT_HISTORY), run=caller_history,
        fields={"number": SCALAR, "calls": [BRIEF_FIELDS], "count": SCALAR}),
    ToolSpec(
        name="open_tasks",
        description="Open tasks from your calls, each with the id of the call it came from.",
        params={"due": {"type": "string", "description": "Only tasks due that day, YYYY-MM-DD."}, "team": TEAM,
                "limit": limit_param(policy.MAX_LIST, policy.MAX_LIST)},
        most=limit_or(policy.MAX_LIST), run=open_tasks, fields={"tasks": [TASK_FIELDS], "count": SCALAR}),
    ToolSpec(
        name="alerts",
        description="First Alert hits on your teams, newest first. Default: today; at most 31 days.",
        params={"since": SINCE, "until": UNTIL, "team": TEAM,
                "limit": limit_param(policy.DEFAULT_LIST, policy.MAX_LIST)},
        most=limit_or(policy.DEFAULT_LIST), run=alerts, fields={"alerts": [ALERT_FIELDS], "count": SCALAR}),
    ToolSpec(
        name="alert",
        description=("One alert with the brief of its call and its app link. Who holds the alert is not "
                     "available from the API; the link opens it in the app."),
        params={"alert_id": {"type": "string", "description": "An alert id, from alerts."}},
        required=("alert_id",), run=alert, cost=policy.ALERT_WITH_CALL_COST,
        fields={"alert": ALERT_FIELDS, "call": CALL_FIELDS, "holder": SCALAR, "holder_note": SCALAR, "link": SCALAR}),
    ToolSpec(
        name="transcript",
        description="The transcript of one call you name. One call per request.",
        params={"call_id": CALL_ID}, required=("call_id",), run=transcript, cost=policy.TRANSCRIPT_COST,
        strict=False,
        fields={"call_id": SCALAR, "segments": [{"time": SCALAR, "speaker": SCALAR, "name": SCALAR, "text": SCALAR}]}),
    ToolSpec(
        name="recording_link",
        description=("A link to one call's recording that expires. The connector never downloads the audio; "
                     "do not store or share the link."),
        params={"call_id": CALL_ID}, required=("call_id",), run=recording_link, cost=policy.RECORDING_COST,
        strict=False, fields={"call_id": SCALAR, "url": SCALAR, "expires_at": SCALAR, "note": SCALAR}),
]
