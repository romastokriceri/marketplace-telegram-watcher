from decimal import Decimal

import pytest

import snipes_db
import snipe_handlers
from snipe import bidslammer_adapter as adapter

ITEM = "123456789012"
BID = Decimal("12.50")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "snipes.db")
    snipes_db.init_db(path)
    return path


def _pending(db_path):
    snipe_id, existing = snipes_db.create_provider_pending(
        42, ITEM, "Lot", BID, 7000, "de", "bidslammer", db_path,
    )
    assert existing is None
    return snipe_id


def _row(db_path, snipe_id):
    return snipes_db.get_snipe(snipe_id, db_path)


def test_ok_result_marks_scheduled(monkeypatch, db):
    snipe_id = _pending(db)
    monkeypatch.setattr(
        adapter, "add", lambda *a: adapter.SnipeResult(True, "scheduled", None, "")
    )
    assert snipe_handlers._add_and_record(snipe_id, ITEM, BID, 7, db).ok
    assert _row(db, snipe_id).status == "scheduled"


def test_rejected_result_marks_error_with_code(monkeypatch, db):
    snipe_id = _pending(db)
    monkeypatch.setattr(
        adapter, "add",
        lambda *a: adapter.SnipeResult(False, "error", "BidTooLow", "low"),
    )
    assert not snipe_handlers._add_and_record(snipe_id, ITEM, BID, 7, db).ok
    row = _row(db, snipe_id)
    assert row.status == "error"
    assert row.error_code == "BidTooLow"


@pytest.mark.parametrize("exc", [
    RuntimeError("boom"),
    ValueError("max_bid outside configured limit"),
    TypeError("unexpected"),
])
def test_exception_in_add_does_not_leave_pending(monkeypatch, db, exc):
    snipe_id = _pending(db)

    def boom(*_args):
        raise exc

    monkeypatch.setattr(adapter, "add", boom)
    assert not snipe_handlers._add_and_record(snipe_id, ITEM, BID, 7, db).ok
    assert _row(db, snipe_id).status == "error"
    assert snipes_db.get_active_provider_snipe(ITEM, "bidslammer", db) is None


def test_exception_log_does_not_contain_message(monkeypatch, db, caplog):
    snipe_id = _pending(db)

    def boom(*_args):
        raise RuntimeError("https://api.bidslammer.com/addBid?key=SECRET-VALUE-123")

    monkeypatch.setattr(adapter, "add", boom)
    with caplog.at_level("DEBUG"):
        snipe_handlers._add_and_record(snipe_id, ITEM, BID, 7, db)
    assert "SECRET-VALUE-123" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_cancel_during_add_is_not_overwritten(monkeypatch, db):
    snipe_id = _pending(db)

    def add_then_user_cancels(*_args):
        snipes_db.set_provider_result(snipe_id, "cancelled", "", "", "bidslammer", db)
        return adapter.SnipeResult(True, "scheduled", None, "")

    monkeypatch.setattr(adapter, "add", add_then_user_cancels)
    snipe_handlers._add_and_record(snipe_id, ITEM, BID, 7, db)
    assert _row(db, snipe_id).status == "cancelled"


def test_fail_pending_marks_only_pending_of_provider(db):
    pending_id = _pending(db)
    scheduled_id, _ = snipes_db.create_provider_pending(
        42, "223456789012", "Other", BID, 7000, "de", "bidslammer", db,
    )
    snipes_db.set_provider_result(scheduled_id, "scheduled", "scheduled", "", "bidslammer", db)
    other_id, _ = snipes_db.create_provider_pending(
        42, "323456789012", "Gixen-era", BID, 7000, "de", "gixen", db,
    )

    assert snipes_db.fail_pending("bidslammer", db) == 1
    row = _row(db, pending_id)
    assert row.status == "error"
    assert row.error_code == "StalePending"
    assert _row(db, scheduled_id).status == "scheduled"
    assert _row(db, other_id).status == "pending"


def test_fail_pending_frees_lot_for_new_snipe(db):
    _pending(db)
    snipes_db.fail_pending("bidslammer", db)
    new_id, existing = snipes_db.create_provider_pending(
        42, ITEM, "Lot", BID, 7000, "de", "bidslammer", db,
    )
    assert existing is None and new_id is not None


def test_fail_pending_is_noop_when_nothing_pending(db):
    assert snipes_db.fail_pending("bidslammer", db) == 0
