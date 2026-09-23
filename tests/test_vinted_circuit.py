"""Vinted 403/404 circuit-breaker (no network)."""

from __future__ import annotations

import time

import vinted_parser
from vinted_parser import VintedParser


def _bare_parser() -> VintedParser:
    p = VintedParser.__new__(VintedParser)
    p.session_ttl_seconds = 900
    p._sessions = {}
    p._bootstrapped_at = {"de": time.monotonic()}
    p._blocked_until = {}
    p._block_streak = {}
    p._block_logged_until = {}
    p._reseed_pending = {}
    p.reseed_after_cooldown_seconds = 120.0
    p._domain_locks = {}
    p._session_proxy = {}
    p._last_catalog_html = {}
    p._cooldown_cleared_at = {}
    return p


def test_403_sets_cooldown_and_skips(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    monkeypatch.setenv("VINTED_PLAYWRIGHT_CATALOG", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int):
            self.status_code = code
            self.headers = {}
            self.text = ""

        def raise_for_status(self):
            if self.status_code >= 400:
                raise vinted_parser.RequestException(f"HTTP {self.status_code}")

        def json(self):
            return {"items": []}

    class FakeSession:
        def __init__(self, *a, **k):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            hits.append(url)
            if url.endswith("/"):
                return Resp(200)
            return Resp(403)

        def close(self):
            pass

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession)

    p = _bare_parser()

    def boot(self, domain, force=False):
        return True

    monkeypatch.setattr(VintedParser, "_bootstrap_session", boot)

    out = p._fetch_raw_sync(
        {"search_text": "x", "per_page": 20, "order": "newest_first"}, "de"
    )
    assert out == []
    assert p._blocked_until.get("de", 0) > time.monotonic()
    assert p._block_streak.get("de", 0) >= 1

    before = len(hits)
    out2 = p._fetch_raw_sync(
        {"search_text": "x", "per_page": 20, "order": "newest_first"}, "de"
    )
    assert out2 == []
    assert len(hits) == before


def test_404_catalog_cools_without_bootstrap_storm(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    monkeypatch.setenv("VINTED_PLAYWRIGHT_CATALOG", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int):
            self.status_code = code
            self.headers = {}
            self.text = "not found"

        def raise_for_status(self):
            if self.status_code >= 400:
                raise vinted_parser.RequestException(f"HTTP {self.status_code}")

    class FakeSession:
        def __init__(self, *a, **k):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            hits.append(url)
            return Resp(404)

        def close(self):
            pass

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession)
    p = _bare_parser()
    monkeypatch.setattr(
        VintedParser, "_bootstrap_session", lambda self, domain, force=False: True
    )

    out = p._fetch_raw_sync(
        {"search_text": "x", "per_page": 20, "order": "newest_first"}, "de"
    )
    assert out == []
    assert p._blocked_until.get("de", 0) > time.monotonic()
    # API 404 (кілька URL) → HTML catalog fallback → теж 404 → cool down
    api_hits = sum(1 for u in hits if "/api/" in u)
    catalog_hits = sum(1 for u in hits if "/catalog" in u)
    assert 1 <= api_hits <= 3
    assert catalog_hits >= 1
    assert len(hits) <= 8  # без bootstrap-storm


def test_bootstrap_respects_cooldown(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    hits: list[str] = []

    class Resp:
        def __init__(self, code: int):
            self.status_code = code
            self.headers = {}
            self.text = ""

        def raise_for_status(self):
            pass

    class FakeSession:
        def __init__(self, *a, **k):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            hits.append(url)
            return Resp(403)

        def close(self):
            pass

    monkeypatch.setattr(vinted_parser.requests, "Session", FakeSession)
    p = _bare_parser()
    p._bootstrapped_at = {}

    assert p._bootstrap_session("de", force=True) is False
    assert p._is_cooling("de")
    before = len(hits)
    # force must NOT bypass Datadome cooldown
    assert p._bootstrap_session("de", force=True) is False
    assert len(hits) == before


def test_bootstrap_failed_message_uses_long_cooldown(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")

    class BoomSession:
        def __init__(self, *a, **k):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            raise vinted_parser.RequestException(
                "403 Client Error: Forbidden for url: https://www.vinted.co.uk/"
            )

        def close(self):
            pass

    monkeypatch.setattr(vinted_parser.requests, "Session", BoomSession)
    p = _bare_parser()
    p._bootstrapped_at = {}
    p._sessions = {}

    assert p._bootstrap_session("uk", force=True) is False
    remaining = p._blocked_until["uk"] - time.monotonic()
    assert remaining >= 250  # ~300s base, not the old 60s storm


def test_soft_block_cooldown_capped(monkeypatch):
    p = _bare_parser()
    monkeypatch.setattr(
        "vinted_proxy_pool.get_pool",
        lambda: type("P", (), {"status": staticmethod(lambda: {"ready": 0, "preferred_alive": False})})(),
    )
    monkeypatch.setattr("vinted_proxy_pool.preferred_proxy_url", lambda: None)
    for _ in range(8):
        p._apply_soft_block_cooldown("fr", 200)
    remaining = p._blocked_until["fr"] - time.monotonic()
    assert remaining <= VintedParser.MAX_SOFT_BLOCK_COOLDOWN_SECONDS + 1
    assert remaining >= 20


def test_soft_block_shorter_when_pool_ready(monkeypatch):
    p = _bare_parser()
    monkeypatch.setattr(
        "vinted_proxy_pool.get_pool",
        lambda: type(
            "P",
            (),
            {
                "status": staticmethod(
                    lambda: {"ready": 2, "preferred_alive": False, "total": 2}
                )
            },
        )(),
    )
    monkeypatch.setattr("vinted_proxy_pool.preferred_proxy_url", lambda: None)
    p._apply_soft_block_cooldown("de", 200)
    remaining = p._blocked_until["de"] - time.monotonic()
    assert remaining <= 21


def test_preferred_alive_clears_cooldown(monkeypatch):
    p = _bare_parser()
    p._blocked_until["uk"] = time.monotonic() + 900
    p._block_streak["uk"] = 4

    monkeypatch.setattr(
        "vinted_proxy_pool.preferred_proxy_url", lambda: "http://mac:1"
    )
    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", lambda *a, **k: True)

    assert p._is_cooling("uk") is False
    assert "uk" not in p._blocked_until
    assert p._block_streak.get("uk") is None


def test_preferred_caps_hard_cooldown(monkeypatch):
    p = _bare_parser()
    monkeypatch.setattr(
        "vinted_proxy_pool.preferred_proxy_url", lambda: "http://mac:1"
    )
    for _ in range(6):
        p._apply_block_cooldown("fr", 403)
    remaining = p._blocked_until["fr"] - time.monotonic()
    assert remaining <= VintedParser.MAX_SOFT_BLOCK_COOLDOWN_SECONDS + 1
