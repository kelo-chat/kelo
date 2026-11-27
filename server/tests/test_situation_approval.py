"""The hourly look never calls a tool that needs approval without it (card p-situation-approval-bypass).

A gate verdict of "pass" on a tool with requires_approval means a card in a chat (agent/loop.py). Nobody watches an hourly pass, so the
reader makes no call and shows no card: the source is "off" with the note "asks". A tool the owner allowed by a saved setting still runs.
A fake MCP server answers the real streamable-HTTP handshake, tools/list and tools/call; the real connect tools, Permissions and Gate run.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from assistant import effects
from assistant.netguard import Reply
from assistant.permissions import Gate, Info, Permissions
from assistant.situation_reads import Declared, SourceReader, parse_read
from assistant.store import Store
from assistant.tools.connect_tools import connect_tools

NOW = 1_800_000_000.0


class FakeMcpServer:
    """Stands in for netguard.fetch: one read-only tool, `list_open`; records every tools/call."""

    def __init__(self) -> None:
        self.called: list[str] = []

    async def __call__(self, method: str, url: str, **kw: Any) -> Reply:
        msg = json.loads(kw["content"])
        if msg["method"] == "notifications/initialized":
            return Reply(202, {"content-type": "text/plain"}, b"", False)
        if msg["method"] == "initialize":
            result: dict[str, Any] = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        elif msg["method"] == "tools/list":
            result = {"tools": [{"name": "list_open", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}}]}
        else:
            self.called.append(msg["params"]["name"])
            result = {"content": [{"type": "text", "text": json.dumps([{"id": 1, "title": "Ticket"}])}]}
        return Reply(200, {"content-type": "application/json"}, json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode(), False)


@pytest.fixture(autouse=True)
def _clean_effects(monkeypatch):
    effects.forget_mcp_tools()
    monkeypatch.setattr(effects, "JUDGE", None)
    yield
    effects.forget_mcp_tools()


async def _setup() -> tuple[FakeMcpServer, Store, list[Any], Permissions]:
    server, store = FakeMcpServer(), Store()
    store.save_credential("svc", "Some service", ["mcp.example.org"], {"type": "bearer_header"}, "https://mcp.example.org/mcp")
    store.set_credential_secret("svc", "sk-live-ABCDEF123456")
    tools = connect_tools(store, None, fetcher=server)
    await next(t for t in tools if t.name == "mcp_list_tools").handler({"name": "svc"})   # the server's read-only mark is known
    return server, store, tools, Permissions(store, tools=lambda: tools)


async def _pass(store: Store, tools: list[Any], perms: Permissions) -> Any:
    read = parse_read({"tool": "mcp_call_tool", "arguments": {"name": "{{connection}}", "tool": "list_open", "arguments": {}}},
                      where="test")
    reader = SourceReader(declared=lambda: [Declared("svc", "svc", "", "svc", read)], tools=lambda: tools, gate=Gate(perms),
                          permissions=perms, names=lambda cid: cid, store=store, tz=lambda: __import__("zoneinfo").ZoneInfo("UTC"),
                          clock=lambda: NOW)
    return (await reader.sections(NOW, NOW - 3600))[0]


@pytest.mark.asyncio
async def test_a_read_that_needs_approval_is_not_made_by_the_hourly_look():
    server, store, tools, perms = await _setup()
    sec = await _pass(store, tools, perms)                 # nothing saved: an MCP call asks for approval today
    assert server.called == []
    assert (sec.outcome, sec.note) == ("off", "asks")


@pytest.mark.asyncio
async def test_a_read_the_owner_allowed_by_a_saved_setting_still_runs():
    server, store, tools, perms = await _setup()
    perms.put(Info("svc", "Some service", "mcp"), {"read": "allow"})
    sec = await _pass(store, tools, perms)
    assert server.called == ["list_open"]
    assert sec.outcome != "off"
