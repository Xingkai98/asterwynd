#!/usr/bin/env python3
"""Minimal OpenAI-compatible fake endpoint for serving replay tests.

Localhost only. Supports /health, /stats and streaming
/v1/chat/completions with configurable delays and failure modes.
"""
from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_STATE = {"requests_started": 0}
_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FakeServing/1"

    def setup(self):
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def log_message(self, format, *args):  # noqa: A003 - stdlib signature
        return

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - stdlib signature
        if self.path in ("/health", "/ready"):
            self._json(200, {"status": "ok"})
            return
        if self.path == "/stats":
            mode = self.server.stats_mode
            if mode == "401":
                self._json(401, {"error": "unauthorized"})
                return
            if mode == "500":
                self._json(500, {"error": "server error"})
                return
            if mode == "404":
                self._json(404, {"error": "not found"})
                return
            with _LOCK:
                started = _STATE["requests_started"]
            if mode == "warm":
                started = max(started, 1)
            if self.server.stats_shape == "nested":
                self._json(200, {"metrics": {"requests_started": started}})
            else:
                self._json(200, {"requests_started": started})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802 - stdlib signature
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        mode = self.server.mode
        if mode == "http500":
            self._json(500, {"error": "boom"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def write_chunk(text: str) -> None:
            payload = text.encode("utf-8")
            self.wfile.write(f"{len(payload):X}\r\n".encode() + payload + b"\r\n")
            self.wfile.flush()

        def frame(payload: dict) -> None:
            write_chunk("data: " + json.dumps(payload) + "\n\n")

        if mode == "error-frame":
            frame({"error": {"type": "server_error", "message": "stream exploded"}})
            write_chunk("data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            self._count()
            return

        frame({"choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]})
        if self.server.ttft_ms:
            time.sleep(self.server.ttft_ms / 1000.0)
        for index in range(self.server.tokens):
            if mode == "bad-sse" and index == 0:
                write_chunk("data: not-json\n\n")
            frame(
                {
                    "choices": [
                        {
                            "delta": {"content": "x"},
                            "finish_reason": None,
                        }
                    ]
                }
            )
            if index + 1 < self.server.tokens and self.server.itl_ms:
                time.sleep(self.server.itl_ms / 1000.0)
        frame({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        frame(
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": self.server.prompt_tokens,
                    "completion_tokens": self.server.tokens,
                    "prompt_tokens_details": {"cached_tokens": self.server.cached_tokens},
                },
            }
        )
        write_chunk("data: [DONE]\n\n")
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        self._count()

    def _count(self) -> None:
        with _LOCK:
            _STATE["requests_started"] += 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--ttft-ms", type=int, default=0)
    parser.add_argument("--itl-ms", type=int, default=0)
    parser.add_argument("--tokens", type=int, default=3)
    parser.add_argument("--mode", default="ok", choices=["ok", "error-frame", "http500", "bad-sse"])
    parser.add_argument("--stats-mode", default="fresh", choices=["fresh", "warm", "401", "500", "404"])
    parser.add_argument("--stats-shape", default="flat", choices=["flat", "nested"])
    parser.add_argument("--prompt-tokens", type=int, default=11)
    parser.add_argument("--cached-tokens", type=int, default=5)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.mode = args.mode
    server.stats_mode = args.stats_mode
    server.stats_shape = args.stats_shape
    server.ttft_ms = args.ttft_ms
    server.itl_ms = args.itl_ms
    server.tokens = args.tokens
    server.prompt_tokens = args.prompt_tokens
    server.cached_tokens = args.cached_tokens
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
