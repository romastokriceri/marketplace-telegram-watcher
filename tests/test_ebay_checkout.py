import asyncio
from types import SimpleNamespace

import ebay_buy_handlers
import mac_client
from base import Item
from checkout import ebay_selectors, mac_agent
from checkout.ebay_agent import ebay_pay
from telegram_poster import build_action_button


def test_ebay_selectors_and_url_helpers():
    assert ebay_selectors.normalize_ebay_host("www.ebay.de") == "ebay.de"
    assert ebay_selectors.normalize_ebay_host("vinted.de") is None
    assert ebay_selectors.host_from_ebay_item_url("https://www.ebay.de/itm/123456789012") == "ebay.de"
    assert ebay_selectors.host_from_ebay_item_url("https://www.ebay.de/sch/i.html") is None
    assert ebay_selectors.market_to_ebay_host("uk") == "ebay.co.uk"


def test_mac_agent_accepts_ebay_profile_key():
    assert mac_agent.profile_key("c100", "ebay") == "c100-ebay"
    assert mac_agent.profile_name("c100", "ebay") == "acct-c100-ebay"
    assert mac_agent.profile_key("c100", "ebay.de") == "c100-ebay.de"
    assert mac_agent.profile_name("c100", "ebay.co.uk") == "acct-c100-ebay.co.uk"


def test_build_action_button_for_fixed_price_ebay(monkeypatch):
    item = Item(
        platform="ebay",
        item_id="v1|267790049515|0",
        title="Item",
        price=25.0,
        currency="EUR",
        url="https://www.ebay.de/itm/267790049515",
        image_url="",
        listing_type="FIXED_PRICE",
    )
    monkeypatch.delenv("CHECKOUT_MODE", raising=False)
    assert build_action_button(item, enabled=True) is None

    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    btn = build_action_button(item, enabled=True)
    assert btn is not None
    assert btn.text == "🛒 Придбати (агент)"
    assert btn.callback_data == "ebay:buy:267790049515:de"


def test_ebay_buy_handlers_registration_gate(monkeypatch):
    class FakeApp:
        def __init__(self, enabled):
            self.bot_data = {"config": SimpleNamespace(enable_buy_button=enabled)}
            self.handlers = []

        def add_handler(self, h):
            self.handlers.append(h)

    monkeypatch.delenv("CHECKOUT_MODE", raising=False)
    app = FakeApp(True)
    ebay_buy_handlers.register(app)
    assert app.handlers == []

    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    app2 = FakeApp(True)
    ebay_buy_handlers.register(app2)
    assert len(app2.handlers) == 4


def test_mac_client_ebay_validation(monkeypatch):
    res = mac_client.ebay_prepare("req-12345678", "https://www.ebay.de/itm/123456789012", "c10", "vinted.de")
    assert not res["ok"] and res["code"] == "bad_request"


def test_ebay_pay_respects_allow_pay_and_dry(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "0")
    req = mac_agent.PayRequest(expected_total_cents=2500, currency="EUR")
    res = asyncio.run(ebay_pay(mac_agent.agent, "chk-1", req))
    assert not res.ok and res.code == "pay_disabled"


def test_ebay_prepare_rejects_non_item_url():
    from checkout.ebay_agent import ebay_prepare

    req = mac_agent.PrepareRequest(
        request_id="req-12345678",
        item_url="https://www.ebay.de/sch/i.html",
        account_id="c100",
        domain="ebay.de",
    )
    res = asyncio.run(ebay_prepare(mac_agent.agent, req))
    assert not res.ok and res.code == "invalid_item_url"


def test_ebay_agent_connect_web_page(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    import snipe_connect

    monkeypatch.setenv("ACCOUNTS_DB_PATH", str(tmp_path / "init_acc.db"))
    import oauth_server

    cfg = SimpleNamespace(
        oauth_state_secret="sec-123",
        oauth_callback_base_url="https://bot.example.com",
        accounts_encryption_key=Fernet.generate_key().decode(),
        accounts_db_path=str(tmp_path / "acc.db"),
        ebay_client_id="",
        ebay_client_secret="",
        ebay_ru_name="",
        ebay_oauth_scope="https://api.ebay.com/oauth/api_scope",
        ebay_environment="production",
    )
    monkeypatch.setattr(oauth_server, "config", cfg)

    async def fake_summary(cid):
        return True, "roman_ebay", None

    monkeypatch.setattr(oauth_server, "_load_ebay_profile_summary", fake_summary)
    tok = snipe_connect.mint_token(555, cfg.oauth_state_secret)
    resp = asyncio.run(oauth_server.ebay_agent_connect_page(token=tok, domain="ebay.de"))
    assert resp.status_code == 200
    body = resp.body.decode("utf-8")
    assert "roman_ebay" in body
    assert "/ebay/agent/login" in body
    assert "/ebay/agent/check" in body
