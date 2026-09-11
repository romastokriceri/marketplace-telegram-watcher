import logging
from pathlib import Path

import debug_dump
from vinted_parser import VintedParser


def test_install_writes_warning_and_error(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    monkeypatch.setenv("DEBUG_DUMP_ENABLED", "1")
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


def test_append_jsonl_and_event(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_DUMP_DIR", str(tmp_path))
    debug_dump.append_jsonl("vinted_latency.jsonl", {"lag_seconds": 12.5})
    debug_dump.dump_event("test_kind", {"x": 1})
    assert (tmp_path / "vinted_latency.jsonl").exists()
    assert list((tmp_path / "events").glob("*.jsonl"))


def test_vinted_published_at_and_seller_meta():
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
    assert item.seller_meta.get("feedback_count") == 0
