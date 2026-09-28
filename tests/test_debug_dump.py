import logging
from pathlib import Path

import debug_dump
from vinted_parser import VintedParser


def test_install_writes_warning_and_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_DUMP_ENABLED", "1")
    monkeypatch.setenv("DEBUG_CLOUD_ALERTS", "0")
    debug_dump._installed = False
    path = debug_dump.install_debug_logging()
    assert path == tmp_path

    log = logging.getLogger("debug_dump_test")
    log.warning("hello warn")
    log.error("hello err")

    warns = list(tmp_path.glob("*_warnings.log"))
    errs = list(tmp_path.glob("*_errors.log"))
    assert warns and "hello warn" in warns[0].read_text(encoding="utf-8")
    assert errs and "hello err" in errs[0].read_text(encoding="utf-8")
    assert "hello err" not in warns[0].read_text(encoding="utf-8")


def test_cloud_alert_posts_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_DUMP_ENABLED", "1")
    monkeypatch.setenv("DEBUG_CLOUD_ALERTS", "1")
    monkeypatch.setenv("DEBUG_CLOUD_TELEGRAM", "0")
    monkeypatch.delenv("BETTERSTACK_SOURCE_TOKEN", raising=False)
    monkeypatch.delenv("BETTERSTACK_INGEST_HOST", raising=False)
    monkeypatch.setenv("DEBUG_CLOUD_WEBHOOK_URL", "https://hooks.example.test/x")
    monkeypatch.setenv("DEBUG_CLOUD_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("DEBUG_CLOUD_MIN_LEVEL", "ERROR")
    debug_dump._installed = False

    posted: list[bytes] = []

    class FakeResp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=8):
        posted.append(req.data)
        return FakeResp()

    monkeypatch.setattr(debug_dump.urllib.request, "urlopen", fake_urlopen)
    debug_dump.install_debug_logging()
    logging.getLogger("cloud_test").error("token=secret-value boom")
    assert posted
    body = posted[0].decode()
    assert "boom" in body
    assert "secret-value" not in body
    assert "<redacted>" in body


def test_cloud_alert_posts_betterstack(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_DUMP_ENABLED", "1")
    monkeypatch.setenv("DEBUG_CLOUD_ALERTS", "1")
    monkeypatch.setenv("DEBUG_CLOUD_TELEGRAM", "0")
    monkeypatch.delenv("DEBUG_CLOUD_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("BETTERSTACK_SOURCE_TOKEN", "test-source-token")
    monkeypatch.setenv(
        "BETTERSTACK_INGEST_HOST", "s99.eu-nbg-2.betterstackdata.com"
    )
    monkeypatch.setenv("DEBUG_CLOUD_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("DEBUG_CLOUD_MIN_LEVEL", "ERROR")
    debug_dump._installed = False

    posted: list[tuple[str, dict, bytes]] = []

    class FakeResp:
        def read(self):
            return b""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=8):
        posted.append((req.full_url, dict(req.header_items()), req.data))
        return FakeResp()

    monkeypatch.setattr(debug_dump.urllib.request, "urlopen", fake_urlopen)
    debug_dump.install_debug_logging()
    logging.getLogger("bs_test").error("betterstack boom password=hunter2")

    assert posted
    url, headers, data = posted[0]
    assert url == "https://s99.eu-nbg-2.betterstackdata.com"
    assert headers.get("Authorization") == "Bearer test-source-token"
    body = data.decode()
    assert "betterstack boom" in body
    assert "hunter2" not in body
    assert '"level": "error"' in body
    assert '"service": "marketplace-telegram-watcher"' in body


def test_redact_secrets():
    out = debug_dump._redact("Authorization: Bearer abc.secret.xyz")
    assert "abc.secret.xyz" not in out
    assert "<redacted>" in out
    assert "<redacted>" in debug_dump._redact("api_key=abc123")
    assert "abc123" not in debug_dump._redact("api_key=abc123")


def test_append_jsonl_and_event(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    debug_dump.append_jsonl("vinted_latency.jsonl", {"lag_seconds": 12.5})
    debug_dump.dump_event("test_kind", {"x": 1})
    assert (tmp_path / "vinted_latency.jsonl").exists()
    assert list((tmp_path / "events").glob("*.jsonl"))


def test_vinted_published_at_prefers_created_over_older_photo():
    """Фото часто старше за publish — UI каже «щойно», ми раніше брали photo → «9 хв»."""
    created = 1_700_000_600.0
    photo_older = 1_700_000_000.0  # на 10 хв раніше
    raw = {
        "id": 99,
        "title": "t",
        "url": "https://www.vinted.de/items/99",
        "price": {"amount": "10", "currency_code": "EUR"},
        "created_at_ts": created,
        "photo": {"high_resolution": {"timestamp": photo_older}, "url": "u"},
        "user": {"id": 1, "login": "u", "feedback_count": 0},
    }
    item = VintedParser._parse_item(VintedParser.__new__(VintedParser), raw)
    assert item is not None
    assert item.published_at_ts == created
    assert item.seller_meta.get("feedback_count") == 0


def test_vinted_published_at_photo_fallback_when_no_created():
    raw = {
        "id": 99,
        "title": "t",
        "url": "https://www.vinted.de/items/99",
        "price": {"amount": "10", "currency_code": "EUR"},
        "photo": {"high_resolution": {"timestamp": 1700000000}, "url": "u"},
        "user": {"id": 1, "login": "u", "feedback_count": 0},
    }
    item = VintedParser._parse_item(VintedParser.__new__(VintedParser), raw)
    assert item is not None
    assert item.published_at_ts == 1700000000.0


def test_vinted_published_at_from_iso_created_at():
    raw = {
        "id": 100,
        "title": "t",
        "url": "https://www.vinted.de/items/100",
        "price": {"amount": "5", "currency_code": "EUR"},
        "photo": {
            "url": "u",
            "high_resolution": {"timestamp": 1_600_000_000},  # старіше фото
        },
        "created_at": "2024-06-01T12:00:00Z",
    }
    item = VintedParser._parse_item(VintedParser.__new__(VintedParser), raw)
    assert item is not None
    assert item.published_at_ts == 1717243200.0
