"""VINTED_SKIP_ZERO_FEEDBACK + seller age via seller_filters."""

from __future__ import annotations

from base import Item
from scheduler import Scheduler
from seller_filters import parse_seller_rating, should_skip_low_rating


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


def test_low_vinted_rating_is_filtered_but_missing_rating_is_fail_open(monkeypatch):
    monkeypatch.setenv("VINTED_SELLER_RATING_FILTER_ENABLED", "1")
    monkeypatch.setenv("VINTED_MIN_SELLER_RATING", "4")
    monkeypatch.setenv("VINTED_SKIP_ZERO_FEEDBACK", "0")
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")

    assert parse_seller_rating({"feedback_reputation": "4,7/5"}) == 4.7
    assert should_skip_low_rating({"feedback_reputation": 3.9}) is True
    assert should_skip_low_rating({"feedback_reputation": 4.0}) is False
    assert should_skip_low_rating({}) is False
    assert Scheduler.__new__(Scheduler)._should_skip_seller(
        _item(feedback_reputation=3.5)
    ) is True


def test_vinted_items_sort_known_ratings_high_to_low(monkeypatch):
    monkeypatch.setenv("VINTED_SORT_BY_RATING", "1")
    scheduler = Scheduler.__new__(Scheduler)
    items = [
        _item(),
        _item(feedback_reputation=4.1),
        _item(feedback_reputation=4.8),
    ]
    items[0].item_id = "missing"
    items[1].item_id = "low"
    items[2].item_id = "high"
    assert [item.item_id for item in scheduler._sort_items_for_delivery("vinted", items)] == [
        "high",
        "low",
        "missing",
    ]
