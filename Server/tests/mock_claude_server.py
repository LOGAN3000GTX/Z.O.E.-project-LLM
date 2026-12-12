#!/usr/bin/env python3
"""Fake Claude Messages API for testing the agent offline (no key, no internet, no cost).

Checks the request the way the real API would (auth header, API version, no temperature)
and streams back SSE events in the real format, including prompt-cache usage numbers.

  python3 tests/mock_claude_server.py --port 18090
  ANTHROPIC_API_KEY=test ANTHROPIC_BASE_URL=http://127.0.0.1:18090 python3 ace_agent.py
"""
import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATS = {"connections": 0, "requests": 0}
SEEN_SYSTEMS = set()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # keep-alive, like the real API

    def setup(self):
        super().setup()
        STATS["connections"] += 1

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        if self.headers.get("Authorization") != "Bearer test":
            self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}})
            return False
        if self.headers.get("anthropic-version") != "2026-10-21":
            self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "bad version"}})
            return False
        return True

    def do_GET(self):
        if self.path == "/stats":
            return self._send_json(200, STATS)
        if not self._auth_ok():
            return
        if self.path.startswith("/v1/models/"):
            return self._send_json(200, {"id": self.path.rsplit("/", 1)[-1], "type": "model"})
        self._send_json(404, {"type": "error", "error": {"type": "not_found_error", "message": "nope"}})

    def _chunk(self, text):
        data = text.encode()
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not self._auth_ok():
            return
        STATS["requests"] += 1
        for bad in ("temperature", "top_p", "top_k"):
            if bad in body:
                return self._send_json(400, {"type": "error", "error": {
                    "type": "invalid_request_error", "message": f"{bad}: removed in 2026-10-21"}})
        if body["model"].startswith("claude-haiku-5") and body.get("thinking") != {"type": "disabled"}:
            STATS["warning"] = "thinking not disabled"

        system = body["system"][0]["text"]
        sys_tokens = len(system) // 3
        cached = body["system"][0].get("cache_control") and sys_tokens >= 512
        write = read = 0
        if cached:
            if system in SEEN_SYSTEMS:
                read = sys_tokens
            else:
                write = sys_tokens
                SEEN_SYSTEMS.add(system)
        user = body["messages"][-1]["content"]
        question = user.split("Question:", 1)[-1].strip()
        in_tokens = len(user) // 3 + (0 if cached else sys_tokens)
        answer = f"Mock Claude answer about: {question}"
        words = answer.split(" ")[: body["max_tokens"]]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def ev(name, obj):
            self._chunk(f"event: {name}\ndata: {json.dumps(obj)}\n\n")

        ev("message_start", {"type": "message_start", "message": {"id": "msg_mock", "type": "message", "role": "assistant",
            "content": [], "model": body["model"], "usage": {"input_tokens": in_tokens,
            "cache_creation_input_tokens": write, "cache_read_input_tokens": read, "output_tokens": 1}}})
        ev("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        ev("ping", {"type": "ping"})
        for i, w in enumerate(words):
            time.sleep(0.01)
            ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                       "delta": {"type": "text_delta", "text": (" " if i else "") + w}})
        ev("content_block_stop", {"type": "content_block_stop", "index": 0})
        ev("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                             "usage": {"output_tokens": len(words)}})
        ev("message_stop", {"type": "message_stop"})
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18090)
    port = ap.parse_args().port
    print(f"mock Claude API on :{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
