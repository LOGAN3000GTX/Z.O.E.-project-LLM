#!/usr/bin/env python3
"""Fake llama-server for testing the agent without a model (on any PC).

It speaks the same streaming /v1/chat/completions protocol and "answers" with the
first sentence of the first lore note it was given.

  python3 tests/mock_llama_server.py --port 8080
  python3 ace_agent.py --server http://127.0.0.1:8080
"""
import argparse
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._json({"status": "ok"})
        if self.path == "/v1/models":
            return self._json({"data": [{"id": "mock-model.gguf"}]})
        self.send_error(404)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        user = req["messages"][-1]["content"]
        m = re.search(r"\[1\][^\n]*\n(.+?[.!?])(\s|$)", user, re.S)
        answer = m.group(1) if m else "That's not in my lore notes."
        words = answer.split(" ")[: req.get("max_tokens", 200)]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        t0 = time.time()
        delay = float(os.environ.get("MOCK_DELAY", "0.01"))
        for i, w in enumerate(words):
            time.sleep(delay)
            chunk = {"choices": [{"delta": {"content": (" " if i else "") + w}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
        done = {"choices": [{"delta": {}, "finish_reason": "stop"}],
                "timings": {"prompt_n": len(user.split()), "cache_n": 60, "predicted_n": len(words),
                            "predicted_per_second": len(words) / max(time.time() - t0, 1e-6)}}
        self.wfile.write(f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())
        self.wfile.flush()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    port = ap.parse_args().port
    print(f"mock llama-server on :{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
