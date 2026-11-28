from base import Item
from telegram_poster import (
    build_action_button,
    build_ebay_buy_url,
    build_keyboard,
    build_kleinanzeigen_contact_url,
    build_vinted_buy_url,
)


def _item(**kwargs) -> Item:
    base = dict(
        platform="ebay",
        item_id="123456789012",
        title="t",
        price=10.0,
        currency="EUR",
        url="https://www.ebay.de/itm/123456789012",
        image_url="",
        listing_type="FIXED_PRICE",
    )
    base.update(kwargs)
    return Item(**base)


def test_vinted_buy_url_is_available_for_explicit_listing_link(monkeypatch):
    # The low-level URL builder remains useful for the separate "Open item"
    # button, while the actual Buy action uses checkout-prep by default.
    item = _item(
        platform="vinted",
        item_id="99",
        url="https://www.vinted.de/items/99",
    )
    assert build_vinted_buy_url(item) == "https://www.vinted.de/items/99"
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "0")
    btn = build_action_button(item, enabled=True)
    assert btn is not None
    assert "Придбати зараз" in btn.text


def test_vinted_checkout_prep_never_falls_back_to_listing_buy_url(monkeypatch):
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "1")
    item = _item(
        platform="vinted",
        item_id="99",
        url="https://www.vinted.de/items/99",
    )
    btn = build_action_button(item, enabled=True)
    assert btn is None


def test_ebay_buy_url_listing_not_xo():
    """xo deep-link ламається («Something went wrong») — ведемо на лот."""
    item = _item()
    url = build_ebay_buy_url(item)
    assert url == "https://www.ebay.de/itm/123456789012"
    assert "xo?" not in url
    assert "pay.ebay" not in url


def test_auction_caption_has_min_bid_and_suggestions():
    from telegram_poster import build_caption

    item = _item(
        listing_type="AUCTION",
        price=10.0,
        currency="USD",
        url="https://www.ebay.com/itm/123456789012",
        bid_count=3,
        minimum_to_bid=11.0,
        buy_it_now_price=50.0,
        auction_end_ts=1_800_000_000.0,
    )
    cap = build_caption(item, tag="млп")
    assert "Мін. наступна ставка" in cap
    assert "Buy It Now" in cap
    assert "Пропозиції макс.ліміту" not in cap
    assert "/snipe" not in cap
    assert "Поточна ставка" in cap


def test_suggest_auction_max_bids():
    from ebay_parser import suggest_auction_max_bids

    sug = suggest_auction_max_bids(current_price=10.0, minimum_to_bid=11.0)
    assert sug
    assert sug[0] >= 11.0


def test_ebay_buy_url_hidden_for_auction():
    item = _item(listing_type="AUCTION")
    assert build_ebay_buy_url(item) is None
    btn = build_action_button(item, enabled=True)
    assert btn is None


def test_kleinanzeigen_contact_not_buy():
    item = _item(
        platform="kleinanzeigen",
        item_id="1",
        url="https://www.kleinanzeigen.de/s-anzeige/test/1",
    )
    assert build_kleinanzeigen_contact_url(item) == item.url
    btn = build_action_button(item, enabled=True)
    assert btn is not None
    assert "Написати продавцю" in btn.text
    assert "Придбати" not in btn.text


def test_keyboard_adds_action_row_without_removing_open(monkeypatch):
    monkeypatch.setenv("ENABLE_BUY_BUTTON", "1")
    monkeypatch.setenv("ENABLE_PURCHASE_CONFIRM", "1")
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "0")
    item = _item(platform="vinted", url="https://www.vinted.de/items/1", item_id="1")
    kb = build_keyboard(item, intent_id=7, enable_buy_button=True)
    assert kb is not None
    assert len(kb.inline_keyboard) == 2
    assert kb.inline_keyboard[0][0].text == "Open item"
    assert "Придбати зараз" in kb.inline_keyboard[1][0].text
    assert all(
        btn.callback_data != "buy:ask:7"
        for row in kb.inline_keyboard
        for btn in row
    )


def test_vinted_checkout_prep_button(monkeypatch):
    monkeypatch.setenv("ENABLE_BUY_BUTTON", "1")
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "1")
    monkeypatch.setenv("ENABLE_PURCHASE_CONFIRM", "0")
    item = _item(platform="vinted", url="https://www.vinted.de/items/1", item_id="1")
    kb = build_keyboard(item, intent_id=7, enable_buy_button=True)
    assert kb is not None
    assert len(kb.inline_keyboard) == 2
    assert kb.inline_keyboard[0][0].text == "Open item"
    assert kb.inline_keyboard[1][0].callback_data == "buy:prep:7"
    assert "Придбати" in kb.inline_keyboard[1][0].text


def test_purchase_confirm_off_hides_buy_confirm(monkeypatch):
    monkeypatch.setenv("ENABLE_BUY_BUTTON", "1")
    monkeypatch.setenv("ENABLE_PURCHASE_CONFIRM", "0")
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "0")
    item = _item(platform="vinted", url="https://www.vinted.de/items/1", item_id="1")
    kb = build_keyboard(item, intent_id=7, enable_buy_button=True)
    assert kb is not None
    assert len(kb.inline_keyboard) == 2
    assert all(btn.callback_data != "buy:ask:7" for row in kb.inline_keyboard for btn in row)


def test_enable_buy_button_false_skips_action():
    item = _item(platform="vinted", url="https://www.vinted.de/items/1", item_id="1")
    kb = build_keyboard(item, enable_buy_button=False)
    assert kb is not None
    assert len(kb.inline_keyboard) == 1
    assert kb.inline_keyboard[0][0].text == "Open item"


def test_ebay_auction_keyboard_and_caption(monkeypatch):
    monkeypatch.setenv("ENABLE_BUY_BUTTON", "1")
    monkeypatch.setenv("VINTED_CHECKOUT_PREP", "0")
    item = _item(
        listing_type="AUCTION",
        url="https://www.ebay.de/itm/123456789012",
    )
    from telegram_poster import build_caption

    caption = build_caption(item)
    assert "AUCTION" in caption
    assert "/snipe" not in caption
    kb = build_keyboard(item, enable_buy_button=True)
    assert kb is not None
    texts = [btn.text for row in kb.inline_keyboard for btn in row]
    assert "Open auction" in texts
    assert all("ставку" not in t.lower() and "снайп" not in t.lower() for t in texts)
    assert all("Придбати" not in t for t in texts)


def test_caption_includes_listed_ago():
    import time

    from telegram_poster import build_caption, format_listed_ago

    assert format_listed_ago(None) is None
    assert format_listed_ago(time.time() - 45, now=time.time()) == "Виставлено: 45 с тому"
    assert format_listed_ago(time.time() - 180, now=time.time()) == "Виставлено: 3 хв тому"
    assert "год" in (format_listed_ago(time.time() - 3700, now=time.time()) or "")

    item = _item(
        platform="vinted",
        item_id="99",
        url="https://www.vinted.de/items/99",
        published_at_ts=time.time() - 120,
    )
    caption = build_caption(item)
    assert "Виставлено:" in caption
    assert "хв тому" in caption


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _no_sniper_provider(monkeypatch):
    """Тести кнопок не залежать від sniper provider зі справжнього .env."""
    monkeypatch.delenv("EBAY_SNIPER_PROVIDER", raising=False)
