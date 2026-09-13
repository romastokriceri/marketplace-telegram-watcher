"""Vinted 403 circuit-breaker (no network)."""

from __future__ import annotations

import time

import vinted_parser
from vinted_parser import VintedParser


def test_403_sets_cooldown_and_skips(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int):
            self.status_code = code
            self.headers = {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise vinted_parser.RequestException(f"HTTP {self.status_code}")

        def json(self):
            return {"items": []}

    class FakeSession:
        def __init__(self, *a, **k):
            self.headers = {}

        def get(self, url, **kwargs):
            hits.append(url)
            if "/api/" in url:
                return Resp(403)
            return Resp(403)

        def close(self):
            pass

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession)
    # skip __init__ bootstrap storm
    monkeypatch.setattr(
        VintedParser, "_bootstrap_session", lambda self, domain, force=False: True
    )

    p = VintedParser.__new__(VintedParser)
    p.session_ttl_seconds = 900
    p._sessions = {}
    p._bootstrapped_at = {"de": time.monotonic()}
    p._blocked_until = {}
    p._block_streak = {}
    p._domain_locks = {}

    # restore real bootstrap for the force path inside fetch
    def boot(self, domain, force=False):
        return True

    monkeypatch.setattr(VintedParser, "_bootstrap_session", boot)

    # Force catalog 403 path with bootstrap "ok" then still 403
    class FakeSession2(FakeSession):
        def get(self, url, **kwargs):
            hits.append(url)
            if url.endswith("/"):
                return Resp(200)
            return Resp(403)

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession2)
    p._sessions = {}

    out = p._fetch_raw_sync({"search_text": "x", "per_page": 20, "order": "newest_first"}, "de")
    assert out == []
    assert p._blocked_until.get("de", 0) > time.monotonic()
    assert p._block_streak.get("de", 0) >= 1

    # second call should skip without new API hit count explosion
    before = len(hits)
    out2 = p._fetch_raw_sync({"search_text": "x", "per_page": 20, "order": "newest_first"}, "de")
    assert out2 == []
    assert len(hits) == before
