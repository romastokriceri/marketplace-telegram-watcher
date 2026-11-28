"""Monitor of BidSlammer snipes: results, reconcile, withdrawal when outbid."""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import snipe_status_monitor as monitor
import snipes_db
from snipe.bidslammer_adapter import SnipeResult, SnipeStatus

ITEM = "12345678901"


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "snipes.db")


@pytest.fixture
def config(db):
    return SimpleNamespace(
        ebay_sniper_provider="bidslammer_api",
        snipes_db_path=db,
        ebay_environment="production",
    )


@pytest.fixture
def app():
    return SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))


@pytest.fixture
def adapter(monkeypatch):
    """Fake provider: pending status, item live, remove succeeds."""
    fake = SimpleNamespace(
        check_status=lambda item_id: SnipeStatus(False, status="pending"),
        list_current=lambda: {ITEM: Decimal("10.00")},
        remove=lambda item_id: SnipeResult(True, status="scheduled"),
    )
    monkeypatch.setattr(monitor, "bidslammer_adapter", fake)
    monkeypatch.setattr(monitor, "_price_exceeds_max", AsyncMock(return_value=False))
    return fake


def _scheduled(db, max_bid="10.00", item=ITEM):
    snipe_id, existing = snipes_db.create_provider_pending(
        10, item, "Lot", Decimal(max_bid), 7000, "de", "bidslammer", db
    )
    assert existing is None, "lot already has an active snipe: use another item id"
    snipes_db.set_provider_result(snipe_id, "scheduled", "scheduled", "", "bidslammer", db)
    return snipe_id


def _row(db, snipe_id):
    return snipes_db.get_snipe(snipe_id, db)


# --- results from checkSnipeStatus ------------------------------------------

@pytest.mark.asyncio
async def test_won_is_recorded_and_notified(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.check_status = lambda i: SnipeStatus(True, won=True, status="won")
    await monitor._poll_once(app, config, {})
    assert _row(db, sid).status == "won"
    app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_definitive_loss_is_recorded(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.check_status = lambda i: SnipeStatus(
        True, won=False, status="ended", message="outbid", error_code="ProviderRejected"
    )
    await monitor._poll_once(app, config, {})
    row = _row(db, sid)
    assert row.status == "lost" and row.error_code == "ProviderRejected"


@pytest.mark.asyncio
async def test_cancel_during_check_is_not_overwritten(db, config, app, adapter):
    sid = _scheduled(db)

    def check(item_id):  # the user cancels while the monitor waits on the network
        snipes_db.cancel_provider_snipe(sid, 10, "bidslammer", db)
        return SnipeStatus(True, won=True, status="won")

    adapter.check_status = check
    await monitor._poll_once(app, config, {})
    assert _row(db, sid).status == "cancelled"
    app.bot.send_message.assert_not_awaited()


# --- reconcile --------------------------------------------------------------

@pytest.mark.asyncio
async def test_missing_row_becomes_error_only_after_two_cycles(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.list_current = lambda: {}
    misses = {}
    await monitor._poll_once(app, config, misses)
    assert _row(db, sid).status == "scheduled"
    await monitor._poll_once(app, config, misses)
    row = _row(db, sid)
    assert row.status == "error" and row.error_code == monitor.ERROR_MISSING
    app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_reappearing_row_resets_miss_counter(db, config, app, adapter):
    sid = _scheduled(db)
    misses = {}
    adapter.list_current = lambda: {}
    await monitor._poll_once(app, config, misses)
    adapter.list_current = lambda: {ITEM: Decimal("10.00")}
    await monitor._poll_once(app, config, misses)
    adapter.list_current = lambda: {}
    await monitor._poll_once(app, config, misses)
    assert _row(db, sid).status == "scheduled"


@pytest.mark.asyncio
async def test_unreadable_provider_list_changes_nothing(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.list_current = lambda: None
    misses = {}
    for _ in range(3):
        await monitor._poll_once(app, config, misses)
    assert _row(db, sid).status == "scheduled"
    app.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_network_error_on_status_is_not_a_loss(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.check_status = lambda i: SnipeStatus(False, status="pending", error_code="Network")
    await monitor._poll_once(app, config, {})
    assert _row(db, sid).status == "scheduled"


# --- withdrawal when the price passed our max bid ----------------------------

@pytest.mark.asyncio
async def test_outbid_snipe_is_removed_and_marked(db, config, app, adapter, monkeypatch):
    sid = _scheduled(db)
    monkeypatch.setattr(monitor, "_price_exceeds_max", AsyncMock(return_value=True))
    removed = []
    adapter.remove = lambda i: removed.append(i) or SnipeResult(True, status="scheduled")
    await monitor._poll_once(app, config, {})
    row = _row(db, sid)
    assert removed == [ITEM]
    assert row.status == "cancelled" and row.error_code == monitor.ERROR_OUTBID
    app.bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_remove_keeps_row_for_next_cycle(db, config, app, adapter, monkeypatch):
    sid = _scheduled(db)
    monkeypatch.setattr(monitor, "_price_exceeds_max", AsyncMock(return_value=True))
    adapter.remove = lambda i: SnipeResult(False, status="error", error_code="Network")
    await monitor._poll_once(app, config, {})
    assert _row(db, sid).status == "scheduled"
    app.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_price_within_max_does_not_touch_provider(db, config, app, adapter):
    sid = _scheduled(db)
    adapter.remove = lambda i: pytest.fail("remove must not be called")
    await monitor._poll_once(app, config, {})
    assert _row(db, sid).status == "scheduled"


# --- _price_exceeds_max itself ----------------------------------------------

def _item(**kw):
    base = dict(listing_status="Active", current_price=20.0, bid_count=3, minimum_to_bid=None)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def ebay(monkeypatch):
    """Fake eBay side: usable token, configurable GetItem answer."""
    import ebay_token
    import ebay_trading
    import snipe_handlers

    monkeypatch.setattr(
        snipe_handlers, "resolve_ebay_account_chat_id", lambda cid, cfg: (cid, "ok")
    )
    monkeypatch.setattr(ebay_token, "ensure_fresh_token", AsyncMock(return_value="tok"))
    answer = AsyncMock(return_value=_item())
    monkeypatch.setattr(ebay_trading, "get_item_status", answer)
    return answer


def _snipe(db, max_bid="10.00", item=ITEM):
    return _row(db, _scheduled(db, max_bid, item))


@pytest.mark.asyncio
async def test_minimum_above_max_means_exceeded(db, config, ebay):
    ebay.return_value = _item(minimum_to_bid=10.5)
    assert await _real_price_exceeds_max(config, _snipe(db, "10.00")) is True


@pytest.mark.asyncio
async def test_minimum_equal_to_max_is_still_in_the_race(db, config, ebay):
    ebay.return_value = _item(minimum_to_bid=10.0)
    assert await _real_price_exceeds_max(config, _snipe(db, "10.00")) is False


@pytest.mark.asyncio
async def test_fallback_uses_price_plus_increment(db, config, ebay):
    ebay.return_value = _item(current_price=10.0, bid_count=2)  # next step 10.50
    assert await _real_price_exceeds_max(config, _snipe(db, "10.20")) is True
    ebay.return_value = _item(current_price=10.0, bid_count=0)  # starting price
    # a lot can hold only one active snipe, so the second case uses another item
    assert await _real_price_exceeds_max(config, _snipe(db, "10.00", "22345678901")) is False


@pytest.mark.asyncio
async def test_inactive_listing_or_api_error_never_exceeds(db, config, ebay):
    snipe = _snipe(db, "10.00")
    ebay.return_value = _item(listing_status="Completed", minimum_to_bid=99.0)
    assert await _real_price_exceeds_max(config, snipe) is False
    ebay.side_effect = RuntimeError("boom")
    assert await _real_price_exceeds_max(config, snipe) is False


# monitor._price_exceeds_max is replaced by the ``adapter`` fixture in most tests;
# keep a handle on the real function for the tests above.
_real_price_exceeds_max = monitor._price_exceeds_max
