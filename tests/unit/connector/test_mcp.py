"""End to end through the Model Context Protocol: the server started in-process, tools listed and called over
JSON-RPC; and the real ``serve`` command over stdio in a child process."""
from __future__ import annotations

import os
import sys

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from intelligence_cloud.connector import policy
from intelligence_cloud.connector.server import build_server

from .test_tools import OPEN, STRICT


def run(coro_fn, *args):
    return anyio.run(coro_fn, *args)


async def _list(server, mode):
    async with Client(server, mode=mode) as client:
        return await client.list_tools()


async def _calls(server, mode, calls):
    out = []
    async with Client(server, mode=mode) as client:
        for name, args in calls:
            out.append(await client.call_tool(name, args))
    return out


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("strict", [True, False])
def test_tools_listed_through_the_protocol(signed_in, mode, strict):
    listed = run(_list, build_server(signed_in.connector(strict=strict)), mode)
    names = [t.name for t in listed.tools]
    assert names == ["connect"] + (STRICT if strict else OPEN)
    assert listed.tools[0].input_schema["properties"] == {}  # there is no way to hand it a key
    for t in listed.tools[1:]:
        assert t.annotations.read_only_hint is True and t.annotations.destructive_hint is False
        assert t.input_schema["additionalProperties"] is False


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_tools_called_through_the_protocol(signed_in, mode):
    server = build_server(signed_in.connector())
    cid = signed_in.call_ids[0]
    found, one, refused, unknown = run(_calls, server, mode, [
        ("find_calls", {"limit": 2}), ("call", {"call_id": cid}),
        ("find_calls", {"limit": 500}), ("transcript", {"call_id": cid})])
    assert not found.is_error and found.structured_content["untrusted_content"] is True
    assert found.structured_content["notice"] == policy.UNTRUSTED_NOTICE
    assert found.structured_content["count"] == 2
    assert '"untrusted_content": true' in found.content[0].text
    assert one.structured_content["call"]["id"] == cid
    assert refused.is_error and refused.structured_content["error"]["code"] == "invalid_argument"
    assert unknown.is_error and unknown.structured_content["error"]["code"] == "unknown_tool"
    assert {r.method for r in signed_in.api.requests} == {"GET"}


def test_signed_out_through_the_protocol(world):
    [res] = run(_calls, build_server(world.connector()), "legacy", [("whoami", {})])
    assert res.is_error and res.structured_content["error"]["message"] == policy.SIGNED_OUT


async def _stdio(params):
    async with Client(params, mode="legacy") as client:
        listed = await client.list_tools()
        unknown = await client.call_tool("delete_everything", {})
        return [t.name for t in listed.tools], unknown


def test_serve_over_stdio_in_a_child_process(tmp_path):
    """The real command: no session, an empty keyring backend (never the OS keychain), a home folder of its
    own. Only the listing and a refused tool are used, so the device check (a real system command) never runs."""
    env = dict(os.environ, HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / "xdg"), APPDATA=str(tmp_path / "ad"),
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    env.pop("IC_CONNECTOR_HOME", None)
    launcher = ("import sys, pathlib\n"
                "from intelligence_cloud.connector import config\n"
                f"config.passwd_home = lambda: pathlib.Path({str(tmp_path / 'account')!r})\n"
                f"config.windows_local_appdata = lambda: pathlib.Path({str(tmp_path / 'account')!r})\n"
                "from intelligence_cloud.connector import main\n"
                "raise SystemExit(main(['serve']))\n")
    params = StdioServerParameters(command=sys.executable, args=["-c", launcher], env=env)
    names, unknown = run(_stdio, params)
    assert names == ["connect"] + STRICT
    assert unknown.is_error and unknown.structured_content["error"]["code"] == "unknown_tool"
    made = sorted(p.name for p in tmp_path.rglob("*") if p.is_file())
    assert made == []  # nothing is written before a key is connected


async def _parallel(server, n, args):
    async with Client(server, mode="legacy") as client:
        results = []

        async def one():
            results.append(await client.call_tool("find_calls", args))
        async with anyio.create_task_group() as tg:
            for _ in range(n):
                tg.start_soon(one)
        return results


def test_parallel_requests_through_the_protocol_stay_within_the_budget(world):
    import time

    import httpx
    world.api.seed_calls(40, location_id=world.team.location_id)
    assert world.login() == 0
    inner = world.transport

    class Slow(httpx.BaseTransport):
        def handle_request(self, r):
            if r.url.path.endswith("/calls"):
                time.sleep(0.05)
            return inner.handle_request(r)
    c = world.connector(transport=Slow())
    c.call("whoami")
    uid = c._me.user_id
    c.budget.spend(uid, "content", policy.DAILY_CONTENT_ITEMS - 10)
    results = run(_parallel, build_server(c), 8, {"limit": 10})
    returned = sum(r.structured_content.get("count", 0) for r in results if not r.is_error)
    assert returned <= 10
    assert sum(1 for r in results if r.is_error) >= 7
    assert c.budget.usage(uid, "content").used <= policy.DAILY_CONTENT_ITEMS
