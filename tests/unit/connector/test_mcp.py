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
    assert names == (STRICT if strict else OPEN)
    for t in listed.tools:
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
    """The real command: no session, an empty keyring backend (never the OS keychain), its own folder. Only the
    listing and a refused tool are used, so the device check (a real system command) never runs."""
    env = dict(os.environ, IC_CONNECTOR_HOME=str(tmp_path), PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring")
    params = StdioServerParameters(command=sys.executable, args=["-m", "intelligence_cloud.connector", "serve"],
                                   env=env)
    names, unknown = run(_stdio, params)
    assert names == STRICT
    assert unknown.is_error and unknown.structured_content["error"]["code"] == "unknown_tool"
    assert sorted(p.name for p in tmp_path.iterdir()) == []
