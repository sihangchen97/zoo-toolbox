"""Server-level: the 3 tools are registered with the right names/schemas, and a
real call round-trips through the MCP layer (call_tool -> TextContent)."""
from __future__ import annotations

import asyncio

from zoo_toolbox import server


def test_three_tools_registered(home):
    s = server.build_server()

    async def names():
        return {t.name for t in await s.list_tools()}

    assert asyncio.run(names()) == {"tmux_task", "wait_for", "notify"}


def test_tool_schemas(home):
    s = server.build_server()

    async def schema(name):
        for t in await s.list_tools():
            if t.name == name:
                return t.input_schema
        raise AssertionError(name)

    async def go():
        t = await schema("tmux_task")
        w = await schema("wait_for")
        n = await schema("notify")
        return t, w, n

    t, w, n = asyncio.run(go())
    assert t["required"] == ["action"]
    assert set(t["properties"]) == {"action", "session", "command", "cwd", "lines", "project", "note"}
    assert w["required"] == ["seconds"]
    assert set(w["properties"]) == {"seconds", "until_file", "until_match", "until_port", "until_command"}
    assert n["required"] == ["action"]
    assert set(n["properties"]) == {"action", "watch", "id", "n", "project"}
    # Regression: watch must stay an OPEN object. A closed `{}` schema (what a
    # bare `dict` generates) makes clients strip every field before it reaches
    # the server, so `start` always failed with "watch.message is required".
    for sub in n["properties"]["watch"].get("anyOf", [n["properties"]["watch"]]):
        assert sub.get("additionalProperties") is not False, "watch schema must stay open"


def test_call_roundtrip(home):
    s = server.build_server()

    async def call(name, **kw):
        r = await s.call_tool(name, kw)
        assert not r.is_error, r.content
        return "\n".join(getattr(c, "text", "") for c in r.content)

    out = asyncio.run(call("tmux_task", action="launch", session="srv_roundtrip",
                           command="echo through-mcp", cwd=str(home)))
    assert out.startswith("srv_roundtrip: DONE")
    assert asyncio.run(call("wait_for", seconds=5,
                            until_file=[str(home / "tmux" / "srv_roundtrip.done")]
                            )).startswith("wait_for: file after")
