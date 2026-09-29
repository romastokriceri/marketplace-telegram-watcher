"""Startup seed + max-age skip after downtime."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from base import Item
from db import Watch
from scheduler import Scheduler, WatchGroup
import test_smoke


def make_config(tmp_path):
    return test_smoke.make_config(tmp_path)


def _watch(**kwargs) -> Watch:
    base = dict(
        id=1,
        platform="vinted",
        url="",
        params_json=json.dumps({"keywords": ["nike"], "domain": "de"}),
        tag="t",
        active=True,
        created_at="2026-01-01",
        owner_chat_id=111,
    )
    base.update(kwargs)
    return Watch(**base)


def _item(item_id: str, published_at_ts: float | None = None) -> Item:
    return Item(
        platform="vinted",
        item_id=item_id,
        title="t",
        price=1.0,
        currency="EUR",
        url=f"https://www.vinted.de/items/{item_id}",
        image_url="",
        published_at_ts=published_at_ts,
    )


@pytest.mark.asyncio
async def test_startup_seed_marks_without_posting(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(**{**config.__dict__, "startup_seed_dedupe": True})
    scheduler = Scheduler(config)
    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[_item("1"), _item("2")])
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(is_new=AsyncMock(return_value=True), mark_posted=mark)
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())

    await scheduler._run_watch(_watch())
    assert mark.await_count == 2
    post.assert_not_awaited()
    assert 1 in scheduler._startup_seeded_watches

    # другий прохід — уже постимо
    scheduler.parsers["vinted"].fetch = AsyncMock(return_value=[_item("3")])
    await scheduler._run_watch(_watch())
    post.assert_awaited()


@pytest.mark.asyncio
async def test_max_age_skips_stale(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 5}
    )
    scheduler = Scheduler(config)
    old = _item("old", published_at_ts=time.time() - 3600)
    fresh = _item("new", published_at_ts=time.time() - 60)
    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[old, fresh])
    )
    posted: list[str] = []

    async def fake_post(item, *a, **k):
        posted.append(item.item_id)
        return True

    monkeypatch.setattr("scheduler.post_item", fake_post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    marked: list[str] = []

    async def mark(item):
        marked.append(item.item_id)

    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_found_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_posted_async", AsyncMock())

    await scheduler._run_watch(_watch())
    assert posted == ["new"]
    assert "old" in marked


@pytest.mark.asyncio
async def test_max_age_after_enrich_catches_html_stale(monkeypatch, tmp_path):
    """Раніше age check був ДО fetch_detail → HTML без ts пролітав у пости."""
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 5}
    )
    scheduler = Scheduler(config)

    bare = _item("late")  # no published_at_ts yet

    async def enrich(item):
        item.published_at_ts = time.time() - 3600  # 1h old — після enrich
        return item

    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[bare]),
        fetch_detail=enrich,
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())

    await scheduler._run_watch(_watch())
    post.assert_not_awaited()
    mark.assert_awaited()


@pytest.mark.asyncio
async def test_vinted_no_ts_after_enrich_skipped_by_default(monkeypatch, tmp_path):
    """Дефолт VINTED_MAX_AGE_REQUIRE_TS=1: html без ts не постимо."""
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 5}
    )
    scheduler = Scheduler(config)

    async def enrich(item):
        return item  # still no ts

    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[_item("nots")]),
        fetch_detail=enrich,
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_found_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_posted_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())
    monkeypatch.delenv("VINTED_MAX_AGE_REQUIRE_TS", raising=False)
    monkeypatch.setenv("VINTED_API_CATALOG", "1")

    await scheduler._run_watch(_watch())
    post.assert_not_awaited()
    mark.assert_awaited()


@pytest.mark.asyncio
async def test_stale_after_slow_ai_skipped_before_post(monkeypatch, tmp_path):
    """Лот був свіжий на enrich, але AI затримав — перед TG знову age-check."""
    config = make_config(tmp_path)
    config = type(config)(
        **{
            **config.__dict__,
            "startup_seed_dedupe": False,
            "item_max_age_minutes": 5,
            "ai_filter_enabled": True,
        }
    )
    scheduler = Scheduler(config)
    # свіжий на момент «знайшли»
    item = _item("late", published_at_ts=time.time() - 60)

    async def slow_relevant(*_a, **_k):
        # симулюємо, що до посту лоту вже >5 хв
        item.published_at_ts = time.time() - 600
        return True, None

    scheduler._is_relevant = slow_relevant  # type: ignore[method-assign]
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    filt = AsyncMock()
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", filt)

    group = WatchGroup(platform="vinted", params={}, watches=[_watch()])
    posted, relevant = await scheduler._post_to_group_owners(item, group)
    assert posted is False
    assert relevant is False
    post.assert_not_awaited()
    filt.assert_awaited()


@pytest.mark.asyncio
async def test_vinted_html_only_no_ts_assumes_fresh(monkeypatch, tmp_path):
    """VINTED_API_CATALOG=0 + no ts after enrich → first-seen, не fail-closed."""
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 5}
    )
    scheduler = Scheduler(config)
    monkeypatch.setenv("VINTED_API_CATALOG", "0")
    monkeypatch.setenv("VINTED_HTML_ASSUME_FRESH", "1")
    monkeypatch.setenv("VINTED_MAX_AGE_REQUIRE_TS", "1")

    async def enrich(item):
        return item

    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[_item("htmlfresh")]),
        fetch_detail=enrich,
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_found_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_posted_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())

    await scheduler._run_watch(_watch())
    post.assert_awaited()
    mark.assert_awaited()


@pytest.mark.asyncio
async def test_vinted_no_ts_require_ts_skips(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 5}
    )
    scheduler = Scheduler(config)
    monkeypatch.setenv("VINTED_MAX_AGE_REQUIRE_TS", "1")
    monkeypatch.setenv("VINTED_API_CATALOG", "1")  # API mode → no assume-fresh

    async def enrich(item):
        return item

    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[_item("nots")]),
        fetch_detail=enrich,
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_filtered_async", AsyncMock())

    await scheduler._run_watch(_watch())
    post.assert_not_awaited()
    mark.assert_awaited()


@pytest.mark.asyncio
async def test_morning_seed_after_night(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 0}
    )
    scheduler = Scheduler(config)
    scheduler._morning_seed_watches.add(1)
    scheduler.parsers["vinted"] = SimpleNamespace(
        fetch=AsyncMock(return_value=[_item("n1"), _item("n2")])
    )
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())

    await scheduler._run_watch(_watch())
    assert mark.await_count == 2
    post.assert_not_awaited()
    assert 1 not in scheduler._morning_seed_watches


@pytest.mark.asyncio
async def test_post_cooldown_reseed_skips_backlog(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 0}
    )
    scheduler = Scheduler(config)

    class FakeParser:
        def __init__(self):
            self._pending = True

        def consume_reseed_pending(self, domain: str) -> bool:
            if self._pending:
                self._pending = False
                return True
            return False

        fetch = AsyncMock(return_value=[_item("a"), _item("b")])

    parser = FakeParser()
    scheduler.parsers["vinted"] = parser
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())

    await scheduler._run_watch(_watch())
    assert mark.await_count == 2
    post.assert_not_awaited()

    parser.fetch = AsyncMock(return_value=[_item("c")])
    await scheduler._run_watch(_watch())
    post.assert_awaited()


@pytest.mark.asyncio
async def test_post_cooldown_reseed_keeps_fresh(monkeypatch, tmp_path):
    config = make_config(tmp_path)
    config = type(config)(
        **{**config.__dict__, "startup_seed_dedupe": False, "item_max_age_minutes": 0}
    )
    scheduler = Scheduler(config)
    monkeypatch.setenv("VINTED_RESEED_FRESH_SECONDS", "180")

    class FakeParser:
        def consume_reseed_pending(self, domain: str) -> bool:
            return True

        fetch = AsyncMock(
            return_value=[
                _item("old", published_at_ts=time.time() - 600),
                _item("new", published_at_ts=time.time() - 30),
            ]
        )

    scheduler.parsers["vinted"] = FakeParser()
    post = AsyncMock(return_value=True)
    monkeypatch.setattr("scheduler.post_item", post)
    monkeypatch.setattr(
        "scheduler.access.get_user", lambda *a, **k: SimpleNamespace(active=True)
    )
    mark = AsyncMock()
    scheduler.dedupe = SimpleNamespace(
        is_new=AsyncMock(return_value=True), mark_posted=mark
    )
    monkeypatch.setattr("scheduler.stats.record_request_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_found_async", AsyncMock())
    monkeypatch.setattr("scheduler.stats.record_item_posted_async", AsyncMock())

    await scheduler._run_watch(_watch())
    post.assert_awaited()
    assert post.await_args.args[0].item_id == "new"
    # old seeded (+ possibly new after successful post)
    assert mark.await_count >= 1
