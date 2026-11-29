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


def test_min_two_feedback_and_two_stars_defaults(monkeypatch):
    monkeypatch.delenv("VINTED_MIN_SELLER_FEEDBACK", raising=False)
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    monkeypatch.delenv("VINTED_MIN_SELLER_RATING", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    s = Scheduler.__new__(Scheduler)

    # 1 review must be skipped (minimum 2 reviews)
    assert s._should_skip_seller(_item(feedback_count=1, feedback_reputation=1.0)) is True
    # 2 reviews + 2.0 stars (0.40 on 0..1 Vinted scale) passes
    assert s._should_skip_seller(_item(feedback_count=2, feedback_reputation=0.40)) is False
    # 2 reviews + 1.8 stars (0.36 on 0..1 Vinted scale) skipped
    assert s._should_skip_seller(_item(feedback_count=2, feedback_reputation=0.36)) is True
    # 5.0 stars (1.0) and 4.9 stars (0.98) on Vinted 0..1 scale are NOT misread as <2 stars
    assert parse_seller_rating({"feedback_reputation": 1.0}) == 5.0
    assert parse_seller_rating({"feedback_reputation": 0.98}) == 4.9
    assert s._should_skip_seller(_item(feedback_count=10, feedback_reputation=0.98)) is False
    assert s._should_skip_seller(_item(feedback_count=10, feedback_reputation=1.0)) is False


def test_banned_and_breakdown_and_fail_closed(monkeypatch):
    monkeypatch.delenv("VINTED_MIN_SELLER_FEEDBACK", raising=False)
    monkeypatch.delenv("VINTED_MIN_SELLER_RATING", raising=False)
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "1")
    s = Scheduler.__new__(Scheduler)

    assert s._should_skip_seller(_item(is_account_banned=True, feedback_count=50)) is True
    assert parse_seller_rating({"positive_feedback_count": 2, "negative_feedback_count": 1}) == 3.67

    monkeypatch.setenv("VINTED_SELLER_FAIL_CLOSED", "1")
    assert s._should_skip_seller(_item(id=1)) is True  # missing feedback/rating
    monkeypatch.setenv("VINTED_REQUIRE_ACCOUNT_AGE", "1")
    assert s._should_skip_seller(_item(feedback_count=5, feedback_reputation=0.9)) is True  # missing age
    import time

    assert s._should_skip_seller(
        _item(feedback_count=5, feedback_reputation=0.9, created_at_ts=time.time() - 400 * 86400)
    ) is False


def test_extract_localized_vinted_member_since():
    import time
    from seller_filters import extract_vinted_member_since, parse_account_created_ts

    now = 1_795_800_000.0  # Nov 2026
    de = extract_vinted_member_since("Mitglied seit Mai 2026", now=now)
    assert de and (now - parse_account_created_ts(de)) < 365 * 86400

    pl = extract_vinted_member_since("Członek od maja 2021", now=now)
    assert pl and (now - parse_account_created_ts(pl)) > 365 * 86400

    rel = extract_vinted_member_since("Mitglied seit vor 6 Monaten", now=now)
    assert rel and (now - parse_account_created_ts(rel)) < 365 * 86400

    # Caption shows verified info or warning when unverified
    from telegram_poster import build_caption

    unverified = _item(id=1)
    assert "не перевірено" in build_caption(unverified)
    partial = _item(id=1, feedback_count=5)
    assert "перевірено частково" in build_caption(partial)
    verified = _item(
        feedback_count=12,
        feedback_reputation=0.96,
        created_at_ts=time.time() - 800 * 86400,
    )
    cap = build_caption(verified)
    assert "4.8/5" in cap
    assert "12 відгуків" in cap
    assert "не перевірено" not in cap
    assert "перевірено частково" not in cap


def test_scheduler_skips_cached_scammer_before_fetch_detail(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    import test_smoke
    from db import Watch
    from scheduler import Scheduler
    from vinted_parser import VintedParser
    from vinted_seller_cache import VintedSellerCache

    monkeypatch.setenv("VINTED_SELLER_CACHE_DB_PATH", str(tmp_path / "sc.db"))
    cache = VintedSellerCache(str(tmp_path / "sc.db"))
    cache.put("de", "4242", {"id": 4242, "feedback_count": 1, "feedback_reputation": 1.0})

    parser = VintedParser.__new__(VintedParser)
    parser._seller_cache = cache
    fetch_detail_spy = AsyncMock(side_effect=lambda it: it)
    parser.fetch = AsyncMock(
        return_value=[
            _item(
                platform="vinted",
                id=4242,
            )
        ]
    )
    parser.fetch_detail = fetch_detail_spy

    cfg = test_smoke.make_config(tmp_path)
    cfg = type(cfg)(**{**cfg.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 0})
    scheduler = Scheduler(cfg)
    scheduler.parsers["vinted"] = parser
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr("scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True))
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(is_new=AsyncMock(return_value=True), mark_posted=mark)
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_found_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())

    watch = Watch(
        id=1,
        platform="vinted",
        url="",
        params_json='{"keywords":["mlp"],"domain":"de"}',
        tag="t",
        active=True,
        created_at="2026-01-01",
        owner_chat_id=111,
    )
    asyncio.run(scheduler._run_watch(watch))
    fetch_detail_spy.assert_not_awaited()
    post.assert_not_awaited()
    mark.assert_awaited()
