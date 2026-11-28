"""eBay Browse itemId parsing remains compatible after snipe UI removal."""

from __future__ import annotations

from ebay_parser import normalize_ebay_item_id
from snipe_handlers import SNIPE_ASK_RE, parse_ebay_item_id
from telegram_poster import build_action_button, build_caption
from base import Item


def test_normalize_browse_item_id():
    assert normalize_ebay_item_id("v1|267790049515|0") == "267790049515"
    assert normalize_ebay_item_id("267790049515") == "267790049515"
    assert normalize_ebay_item_id("https://www.ebay.com/itm/267790049515") == "267790049515"
    assert normalize_ebay_item_id("") is None
    assert normalize_ebay_item_id("v1|bad|0") is None


def test_parse_ebay_item_id_accepts_browse_format():
    assert parse_ebay_item_id("v1|267790049515|0") == "267790049515"
    assert parse_ebay_item_id("https://www.ebay.de/itm/123456789012") == "123456789012"


def test_snipe_ask_regex_accepts_legacy_and_browse():
    m = SNIPE_ASK_RE.match("snipe:ask:267790049515:us")
    assert m and m.group(1) == "267790049515" and m.group(2) == "us"
    m2 = SNIPE_ASK_RE.match("snipe:ask:v1|267790049515|0:us")
    assert m2 and m2.group(1) == "v1|267790049515|0"
    assert SNIPE_ASK_RE.match("snipe:ask:v1|267790049515|0:us")  # not «Невідома»


def test_auction_button_requires_bidslammer_provider(monkeypatch):
    item = Item(
        platform="ebay",
        item_id="v1|267790049515|0",
        title="MLP",
        price=165.0,
        currency="USD",
        url="https://www.ebay.com/itm/267790049515",
        image_url="",
        listing_type="AUCTION",
    )
    monkeypatch.delenv("EBAY_SNIPER_PROVIDER", raising=False)
    btn = build_action_button(item, enabled=True)
    assert btn is None
    monkeypatch.setenv("EBAY_SNIPER_PROVIDER", "bidslammer_api")
    btn = build_action_button(item, enabled=True)
    assert btn is not None and btn.text == "🎯 Снайпити"
    assert btn.callback_data.startswith("snipe:ask:")
    assert build_action_button(item, enabled=False) is None


def test_snipe_handlers_not_registered_without_feature_gate():
    from types import SimpleNamespace
    from snipe_handlers import register

    class App:
        def __init__(self, mode, enabled):
            self.bot_data = {"config": SimpleNamespace(
                ebay_sniper_provider=mode,
                enable_buy_button=enabled,
                snipes_db_path=":memory:",
            )}
            self.handlers = []

        def add_handler(self, handler, **kwargs):
            self.handlers.append(handler)

    for app in (App("", True), App("bidslammer_api", False)):
        register(app)
        assert app.handlers == []


def test_resolve_ebay_account_prefers_owner_over_group_id(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    from types import SimpleNamespace

    import accounts_db
    from snipe_handlers import resolve_ebay_account_chat_id

    key = Fernet.generate_key().decode()
    db = str(tmp_path / "acc.db")
    accounts_db.init_db(db)
    owner = 111
    group = -100999
    accounts_db.save_account(
        chat_id=owner,
        platform="ebay",
        access_token="tok",
        refresh_token="ref",
        expires_at=9e12,
        encryption_key=key,
        db_path=db,
    )
    cfg = SimpleNamespace(
        accounts_db_path=db,
        accounts_encryption_key=key,
        owner_chat_id=owner,
        owner_client_chat_id=None,
    )
    # Клік «від групи» не має eBay — беремо OWNER
    cid, status = resolve_ebay_account_chat_id(group, cfg)
    assert status == "ok"
    assert cid == owner
    # Сама власниця
    cid2, status2 = resolve_ebay_account_chat_id(owner, cfg)
    assert status2 == "ok" and cid2 == owner


def test_auction_caption_does_not_expose_snipe():
    item = Item(
        platform="ebay",
        item_id="v1|267790049515|0",
        title="MLP",
        price=165.0,
        currency="USD",
        url="https://www.ebay.com/itm/267790049515",
        image_url="",
        listing_type="AUCTION",
    )
    cap = build_caption(item, tag="млп")
    assert "/snipe" not in cap
    assert "v1|" not in cap
