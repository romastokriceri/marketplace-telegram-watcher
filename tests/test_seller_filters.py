"""Seller age / zero-feedback filters."""

from __future__ import annotations

import time

from seller_filters import (
    extract_ka_member_since,
    parse_account_created_ts,
    should_skip_seller,
    should_skip_young_account,
    should_skip_zero_feedback,
)


def test_zero_feedback_default_on(monkeypatch):
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    assert should_skip_zero_feedback({"feedback_count": 0}) is True
    assert should_skip_zero_feedback({"feedback_count": 2}) is False
    assert should_skip_zero_feedback({}) is False


def test_young_account_vinted_and_ka(monkeypatch):
    monkeypatch.delenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_DAYS", "365")
    now = time.time()
    young = {"created_at_ts": now - 100 * 86400}
    old = {"created_at_ts": now - 400 * 86400}
    assert should_skip_young_account("vinted", young, now=now) is True
    assert should_skip_young_account("kleinanzeigen", young, now=now) is True
    assert should_skip_young_account("vinted", old, now=now) is False
    assert should_skip_young_account("ebay", young, now=now) is False
    assert should_skip_young_account("vinted", {}, now=now) is False


def test_missing_date_posts(monkeypatch):
    monkeypatch.delenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", raising=False)
    assert should_skip_seller("vinted", {"feedback_count": 5}) is False
    assert should_skip_seller("kleinanzeigen", {}) is False


def test_extract_ka_aktiv_seit():
    text = "Verkäufer Profil Aktiv seit 15.03.2020 Bewertungen"
    meta = extract_ka_member_since(text)
    assert meta["aktiv_seit"] == "15.03.2020"
    assert parse_account_created_ts(meta) is not None


def test_parse_iso_created_at():
    ts = parse_account_created_ts({"created_at": "2020-06-01T12:00:00Z"})
    assert ts is not None
    assert ts < time.time() - 365 * 86400
