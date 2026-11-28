"""Крок 3, ризики: рядки StalePending показуються і звіряються з провайдером.

Без мережі: фейковий Application (лише bot.send_message) і готовий словник
``live`` замість list_current.
"""
import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

import snipes_db
import snipe_status_monitor as monitor

ITEM = "123456789012"
BID = Decimal("12.50")


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, parse_mode=None):
        self.sent.append((chat_id, text))


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "snipes.db")
    snipes_db.init_db(path)
    return path


@pytest.fixture
def app():
    return SimpleNamespace(bot=FakeBot())


def _config(db_path):
    return SimpleNamespace(snipes_db_path=db_path)


def _stale_row(db_path, item=ITEM, owner=42, bid=BID):
    """A row that a crash left as pending and fail_pending turned into error."""
    snipe_id, existing = snipes_db.create_provider_pending(
        owner, item, "Lot", bid, 7000, "de", "bidslammer", db_path,
    )
    assert existing is None
    snipes_db.fail_pending("bidslammer", db_path)
    return snipe_id


def _recover(app, db_path, live):
    stale = snipes_db.get_stale_provider_snipes("bidslammer", None, db_path)
    asyncio.run(monitor._recover_stale(app, _config(db_path), stale, live))


def test_get_stale_filters_by_owner_and_provider(db):
    mine = _stale_row(db, owner=42)
    _stale_row(db, item="223456789012", owner=7)
    other, _ = snipes_db.create_provider_pending(
        42, "323456789012", "x", BID, 7000, "de", "gixen", db,
    )
    snipes_db.fail_pending("gixen", db)

    rows = snipes_db.get_stale_provider_snipes("bidslammer", 42, db)
    assert [r.id for r in rows] == [mine]
    assert other not in [r.id for r in rows]
    assert len(snipes_db.get_stale_provider_snipes("bidslammer", None, db)) == 2


def test_live_with_same_bid_is_recovered_to_scheduled(app, db):
    snipe_id = _stale_row(db)
    _recover(app, db, {ITEM: BID})

    row = snipes_db.get_snipe(snipe_id, db)
    assert row.status == "scheduled"
    assert row.provider_status == "recovered"
    assert row.error_code == ""
    assert len(app.bot.sent) == 1


def test_absent_from_provider_becomes_stale_not_live(app, db):
    snipe_id = _stale_row(db)
    _recover(app, db, {})

    row = snipes_db.get_snipe(snipe_id, db)
    assert row.status == "error"
    assert row.error_code == "StaleNotLive"
    assert snipes_db.get_stale_provider_snipes("bidslammer", None, db) == []
    assert len(app.bot.sent) == 1


def test_live_with_different_bid_is_left_untouched(app, db):
    snipe_id = _stale_row(db)
    _recover(app, db, {ITEM: Decimal("99.00")})

    row = snipes_db.get_snipe(snipe_id, db)
    assert row.status == "error"
    assert row.error_code == "StalePending"
    assert app.bot.sent == []


def test_newer_active_row_blocks_recovery(app, db):
    snipe_id = _stale_row(db)
    new_id, existing = snipes_db.create_provider_pending(
        42, ITEM, "Lot", BID, 7000, "de", "bidslammer", db,
    )
    assert existing is None and new_id != snipe_id

    _recover(app, db, {ITEM: BID})

    assert snipes_db.get_snipe(snipe_id, db).status == "error"
    assert app.bot.sent == []


def test_poll_with_unreadable_provider_list_changes_nothing(monkeypatch, app, db):
    snipe_id = _stale_row(db)
    monkeypatch.setattr(monitor.bidslammer_adapter, "list_current", lambda: None)
    config = SimpleNamespace(
        snipes_db_path=db, ebay_sniper_provider="bidslammer_api",
    )

    asyncio.run(monitor._poll_once(app, config, {}))

    row = snipes_db.get_snipe(snipe_id, db)
    assert row.status == "error"
    assert row.error_code == "StalePending"
    assert app.bot.sent == []


def test_poll_recovers_stale_row_end_to_end(monkeypatch, app, db):
    snipe_id = _stale_row(db)
    monkeypatch.setattr(
        monitor.bidslammer_adapter, "list_current", lambda: {ITEM: BID}
    )
    # The recovered row must not be re-checked in the same cycle.
    monkeypatch.setattr(
        monitor.bidslammer_adapter, "check_status",
        lambda item: pytest.fail("check_status must not run for stale rows"),
    )
    config = SimpleNamespace(
        snipes_db_path=db, ebay_sniper_provider="bidslammer_api",
    )

    asyncio.run(monitor._poll_once(app, config, {}))

    assert snipes_db.get_snipe(snipe_id, db).status == "scheduled"
