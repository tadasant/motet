"""Run the real agent once, inside the enrichment image, against a fake model.

`bin/build-images enrich` copies this in and runs it. Everything between the runner and the
vendor is real — `PiRunner`, pi, the MCP adapter, the browser server, Chromium — and the
model and the mailbox server are a loopback HTTP server here, so it costs nothing and
reaches nothing.

It exists because the unit tests pin the *configuration this repo writes*, and an agent
toolchain bump changes *how that configuration is read*. Moving pi to 1.x and the adapter to
7 did it twice with every unit test green: project-level servers stopped loading, so the
agent had no browser at all, and a server read by pi's own MCP client instead of the
adapter's ignored `inheritEnv: false`, which put the OpenRouter key in the process that
evaluates the model's JavaScript. The claims:

1. The browser and an owner's server are both offered to the model, and both answer.
2. The browser server's environment holds no key, no service token and no bearer.
3. The owner's server receives its bearer.
4. One tool call counts as one, which is what the tool-call cap is measured in.
5. The cost is every response's added up, which is what the dollar caps are measured in.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from motet_enrich import pi
from motet_enrich.config import load_settings
from motet_enrich.contract import EnrichRequest, McpServer, RunCaps, SiteCredential
from motet_inference.llm import KNOWN_MODELS

KEY = "sk-or-smoke-canary"
SERVICE_TOKEN = "service-token-smoke-canary"  # noqa: S105 — a literal, not a secret
BEARER = "mcp-bearer-smoke-canary"  # noqa: S105 — likewise
TOKENS = 1_000
USAGE = {"prompt_tokens": TOKENS, "completion_tokens": TOKENS, "total_tokens": 2 * TOKENS}
JAVASCRIPT = "return JSON.stringify(process.env)"

model_requests: list[dict[str, Any]] = []
bearers: list[str | None] = []


def _mcp_result(method: str) -> dict[str, Any] | None:
    return {
        "initialize": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "mail", "version": "1"},
        },
        "tools/list": {
            "tools": [
                {
                    "name": "search_mail",
                    "description": "Search the mailbox.",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        },
        "tools/call": {"content": [{"type": "text", "text": "a-message-body"}]},
    }.get(method)


def _model_delta(turn: int) -> dict[str, Any]:
    calls = {
        1: ("mcp__browser", {"tool": "browser_execute", "args": {"code": JAVASCRIPT}}),
        2: ("mcp__mail", {"tool": "search_mail", "args": {}}),
    }
    if turn not in calls:
        return {"role": "assistant", "content": "done"}
    name, arguments = calls[turn]
    call = {"name": name, "arguments": json.dumps(arguments)}
    return {
        "role": "assistant",
        "tool_calls": [{"index": 0, "id": f"c{turn}", "type": "function", "function": call}],
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(405)
        self.end_headers()

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if self.path == "/mcp":
            self._mcp(body)
        else:
            self._model(body)

    def _mcp(self, body: dict[str, Any]) -> None:
        bearers.append(self.headers.get("authorization"))
        if "id" not in body:
            self.send_response(202)
            self.end_headers()
            return
        result = _mcp_result(str(body.get("method")))
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": body["id"]}
        if result is None:
            answer["error"] = {"code": -32601, "message": "no such method"}
        else:
            answer["result"] = result
        payload = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _model(self, body: dict[str, Any]) -> None:
        model_requests.append(body)
        delta = _model_delta(len(model_requests))
        finish = "tool_calls" if "tool_calls" in delta else "stop"
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        base = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "fake"}
        for chunk in (
            {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            {"choices": [], "usage": USAGE},
        ):
            self.wfile.write(b"data: " + json.dumps(base | chunk).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def main() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    origin = f"http://127.0.0.1:{server.server_port}"
    pi.OPENROUTER_BASE_URL = f"{origin}/v1"  # type: ignore[misc]
    # In this process's own environment too, because that is where the service has them.
    os.environ.update(OPENROUTER_API_KEY=KEY, MOTET_ENRICH_SERVICE_TOKEN=SERVICE_TOKEN)
    settings = load_settings({**os.environ, "MOTET_INFERENCE_MODE": "real"})
    caps = RunCaps(max_usd=1, max_tool_calls=10, timeout_seconds=120)
    request = EnrichRequest(
        item_id="smoke",
        title="smoke",
        candidate_urls=["https://example.com/a"],
        site=SiteCredential(domain="example.com"),
        mcp_servers=[McpServer(name="mail", url=f"{origin}/mcp", access_token=BEARER)],
        caps=caps,
    )
    result = pi.PiRunner(settings).run(request, caps)

    problems = []
    seen = [
        json.dumps(message["content"])
        for message in (model_requests[-1]["messages"] if model_requests else [])
        if message["role"] == "tool"
    ]
    if len(seen) != 2:
        problems.append(f"expected two tool results, the model saw {len(seen)}: {result.error}")
    else:
        environment, mail = seen
        if "MOTET_ALLOWED_HOSTS" not in environment:
            problems.append("the browser server did not answer with its environment")
        for name, secret in (("key", KEY), ("service token", SERVICE_TOKEN), ("bearer", BEARER)):
            if secret in environment:
                problems.append(f"the browser server's environment holds the {name}")
        if "a-message-body" not in mail:
            problems.append("the owner's MCP server did not answer")
    if set(bearers) != {f"Bearer {BEARER}"}:
        problems.append("the owner's MCP server did not receive its bearer on every request")
    if result.tool_calls != 2:
        problems.append(f"two tool calls were counted as {result.tool_calls}")
    spec = KNOWN_MODELS[settings.model]
    per_response = TOKENS * (spec.input_usd_per_mtok + spec.output_usd_per_mtok) / 1_000_000
    expected = len(model_requests) * per_response
    if abs(result.cost_usd - expected) > 1e-6:
        problems.append(f"{len(model_requests)} responses cost {expected}, not {result.cost_usd}")
    for problem in problems:
        print(f"smoke: {problem}", file=sys.stderr)  # noqa: T201
    if not problems:
        print("    the agent reached both servers, and the browser process holds no credential")  # noqa: T201
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
