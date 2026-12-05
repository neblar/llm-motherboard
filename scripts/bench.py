"""Measure the hub's own overhead on its hot paths against a zero-latency gateway.

Run: python scripts/bench.py [--profile]
"""

import cProfile
import json
import pstats
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from llm_motherboard.hub import ComponentHub

TOKENS = 2000


class Gateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        body = json.dumps({"data": [{"id": "m"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        chunk = b'data: {"choices":[{"delta":{"content":"tok "}}]}\n\n'
        self.wfile.write(chunk * TOKENS + b"data: [DONE]\n\n")
        self.close_connection = True

    def log_message(self, *_args: object) -> None:
        pass


def timed(name: str, fn: Callable[[], Any], runs: int) -> None:
    fn()  # warm up
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000)
    print(f"{name:<34}\t{statistics.median(samples):8.3f}\t{min(samples):8.3f}")


def post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> bytes:
    request = urllib.request.Request(
        url,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(request) as response:
        return response.read()


def main() -> None:
    gateway = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    gateway.daemon_threads = True
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp()
    hub = ComponentHub.from_config(
        f"server:\n  port: {gateway.server_address[1]}\n"
        'access:\n  api-keys:\n    - "k"\ncomponents:\n  port: 0\n'
        f'history:\n  path: "{Path(tmp) / "h.sqlite"}"\n'
    )
    assert hub is not None
    hub.start()
    base = f"http://127.0.0.1:{hub.port}"
    auth = {"Authorization": "Bearer k"}
    for index in range(20):
        hub.registry.register(f"c{index}", f"/p/{index}", {"read", "exec"})
        hub.summaries.save(f"c{index}", "Summary line.\n\n" + "Detail. " * 200, "", "m")
    for index in range(5):
        hub.skills.create({"name": f"s{index}", "instructions": "Do X. " * 100})
    # A realistic history: many conversations with many messages.
    for index in range(300):
        conversation = hub.history.create(f"c{index}", "chat", "m")
        hub.history.append(conversation["id"], [("user", "hi " * 50)] * 60)
    target = hub.history.create("target", "chat", "m")
    hub.history.append(target["id"], [("user", "hello")])

    mcp_list = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    mcp_call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "board_list", "arguments": {}},
    }
    chat_payload = {
        "model": "m",
        "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {"name": "mcp_x_board_post"}}],
    }

    def chat_turn() -> None:
        hub.history.clear(target["id"])
        hub.history.append(target["id"], [("user", "hello")])
        hub.complete_chat("k", target["id"], "m")

    benches: list[tuple[str, Callable[[], Any], int]] = [
        ("chat_context()", lambda: hub.chat_context("client:x"), 300),
        ("history.list()", hub.history.list, 100),
        ("history.get(60 msgs)", lambda: hub.history.get(target["id"]), 300),
        ("list_conversations()", hub.list_conversations, 100),
        (
            "GET /components",
            lambda: urllib.request.urlopen(
                urllib.request.Request(base + "/components", headers=auth)
            ).read(),
            100,
        ),
        ("POST /mcp tools/list", lambda: post(base + "/mcp", mcp_list, auth), 200),
        (
            "POST /mcp tools/call board_list",
            lambda: post(base + "/mcp", mcp_call, auth),
            200,
        ),
        (
            f"proxy stream ({TOKENS} tok)",
            lambda: post(
                base + "/v1/chat/completions",
                chat_payload,
                {**auth, "X-Motherboard-Record": "off"},
            ),
            50,
        ),
        (
            "proxy stream+record",
            lambda: post(base + "/v1/chat/completions", chat_payload, auth),
            50,
        ),
        (f"dashboard chat turn ({TOKENS} tok)", chat_turn, 30),
    ]
    profile = "--profile" in sys.argv
    profiler = cProfile.Profile() if profile else None
    for name, fn, runs in benches:
        if profiler:
            profiler.enable()
        timed(name, fn, runs)
        if profiler:
            profiler.disable()
    if profiler:
        pstats.Stats(profiler).sort_stats("cumulative").print_stats(40)
    hub.stop()
    gateway.shutdown()


if __name__ == "__main__":
    main()
