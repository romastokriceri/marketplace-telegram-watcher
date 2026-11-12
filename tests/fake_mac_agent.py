"""Фейковий Mac-агент для тестів сервера (stdlib, без реального Vinted).

Значення маршруту: (status, json_payload, delay_s) або функція (body: dict, n: int) -> такий
кортеж, де n це номер виклику цього маршруту (з 1).
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET = "test-secret-value"


class FakeAgent:
    def __init__(self) -> None:
        self.routes: dict = {("GET", "/health"): (200, {"ok": True, "service": "fake-mac"}, 0)}
        self.seen: list[tuple[str, str, dict]] = []  # (method, path, body)
        self._counts: dict = {}
        self._srv: ThreadingHTTPServer | None = None
        self.port = 0

    def set(self, method: str, path: str, status=200, payload=None, delay: float = 0.0):
        self.routes[(method, path)] = (status, payload if payload is not None else {}, delay)

    def set_login(self, code: str, delay: float = 0.0, **extra):
        ok = code == "ok"
        self.set("POST", "/v1/login", 200, {"ok": ok, "code": code, **extra}, delay)

    def count(self, path: str) -> int:
        return sum(1 for _, p, _ in self.seen if p == path)

    def start(self, port: int = 0) -> "FakeAgent":
        agent = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n).decode() if n else ""
                try:
                    body = json.loads(raw) if raw else {}
                except ValueError:
                    body = {}
                key = (self.command, self.path)
                agent.seen.append((self.command, self.path, body))
                agent._counts[key] = agent._counts.get(key, 0) + 1
                if self.headers.get("X-Mac-Agent-Secret") != SECRET:
                    status, payload, delay = 401, {"detail": "no"}, 0
                else:
                    spec = agent.routes.get(key, (404, {}, 0))
                    if callable(spec):
                        spec = spec(body, agent._counts[key])
                    status, payload, delay = spec
                if delay:
                    time.sleep(delay)
                out = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_GET = do_POST = _serve

        self._srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        self._srv.daemon_threads = True
        self.port = self._srv.server_port
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1/prepare"
