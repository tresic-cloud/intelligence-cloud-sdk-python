"""Tools that return no call text: who is signed in, topic counts and app links. Each spends one request from
the daily aggregate budget, not call-content items.

The planned analysis tools (counts and trends by topic, sentiment, alert name, team and day; a table of
per-call facts with no free text) belong in a module of their own, listed in ``registry.TOOL_MODULES``.
"""
from __future__ import annotations

from typing import Any, Dict

from ...conversations import AlertBrief
from .common import SINCE, TEAM, UNTIL, iso
from .registry import AGGREGATE, SCALAR, Allowance, Output, ToolSpec


def whoami(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    me = reads.me()
    return Output({"name": me.name, "role": me.role,
                   "teams": [{"id": t.location_id, "name": t.name, "kind": t.kind} for t in me.teams]},
                  content=False)


def topics(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    view = reads.topics(since=args.get("since"), until=args.get("until"), team=args.get("team"))
    return Output({"since": iso(view.since), "until": iso(view.until), "calls": dict(view.calls),
                   "topics": [dict(t) for t in view.topics], "rising": [dict(t) for t in view.rising]})


def open_in_app(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    item = args["id"]
    ref = reads.reference(AlertBrief(id=item) if args["kind"] == "alert" else item)
    return Output({"kind": ref.kind, "id": ref.id, "link": ref.link}, content=False)


TOOLS = [
    ToolSpec(
        name="whoami", description="Who is signed in: name, role and the teams this login can see.",
        params={}, run=whoami, kind=AGGREGATE,
        fields={"name": SCALAR, "role": SCALAR, "teams": [{"id": SCALAR, "name": SCALAR, "kind": SCALAR}]}),
    ToolSpec(
        name="topics",
        description=("What customers are raising: call counts, topic volumes and rising topics. Default: the last "
                     "7 days; at most 31. Needs Insights Hub access."),
        params={"since": SINCE, "until": UNTIL, "team": TEAM}, run=topics, kind=AGGREGATE,
        fields={"since": SCALAR, "until": SCALAR,
                "calls": {"total": SCALAR, "answered": SCALAR, "unanswered": SCALAR},
                "topics": [{"name": SCALAR, "call_count": SCALAR}],
                "rising": [{"name": SCALAR, "call_count": SCALAR, "percentage_change": SCALAR}]}),
    ToolSpec(
        name="open_in_app", description="The app link for a call or an alert, to open it in Intelligence Cloud.",
        params={"kind": {"type": "string", "enum": ["call", "alert"], "description": "call or alert."},
                "id": {"type": "string", "description": "The call or alert id."}},
        required=("kind", "id"), run=open_in_app, kind=AGGREGATE,
        fields={"kind": SCALAR, "id": SCALAR, "link": SCALAR}),
]
