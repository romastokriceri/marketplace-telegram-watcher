from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import snipes_db
import snipe_handlers


def test_provider_duplicate_item_is_not_inserted_twice(tmp_path):
    db = str(tmp_path / "snipes.db")
    first, existing = snipes_db.create_provider_pending(
        10, "12345678901", "lot", Decimal("12.00"), 7000, "de", "bidslammer", db
    )
    assert first is not None and existing is None
    second, existing = snipes_db.create_provider_pending(
        10, "12345678901", "lot", Decimal("15.00"), 7000, "de", "bidslammer", db
    )
    assert second is None and existing is not None and existing.id == first
    assert len(snipes_db.get_provider_snipes_for_owner(10, "bidslammer", db)) == 1


@pytest.mark.asyncio
async def test_over_limit_amount_does_not_call_adapter(monkeypatch):
    adapter_add = AsyncMock()
    monkeypatch.setattr("snipe.bidslammer_adapter.add", adapter_add)
    user = SimpleNamespace(chat_id=10)
    monkeypatch.setattr(snipe_handlers, "_require_access", AsyncMock(return_value=user))
    message = SimpleNamespace(text="51", reply_text=AsyncMock())
    config = SimpleNamespace(ebay_sniper_max_bid_limit=Decimal("50"))
    context = SimpleNamespace(
        user_data={"awaiting_snipe": {"item_id": "12345678901", "attempts": 0}},
        application=SimpleNamespace(bot_data={"config": config}),
    )
    update = SimpleNamespace(effective_message=message, effective_user=user)
    await snipe_handlers.snipe_amount_reply(update, context)
    adapter_add.assert_not_awaited()
    message.reply_text.assert_awaited()


@pytest.mark.asyncio
async def test_confirmation_records_scheduled_provider_snipe(tmp_path, monkeypatch):
    from snipe.bidslammer_adapter import SnipeResult

    db = str(tmp_path / "snipes.db")
    add = __import__("unittest.mock", fromlist=["Mock"]).Mock(
        return_value=SnipeResult(True, "active")
    )
    monkeypatch.setattr("snipe.bidslammer_adapter.add", add)
    user = SimpleNamespace(chat_id=10)
    monkeypatch.setattr(snipe_handlers, "_require_access", AsyncMock(return_value=user))
    message = SimpleNamespace(reply_text=AsyncMock())
    query = SimpleNamespace(
        data="snipe:confirm:yes", answer=AsyncMock(), message=message
    )
    config = SimpleNamespace(
        snipes_db_path=db,
        snipe_default_fire_offset_ms=7000,
    )
    context = SimpleNamespace(
        user_data={
            snipe_handlers.AWAITING_SNIPE_KEY: {
                "item_id": "12345678901", "title": "Lot", "marketplace": "de",
                "owner_chat_id": 10, "max_bid": Decimal("12.50"),
            }
        },
        application=SimpleNamespace(bot_data={"config": config}),
    )
    await snipe_handlers.snipe_confirm_callback(
        SimpleNamespace(callback_query=query, effective_user=user), context
    )
    add.assert_called_once_with("12345678901", Decimal("12.50"), 7)
    rows = snipes_db.get_provider_snipes_for_owner(10, "bidslammer", db)
    assert len(rows) == 1 and rows[0].status == "scheduled"
    assert rows[0].provider_status == "active"
