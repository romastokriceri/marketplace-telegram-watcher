"""VINTED_SKIP_ZERO_FEEDBACK + seller age via seller_filters."""

from __future__ import annotations

from base import Item
from scheduler import Scheduler


def _item(platform: str = "vinted", **meta) -> Item:
    return Item(
        platform=platform,
        item_id="1",
        title="t",
        price=1.0,
        currency="EUR",
        url="https://example.test/1",
        image_url="",
        seller_meta=dict(meta),
    )


def test_skip_zero_feedback_when_present(monkeypatch):
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_seller(_item(feedback_count=0)) is True
    assert s._should_skip_seller(_item(feedback_count=3)) is False


def test_missing_feedback_still_posts(monkeypatch):
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_seller(_item()) is False


def test_young_account_skipped(monkeypatch):
    monkeypatch.setenv("VINTED_SKIP_ZERO_FEEDBACK", "0")
    monkeypatch.delenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_DAYS", "365")
    import time

    s = Scheduler.__new__(Scheduler)
    young_ts = time.time() - 30 * 86400
    assert s._should_skip_seller(_item(created_at_ts=young_ts)) is True
    assert (
        s._should_skip_seller(_item(platform="kleinanzeigen", created_at_ts=young_ts))
        is True
    )
    assert s._should_skip_seller(_item(platform="ebay", created_at_ts=young_ts)) is False


def test_can_disable_feedback(monkeypatch):
    monkeypatch.setenv("VINTED_SKIP_ZERO_FEEDBACK", "0")
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_seller(_item(feedback_count=0)) is False
