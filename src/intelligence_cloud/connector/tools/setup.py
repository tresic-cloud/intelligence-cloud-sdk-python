"""``my_setup``: how the person's service is set up, so an assistant can read the rest of the data correctly:
who they are, their company, products, teams (with each team's industry) and the alerts in use.

It carries no call text and no people but the person themselves. Teams and products come from what their key can
read. The alert rules cannot be read with a user's key, so alert names are the ones seen on recent alerts, and
the result says so.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Tuple

from ...errors import ApiError, AuthError
from .. import budget as budgets, policy
from .analysis import Meter, _alert_keep, scan
from .common import iso, name_label
from .registry import ANALYSIS, SCALAR, Allowance, Output, ToolSpec

PRODUCTS = {"after-call-copilot": "After Call Co-Pilot", "first-alert-copilot": "First Alert Co-Pilot",
            "insights-hub": "Insights Hub"}


def _keep(row: Dict[str, Any]) -> Dict[str, Any]:
    return dict(_alert_keep(row), team=row.get("location_name"))


def charges(args: Dict[str, Any], reads: Any) -> Dict[str, Tuple[int, int]]:
    return {budgets.ANALYSIS: (policy.SETUP_READS, policy.SETUP_READS),
            budgets.SCANNED: (policy.SETUP_ALERT_ROWS, 0)}


def my_setup(reads: Any, args: Dict[str, Any], allowance: Allowance) -> Output:
    me = reads.me()
    where = {loc.get("id"): loc for loc in reads.visible_locations()}
    products = reads.profile()["enabled_products"]
    names: Counter = Counter()
    by_team: Dict[str, Counter] = defaultdict(Counter)
    complete = False
    meter = Meter(allowance)
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=policy.SETUP_DAYS)
    cap = min(policy.SETUP_ALERT_ROWS, allowance.budget.get(budgets.SCANNED, 0))
    if "first-alert-copilot" in products and cap:
        try:
            found = scan(reads.alert_page, since, until, None, cap, _keep, meter)
            complete = not found.truncated
            for row in found.rows:
                for n in {name_label(x) for x in row["names"]}:
                    names[n] += 1
                    by_team[row.get("team") or ""][n] += 1
        except AuthError:
            raise
        except ApiError:
            complete = False
    teams = []
    for t in me.teams:
        loc = where.get(t.location_id) or {}
        teams.append({"id": t.location_id, "name": t.name, "kind": t.kind, "industry": loc.get("vertical_name"),
                      "city": loc.get("city"), "state": loc.get("state"),
                      "alerts_seen": [n for n, _ in by_team.get(t.name, Counter()).most_common()]})
    company = next((loc.get("company_name") for loc in where.values() if loc.get("company_name")), None)
    return Output({"person": {"name": me.name, "email": me.email}, "company": company,
                   "products": [PRODUCTS.get(p, p) for p in products], "teams": teams,
                   "local_time": datetime.now().astimezone().isoformat(timespec="minutes"),
                   "alerts": {"since": iso(since), "complete": complete, "note": policy.ALERT_NAMES_NOTE,
                              "names": [{"name": n, "alert_count": c} for n, c in names.most_common()]}},
                  content=False, used={budgets.ANALYSIS: max(1, meter.requests), budgets.SCANNED: meter.scanned})


TOOLS = [
    ToolSpec(
        name="my_setup",
        description=("Start here, once per conversation: whether the connector is connected and up to date, and how this "
                     "person's service is set up: company, products, teams and the alerts in use. Use the team and "
                     "alert names from here in the other tools."),
        params={}, run=my_setup, kind=ANALYSIS, charges=charges,
        fields={"person": {"name": SCALAR, "email": SCALAR}, "company": SCALAR, "products": [SCALAR],
                "teams": [{"id": SCALAR, "name": SCALAR, "kind": SCALAR, "industry": SCALAR, "city": SCALAR,
                           "state": SCALAR, "alerts_seen": [SCALAR]}],
                "local_time": SCALAR,
                "alerts": {"since": SCALAR, "complete": SCALAR, "note": SCALAR,
                           "names": [{"name": SCALAR, "alert_count": SCALAR}]}}),
]
