"""adapter.edit(): never leave the user without knowing what is live at BidSlammer."""
from decimal import Decimal

import pytest

from snipe import bidslammer_adapter as adapter

ITEM = "12345678901"
OLD, NEW = Decimal("10.00"), Decimal("15.00")


class FakeBidSlammer:
    """In-memory provider; replaces ``adapter._call`` (no network, no key)."""

    def __init__(self, live=OLD):
        self.items = {ITEM: live} if live is not None else {}
        self.calls = []
        self.reject_bids = set()       # bids addBid refuses
        self.fail_delete = False       # deleteBid is refused
        self.list_unavailable = False  # getUserItems raises ConnectionError
        self.add_times_out_but_works = False

    def __call__(self, method, **params):
        self.calls.append(method)
        ok = {"status": "OK", "_http_status": 200}
        refused = {"status": "ERROR", "message": "refused", "_http_status": 200}
        if method == "deleteBid":
            if self.fail_delete:
                return refused
            self.items.pop(params["item_no"], None)
            return ok
        if method == "addBid":
            bid = Decimal(params["bid"])
            if self.add_times_out_but_works:
                self.items[params["item_no"]] = bid
                raise ConnectionError("BidSlammer timed out")
            if bid in self.reject_bids:
                return refused
            self.items[params["item_no"]] = bid
            return ok
        if method == "getUserItems":
            if self.list_unavailable:
                raise ConnectionError("BidSlammer network error")
            rows = [{"item_no": k, "bid": str(v)} for k, v in self.items.items()]
            return {"items": rows if params["offset"] == 0 else [], "_http_status": 200}
        raise AssertionError(method)


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("EBAY_SNIPER_MAX_BID_LIMIT", "100")
    server = FakeBidSlammer()
    monkeypatch.setattr(adapter, "_call", server)
    return server


def test_successful_edit_replaces_the_bid(fake):
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert result.ok and result.state == adapter.EDIT_UPDATED
    assert fake.items == {ITEM: NEW}


def test_invalid_new_bid_is_rejected_before_anything_is_deleted(fake):
    with pytest.raises(ValueError):
        adapter.edit(ITEM, Decimal("1000"), 7, OLD)
    assert fake.calls == [] and fake.items == {ITEM: OLD}


def test_refused_delete_with_old_bid_still_live_is_unchanged(fake):
    fake.fail_delete = True
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert not result.ok and result.state == adapter.EDIT_UNCHANGED
    assert fake.items == {ITEM: OLD}


def test_refused_new_bid_puts_the_old_one_back(fake):
    fake.reject_bids = {NEW}
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert not result.ok and result.state == adapter.EDIT_RESTORED
    assert fake.items == {ITEM: OLD}


def test_failed_rollback_is_reported_as_lost(fake):
    fake.reject_bids = {NEW, OLD}
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert not result.ok and result.state == adapter.EDIT_LOST
    assert fake.items == {}


def test_unreadable_list_after_failed_add_does_not_guess_or_roll_back(fake):
    fake.reject_bids = {NEW}
    fake.list_unavailable = True
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert result.state == adapter.EDIT_UNKNOWN
    assert fake.calls.count("addBid") == 1  # no blind second addBid


def test_timeout_that_actually_succeeded_counts_as_updated(fake):
    fake.add_times_out_but_works = True
    result = adapter.edit(ITEM, NEW, 7, OLD)
    assert result.ok and result.state == adapter.EDIT_UPDATED
    assert fake.calls.count("addBid") == 1
