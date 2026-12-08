"""Локальный JSON-RPC сервер для тестов rpc/sender: настоящий HTTP (keep-alive, таймауты), ответ — по сценарию."""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FakeNode:
    """behave(method, params) → ("result", v) | ("error", {...}) | ("http", code) | ("sleep", s) | ("garbage", None)."""

    def __init__(self, behave):
        self.behave = behave
        self.calls: list[tuple[str, list]] = []
        node = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                node.calls.append((req["method"], req["params"]))
                kind, v = node.behave(req["method"], req["params"])
                if kind == "sleep":
                    time.sleep(v)
                    kind, v = "result", "0x1"
                if kind == "http":
                    body, code = b"busy", v
                elif kind == "garbage":
                    body, code = b"<html>", 200
                else:
                    body, code = json.dumps({"jsonrpc": "2.0", "id": req["id"], kind: v}).encode(), 200
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        ThreadingHTTPServer.request_queue_size = 64      # S4: симуляции идут пачкой параллельно (дефолт 5 рвёт)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


@pytest.fixture
def fake_node():
    made = []

    def make(behave):
        n = FakeNode(behave)
        made.append(n)
        return n

    yield make
    for n in made:
        n.close()
