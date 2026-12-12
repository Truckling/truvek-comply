# test_suite.py - The combined endpoint (/mcp), the shared response shape, /tools and /llms.txt

import asyncio
import json
from types import SimpleNamespace

from truvek_comply import docs, suite
from truvek_comply.server import check_message, classify_message, explain_rule, list_rules
from mcp.types import CallToolRequestParams

DESIGN_TOOLS = [
    {"name": "design_compile", "description": "Compiles a layout. More text.", "inputSchema": {"type": "object", "properties": {"layout": {"type": "object"}, "dialect": {"type": "string", "enum": ["app", "braze"], "default": "app"}}, "required": ["layout"]}},
    {"name": "deliver_send_requirements", "description": "Headers and send code.", "inputSchema": {"type": "object", "properties": {"provider": {"type": "string"}}, "required": ["provider"]}},
]


class FakeDesign:
    def __init__(self, reply=None):
        self.calls = []
        self.reply = reply

    async def list_tools(self):
        return DESIGN_TOOLS

    async def call(self, method, params, client_ip):
        self.calls.append((method, params, client_ip))
        return self.reply


def run(coro):
    return asyncio.run(coro)


def ctx_with_ip(ip):
    return SimpleNamespace(request=SimpleNamespace(scope={"state": {"client_ip": ip}}))


def call_tool(name, args, ctx=None):
    result = run(suite._call_tool(ctx or ctx_with_ip("1.2.3.4"), CallToolRequestParams(name=name, arguments=args)))
    return result, json.loads(result.content[0].text)


# ---- the shared shape on Comply's own tools ----

def test_every_comply_tool_returns_verdict_findings_next_tool():
    outputs = [
        check_message("Sale", "50% off today"),
        classify_message("Your order shipped", "Tracking number 123"),
        explain_rule("consent_missing"),
        explain_rule("no_such_rule"),
        list_rules(),
    ]
    for out in outputs:
        assert list(out)[:3] == ["verdict", "findings", "next_tool"]
        assert out["verdict"] in ("pass", "review", "block", "info")


def test_findings_have_plain_titles_and_standard_fields():
    out = check_message("Last chance to win", "Buy your tickets now")
    for f in out["findings"]:
        assert list(f)[:4] == ["rule", "title", "scope", "line"] and "fix" in f
        assert f["title"][0].isupper() and "_" not in f["title"] and "—" not in f["title"]
        assert "—" not in f["trigger"] and "=" not in f["trigger"]


def test_next_tool_follows_the_loop():
    assert check_message("Sale", "50% off")["next_tool"] == "check_message"
    passed = check_message("Your order shipped", "Order 123 shipped. Acme Pty Ltd, 1 George Street, Brisbane QLD 4000", consent="express", sender_identified=True)
    assert passed["verdict"] == "pass"
    assert passed["next_tool"] == "deliver_send_requirements"
    assert passed["next_tool_server"] == "https://design.truvek.io/mcp"


# ---- the combined endpoint ----

def test_lists_design_tools_then_prefixed_comply_tools(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign())
    names = [t.name for t in run(suite.all_tools())]
    assert names[:2] == ["design_compile", "deliver_send_requirements"]
    assert set(names[2:]) == {"comply_check_message", "comply_classify_message", "comply_explain_rule", "comply_list_rules"}


def test_comply_descriptions_use_prefixed_names(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign())
    tools = {t.name: t for t in run(suite.all_tools())}
    assert "comply_list_rules" in tools["comply_explain_rule"].description


def test_comply_call_rewrites_next_tool_to_suite_names():
    result, body = call_tool("comply_check_message", {"subject": "Your order shipped", "body": "Order 123 shipped. Acme Pty Ltd, 1 George Street, Brisbane QLD 4000", "consent": "express", "sender_identified": True})
    assert not result.is_error
    assert body["next_tool"] == "deliver_send_requirements"
    assert "next_tool_server" not in body
    _, blocked = call_tool("comply_check_message", {"subject": "Sale", "body": "50% off"})
    assert blocked["next_tool"] == "comply_check_message"


def test_design_call_is_relayed_with_caller_ip_and_names_rewritten(monkeypatch):
    reply = {"result": {"content": [{"type": "text", "text": json.dumps({"verdict": "pass", "findings": [], "next_tool": "check_message", "next_tool_server": "https://truvek.io/comply/mcp"})}]}}
    fake = FakeDesign(reply)
    monkeypatch.setattr(suite, "design", fake)
    result, body = call_tool("design_compile", {"layout": {}}, ctx_with_ip("9.9.9.9"))
    assert fake.calls == [("tools/call", {"name": "design_compile", "arguments": {"layout": {}}}, "9.9.9.9")]
    assert body["next_tool"] == "comply_check_message"
    assert "next_tool_server" not in body
    assert result.structured_content["verdict"] == "pass"


def test_design_errors_and_unknown_tools_are_clear(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign({"error": {"code": -32602, "message": "Invalid arguments"}}))
    result, body = call_tool("design_lint", {})
    assert result.is_error and body["error"] == "Invalid arguments"
    result, body = call_tool("send_everything", {})
    assert result.is_error and "design_, deliver_ or comply_" in body["error"]
    result, body = call_tool("comply_check_message", {"subject": "x"})
    assert result.is_error and "Invalid arguments" in body["error"]


# ---- /tools and /llms.txt ----

def test_tools_page_and_llms_txt_cover_every_tool(monkeypatch):
    monkeypatch.setattr(suite, "design", FakeDesign())
    tools = run(suite.all_tools())
    page = docs.tools_page(tools)
    text = docs.llms_txt(tools)
    for t in tools:
        assert f'id="{t.name}"' in page
        assert f"- {t.name}:" in text
    assert "dialect" in page and "app or braze, default app" in page
    assert "https://truvek.io/mcp" in text and "next_tool" in text
    assert "—" not in page and "—" not in text


def test_evidence_log_off_writes_nothing(tmp_path, monkeypatch):
    from truvek_comply import evidence
    log = tmp_path / "evidence.jsonl"
    monkeypatch.setenv("TRUVEK_COMPLY_LOG", str(log))
    monkeypatch.setattr(evidence, "ENABLED", False)
    check_id = evidence.record_check("s", "b", "a@example.com", {"verdict": "pass", "findings": []})
    assert check_id and not log.exists()


def test_every_comply_tool_is_marked_read_only():
    import asyncio
    from truvek_comply.suite import comply_tools
    for tool in asyncio.run(comply_tools()):
        a = tool.annotations
        assert a.read_only_hint and a.destructive_hint is False and a.open_world_hint is False, tool.name


def test_registry_files_are_valid():
    import json, pathlib
    for p in [pathlib.Path("server.json"), *pathlib.Path("registry").glob("*.json")]:
        d = json.loads(p.read_text(encoding="utf-8"))
        assert d["name"].startswith("io.truvek/") and len(d["description"]) <= 100, p


def test_design_relay_passes_only_mcp_headers_and_the_caller_ip():
    import http.server, threading, json as _json
    from truvek_comply.suite import relay_design
    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen["headers"] = {k.lower(): v for k, v in self.headers.items()}
            seen["body"] = self.rfile.read(int(self.headers["content-length"]))
            out = b'event: message\ndata: {"ok":true}\n\n'
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("set-cookie", "x=1")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, headers, body = relay_design(
            "POST", b'{"jsonrpc":"2.0"}',
            {"content-type": "application/json", "accept": "application/json, text/event-stream", "cookie": "secret", "x-real-ip": "6.6.6.6"},
            "5.5.5.5", url=f"http://127.0.0.1:{srv.server_port}/mcp",
        )
    finally:
        srv.shutdown()
    assert status == 200 and b'"ok":true' in body
    assert headers == {"content-type": "text/event-stream"}
    assert seen["headers"]["x-real-ip"] == "5.5.5.5"
    assert "cookie" not in seen["headers"]
    assert seen["body"] == b'{"jsonrpc":"2.0"}'


def test_docs_cover_the_dns_check():
    from truvek_comply.docs import TOOL_DOCS
    assert TOOL_DOCS["deliver_send_requirements"][1] == "deliver_check_dns"
    assert "deliver_check_dns" in TOOL_DOCS


def test_docs_cover_the_code_scan():
    from truvek_comply.docs import LOOP, TOOL_DOCS
    assert "deliver_scan_comms_code" in TOOL_DOCS
    assert any("deliver_scan_comms_code" in step[2] for step in LOOP)
