"""Runs one scenario of fake_behaviour_vectors.json against intelligence_cloud.testing (the reference
interpreter; each SDK port has its own, reading the same file).

Scenario format (JSON):
  name, about
  setup:   {"strict": bool, "connector_outcome": str, "seed": "none" | "customer" | "customer+calls",
            "clients": {"a": {"role": "admin" | "user", "as_user": email | null, "max_retries": int}, ...}}
  steps:   a list; each step is one of
           {"knob": "fail_next", "args": {...}}        any FakeAPI knob by name, with its arguments
           {"knob": "copy_tokens", "from": "a", "to": "b"}   the second client starts from the first's tokens
           {"client": "a", "call": <neutral name>, "args": {...}, "expect": {...}}
  expect (per call step): {"ok": true, "count": <items returned>, "connector_status": str} or
           {"error": <error class name>, "request_sent": bool | null, "status": int | null, "cause": <class>};
           for "raw" calls {"status": int}
  expect (scenario, after the steps): {"requests": int, "auth_log": [kinds], "counts": [{"method", "path", "count"}],
           "connector_status": str}
Placeholders in args and paths: {company_id}, {location_id} (the first team), {email:<name>}.
Neutral call names: login, account.get_me, conversations.calls, groups.create_user_group,
connectors.create_connector, accounts.add_team, raw.
"""
from __future__ import annotations

import re
from typing import Any, Dict

import httpx

import intelligence_cloud as ic
from intelligence_cloud.testing import FakeAPI


def _fill(value: Any, ctx: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\{([a-z_]+(?::[^}]+)?)\}", lambda m: ctx.get(m.group(1), m.group(0)), value)
    if isinstance(value, dict):
        return {k: _fill(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, ctx) for v in value]
    return value


def _call(client: ic.Client, name: str, args: Dict[str, Any], api: FakeAPI) -> Any:
    if name == "login":
        return client.login()
    if name == "account.get_me":
        return client.account.get_me()
    if name == "conversations.calls":
        return client.conversations.calls()
    if name == "groups.create_user_group":
        return client.groups.create_user_group(args["location_id"], args["body"])
    if name == "connectors.create_connector":
        return client.connectors.create_connector(args["location_id"], args["body"], wait=bool(args.get("wait")))
    if name == "accounts.add_team":
        t, cn = args["team"], args["connector"]
        return client.accounts.add_team(args["company_id"], ic.TeamSpec(**t),
                                        ic.ConnectorSpec(type=cn["type"], config=cn["config"], timeout=cn.get("timeout", 600)))
    raise ValueError(f"unknown call {name}")


def run(scenario: Dict[str, Any]) -> Dict[str, Any]:
    """Run a scenario and return what happened (the test compares it with the expectations)."""
    setup = scenario.get("setup", {})
    api = FakeAPI(strict=setup.get("strict", True), connector_outcome=setup.get("connector_outcome", "active"))
    ctx: Dict[str, str] = {}
    seed = setup.get("seed", "none")
    if seed.startswith("customer"):
        s = api.seed_customer()
        ctx["company_id"] = s.company_id
        ctx["location_id"] = s.customer.teams[0].location_id
        for p in s.people:
            ctx["email:" + p.email.split("@")[0]] = p.email
        if seed.endswith("+calls"):
            api.seed_calls(2, location_id=ctx["location_id"])
    clients: Dict[str, ic.Client] = {}
    stores: Dict[str, ic.MemoryTokenStore] = {}
    for key, spec in setup.get("clients", {"a": {"role": "user"}}).items():
        stores[key] = ic.MemoryTokenStore()
        clients[key] = api.client(role=spec.get("role", "user"), as_user=_fill(spec.get("as_user"), ctx),
                                  max_retries=spec.get("max_retries", 3), token_store=stores[key])
    observed: Dict[str, Any] = {"steps": []}
    raw = httpx.Client(base_url="https://app.intelligence.cloud/api/v1", transport=httpx.MockTransport(api))
    for step in scenario["steps"]:
        if "knob" in step:
            if step["knob"] == "copy_tokens":
                stores[step["to"]].set(stores[step["from"]].get())
            elif step["knob"] == "connector_outcome":
                api.connector_outcome = step["args"]["value"]
            else:
                getattr(api, step["knob"])(**_fill(step.get("args", {}), ctx))
            continue
        args = _fill(step.get("args", {}), ctx)
        if step["call"] == "raw":
            token = api._issue("reseller_admin", "raw.caller@example.com")["access_token"]
            r = raw.request(args["method"], args["path"], params=args.get("query"), json=args.get("body"),
                            headers={"Authorization": f"Bearer {token}"})
            observed["steps"].append({"status": r.status_code})
            continue
        try:
            result = _call(clients[step.get("client", "a")], step["call"], args, api)
            out: Dict[str, Any] = {"ok": True}
            if isinstance(result, ic.Team):
                out["connector_status"] = result.connector_status
            if isinstance(result, list):
                out["count"] = len(result)
        except ic.IntelligenceCloudError as exc:
            out = {"error": type(exc).__name__, "request_sent": getattr(exc, "request_sent", None),
                   "status": getattr(exc, "status", None)}
            if isinstance(exc, ic.AccountError):
                out["cause"] = type(exc.cause).__name__
        observed["steps"].append(out)
    observed["requests"] = len(api.requests)
    observed["auth_log"] = [k for k, _ in api.auth_log]
    observed["counts"] = [{"method": c["method"], "path": c["path"], "count": api.count(c["method"], _fill(c["path"], ctx))}
                          for c in scenario.get("expect", {}).get("counts", [])]
    return observed


def check(scenario: Dict[str, Any]) -> None:
    """Assert a scenario's expectations."""
    got = run(scenario)
    call_steps = [s for s in scenario["steps"] if "call" in s]
    for i, (step, seen) in enumerate(zip(call_steps, got["steps"])):
        for k, v in step.get("expect", {}).items():
            assert seen.get(k) == v, f"{scenario['name']}: step {i} ({step['call']}) {k}: {seen.get(k)!r} != {v!r}"
    exp = scenario.get("expect", {})
    if "requests" in exp:
        assert got["requests"] == exp["requests"], f"{scenario['name']}: requests {got['requests']} != {exp['requests']}"
    if "auth_log" in exp:
        assert got["auth_log"] == exp["auth_log"], f"{scenario['name']}: auth_log {got['auth_log']} != {exp['auth_log']}"
    for want, seen in zip(exp.get("counts", []), got["counts"]):
        assert seen["count"] == want["count"], f"{scenario['name']}: {want['method']} {want['path']}: {seen['count']}"
