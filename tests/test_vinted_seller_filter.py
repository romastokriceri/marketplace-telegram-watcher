"""VINTED_SKIP_ZERO_FEEDBACK: skip only when feedback_count is present and <=0."""

from __future__ import annotations

from base import Item
from scheduler import Scheduler


def _item(**meta) -> Item:
    return Item(
        platform="vinted",
        item_id="1",
        title="t",
        price=1.0,
        currency="EUR",
        url="https://www.vinted.de/items/1",
        image_url="",
        seller_meta=dict(meta),
    )


def test_skip_zero_feedback_when_present(monkeypatch):
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_vinted_seller(_item(feedback_count=0)) is True
    assert s._should_skip_vinted_seller(_item(feedback_count=3)) is False


def test_missing_feedback_still_posts(monkeypatch):
    monkeypatch.delenv("VINTED_SKIP_ZERO_FEEDBACK", raising=False)
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_vinted_seller(_item()) is False
    assert s._should_skip_vinted_seller(_item(login="x")) is False


def test_can_disable(monkeypatch):
    monkeypatch.setenv("VINTED_SKIP_ZERO_FEEDBACK", "0")
    s = Scheduler.__new__(Scheduler)
    assert s._should_skip_vinted_seller(_item(feedback_count=0)) is False
