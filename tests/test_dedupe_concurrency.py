"""Dedupe concurrency / batch seed."""

import asyncio

import pytest

from dedupe import Dedupe
from tests.test_smoke import make_item


@pytest.mark.asyncio
async def test_mark_posted_many_and_claim(tmp_path):
    dedupe = Dedupe(str(tmp_path / "dedupe.db"))
    await dedupe.init_db()
    items = [make_item(platform="vinted", item_id=str(i)) for i in range(50)]
    n = await dedupe.mark_posted_many(items)
    assert n == 50
    assert await dedupe.is_new(items[0]) is False
    assert await dedupe.try_claim(items[0]) is False
    fresh = make_item(platform="vinted", item_id="new-1")
    assert await dedupe.try_claim(fresh) is True


@pytest.mark.asyncio
async def test_concurrent_claims_no_lock_error(tmp_path):
    dedupe = Dedupe(str(tmp_path / "dedupe.db"))
    await dedupe.init_db()

    async def claim_batch(offset: int) -> None:
        items = [
            make_item(platform="vinted", item_id=f"{offset}-{i}") for i in range(40)
        ]
        await dedupe.mark_posted_many(items)
        for it in items[:5]:
            await dedupe.try_claim(it)

    await asyncio.gather(*[claim_batch(o) for o in range(8)])
