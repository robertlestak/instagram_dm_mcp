"""The server over streamable-http, driven the way its deployed callers drive it.

Those callers open a new MCP session for every call and never close it with
DELETE. In stateful mode the server kept every such session in memory for good,
so these tests run the HTTP app exactly as `mcp_server.py` serves it and check
that a session costs nothing once its request is answered.
"""
import asyncio
import gc
import json
import socket
import threading
import time
import tracemalloc

import httpx
import pytest
import uvicorn
from fastmcp import Client

import mcp_server

SESSIONS = 2000
# Stateful mode grew by ~57 KB of traced memory per session (over 100 MB here);
# stateless stays well under 1 MB for the whole run.
GROWTH_LIMIT = 20 * 1024 * 1024

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
PROTOCOL = "2025-06-18"


class FakeInstagram:
    """A stand-in client that records nothing, so it cannot grow on its own."""

    def direct_threads(self, **_kwargs):
        return []

    def user_id_from_username(self, _username):
        return "42"

    def direct_send(self, _text, user_ids=None, thread_ids=None):
        return object()


@pytest.fixture
def server(monkeypatch):
    """Serve the streamable-http app on a free loopback port, signed in to a fake Instagram."""
    monkeypatch.setattr(mcp_server, "client", FakeInstagram())
    monkeypatch.setattr(mcp_server.AUTH, "authenticated", True)
    for window in ("PER_MINUTE", "PER_HOUR", "PER_DAY"):
        monkeypatch.setenv(f"IG_RATE_LIMIT_LOOKUP_{window}", "1000000")

    transport = "streamable-http"
    app = mcp_server.mcp.http_app(
        path="/mcp", transport=transport, **mcp_server.http_transport_options(transport)
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not uv.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    yield f"http://127.0.0.1:{port}/mcp"
    uv.should_exit = True
    thread.join(timeout=10)


def _result(response: httpx.Response) -> dict:
    """The JSON-RPC result, whether it came back as JSON or as one SSE event."""
    assert response.status_code == 200, response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
        message = json.loads(data[-1])
    else:
        message = response.json()
    assert "error" not in message, message
    return message["result"]


def _one_shot_call(http: httpx.Client, url: str, tool: str, arguments: dict) -> dict:
    """initialize + tools/call on a fresh session that is then abandoned, never DELETEd."""
    init = http.post(url, headers=HEADERS, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                   "clientInfo": {"name": "one-shot", "version": "1"}},
    })
    _result(init)
    headers = {**HEADERS, "mcp-protocol-version": PROTOCOL}
    if init.headers.get("mcp-session-id"):
        headers["mcp-session-id"] = init.headers["mcp-session-id"]
    http.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    call = http.post(url, headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    })
    return json.loads(_result(call)["content"][0]["text"])


def test_abandoned_sessions_do_not_accumulate(server):
    with httpx.Client(timeout=30) as http:
        # Let imports, schema caches and the connection pool settle first.
        for _ in range(50):
            assert _one_shot_call(http, server, "list_chats", {})["success"] is True

        gc.collect()
        tracemalloc.start()
        try:
            before, _ = tracemalloc.get_traced_memory()
            for _ in range(SESSIONS):
                assert _one_shot_call(http, server, "list_chats", {})["success"] is True
            gc.collect()
            after, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    growth = after - before
    assert growth < GROWTH_LIMIT, (
        f"{SESSIONS} one-shot sessions left {growth / 1e6:.1f} MB behind "
        f"({growth / SESSIONS / 1e3:.1f} KB each)"
    )


def test_tools_work_for_a_session_per_request(server):
    with httpx.Client(timeout=30) as http:
        assert _one_shot_call(http, server, "instagram_auth_status", {})["authenticated"] is True
        assert _one_shot_call(http, server, "list_chats", {}) == {"success": True, "threads": []}
        sent = _one_shot_call(http, server, "send_message", {"message": "hi", "username": "someone"})
        assert sent["success"] is True, sent


def test_standard_client_works_against_stateless_server(server):
    async def run():
        async with Client(server) as mcp_client:
            tools = {tool.name for tool in await mcp_client.list_tools()}
            result = await mcp_client.call_tool("list_chats", {})
            return tools, result.data

    tools, data = asyncio.run(run())
    assert tools == {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    assert data == {"success": True, "threads": []}
