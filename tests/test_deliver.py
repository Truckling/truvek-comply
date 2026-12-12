# test_deliver.py - https://truvek.io/deliver/mcp lists and relays Deliver's tools, nothing else

import asyncio
import json
import os
import sys
from types import SimpleNamespace

from mcp.types import CallToolRequestParams

from truvek_comply import suite

# Design's real tool list mixes design_* and deliver_*; the fake does too, so a leak would show.
DESIGN_TOOLS = [
    {"name": "design_compile", "description": "Compiles a layout.", "inputSchema": {"type": "object"}},
    {"name": "design_lint", "description": "Lints HTML.", "inputSchema": {"type": "object"}},
    {"name": "deliver_send_requirements", "description": "Headers and send code.", "inputSchema": {"type": "object"}},
    {"name": "deliver_check_dns", "description": "Checks DNS.", "inputSchema": {"type": "object"}},
    {"name": "deliver_scan_comms_code", "description": "Scans sending code.", "inputSchema": {"type": "object"}},
]
DELIVER_NAMES = ["deliver_send_requirements", "deliver_check_dns", "deliver_scan_comms_code"]


class FakeDesign:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply

    async def list_tools(self):
        return DESIGN_TOOLS

    async def call(self, method, params, client_ip):
        self.calls.append((method, params, client_ip))
        return self.reply


def ctx_with_ip(ip):
    return SimpleNamespace(request=SimpleNamespace(scope={"state": {"client_ip": ip}}))


def deliver_call(name, args=None):
    params = CallToolRequestParams(name=name, arguments=args or {})
    result = asyncio.run(suite._deliver_call_tool(ctx_with_ip("7.7.7.7"), params))
    return result, json.loads(result.content[0].text)


# ---- the server functions ----

def test_lists_only_deliver_tools(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign())
    assert [t.name for t in asyncio.run(suite.deliver_tools())] == DELIVER_NAMES


def test_refuses_design_and_comply_tools(monkeypatch):
    fake = FakeDesign()
    monkeypatch.setattr(suite, "design", fake)
    for name in ("design_compile", "comply_check_message", "check_message"):
        result, body = deliver_call(name)
        assert result.is_error
        assert "deliver_ tools only" in body["error"] and "https://truvek.io/mcp" in body["error"]
    assert fake.calls == []  # nothing was relayed


def test_relays_deliver_calls_with_the_caller_ip(monkeypatch):
    reply = {"result": {"content": [{"type": "text", "text": json.dumps({"verdict": "review", "findings": [], "next_tool": "deliver_scan_comms_code"})}]}}
    fake = FakeDesign(reply)
    monkeypatch.setattr(suite, "design", fake)
    result, body = deliver_call("deliver_scan_comms_code", {"files": []})
    assert fake.calls == [("tools/call", {"name": "deliver_scan_comms_code", "arguments": {"files": []}}, "7.7.7.7")]
    assert not result.is_error
    assert body["next_tool"] == "deliver_scan_comms_code"


# ---- over HTTP, through the deployed app (start.py) ----

def _load_app(monkeypatch):
    # start.py switches the local evidence log off for the hosted server. monkeypatch puts the
    # setting back after the test, so the evidence tests still see a working log.
    from truvek_comply import evidence
    monkeypatch.setattr(evidence, "ENABLED", evidence.ENABLED)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    import start
    return start.app


async def _lifespan(app):
    """Start the app's lifespan (MCP session managers) and return a function that stops it."""
    to_app, from_app = asyncio.Queue(), asyncio.Queue()
    task = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, to_app.get, from_app.put))
    await to_app.put({"type": "lifespan.startup"})
    assert (await from_app.get())["type"] == "lifespan.startup.complete"

    async def stop():
        await to_app.put({"type": "lifespan.shutdown"})
        await from_app.get()
        await task
    return stop


async def _post(app, path, payload, headers=None):
    """One POST through the ASGI app. No HTTP client needed."""
    body = json.dumps(payload).encode()
    hdrs = {"content-type": "application/json", "accept": "application/json, text/event-stream", "host": "truvek.io", **(headers or {})}
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
        "client": ("127.0.0.1", 5000), "server": ("truvek.io", 443), "state": {},
    }
    sent, done = [], asyncio.Event()
    request_given = False

    async def receive():
        nonlocal request_given
        if not request_given:
            request_given = True
            return {"type": "http.request", "body": body, "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers_out = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode()
    data = next((json.loads(line[5:]) for line in raw.splitlines() if line.startswith("data:")), None)
    if data is None and raw.strip().startswith("{"):
        data = json.loads(raw)
    return start["status"], headers_out, data


def test_deliver_endpoint_returns_200_and_only_deliver_tools(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign())
    app = _load_app(monkeypatch)

    async def scenario():
        stop = await _lifespan(app)
        try:
            init = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}
            status, headers, reply = await _post(app, "/deliver/mcp", init)
            assert status == 200
            assert reply["result"]["serverInfo"]["name"] == "truvek-deliver"
            session = {"mcp-session-id": headers["mcp-session-id"]} if "mcp-session-id" in headers else {}
            await _post(app, "/deliver/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
            status, _, reply = await _post(app, "/deliver/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, session)
            assert status == 200
            return [t["name"] for t in reply["result"]["tools"]]
        finally:
            await stop()

    names = asyncio.run(scenario())
    assert names == DELIVER_NAMES
    assert not any(n.startswith(("design_", "comply_")) for n in names)
