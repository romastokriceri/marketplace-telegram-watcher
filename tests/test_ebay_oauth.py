from types import SimpleNamespace

from ebay_oauth import (
    build_authorize_url,
    effective_oauth_scope,
    oauth_config_problem,
    ru_name_problem,
)


def test_effective_scope_drops_buy_order(monkeypatch):
    monkeypatch.delenv("EBAY_OAUTH_ALLOW_BUY_ORDER", raising=False)
    raw = (
        "https://api.ebay.com/oauth/api_scope "
        "https://api.ebay.com/oauth/api_scope/buy.order"
    )
    assert effective_oauth_scope(raw) == "https://api.ebay.com/oauth/api_scope"


def test_effective_scope_keeps_buy_order_when_allowed(monkeypatch):
    monkeypatch.setenv("EBAY_OAUTH_ALLOW_BUY_ORDER", "1")
    raw = (
        "https://api.ebay.com/oauth/api_scope "
        "https://api.ebay.com/oauth/api_scope/buy.order"
    )
    assert "buy.order" in effective_oauth_scope(raw)


def test_ru_name_rejects_callback_url():
    assert ru_name_problem("https://bot.example/ebay/callback") is not None
    assert ru_name_problem("YourApp-PRD-abc-123") is None
    assert ru_name_problem("") is not None


def test_authorize_url_encodes_spaces_as_percent20(monkeypatch):
    monkeypatch.delenv("EBAY_OAUTH_ALLOW_BUY_ORDER", raising=False)
    config = SimpleNamespace(
        ebay_environment="production",
        ebay_client_id="cid",
        ebay_ru_name="Roma-App-PRD-xxx",
        ebay_oauth_scope="https://api.ebay.com/oauth/api_scope extra.scope",
        oauth_state_secret="s" * 16,
    )
    url = build_authorize_url(42, config)
    assert "redirect_uri=Roma-App-PRD-xxx" in url
    assert "https://" not in url.split("redirect_uri=")[1].split("&")[0]
    assert "%20" in url
    assert "buy.order" not in url
    assert "auth.ebay.com" in url
    assert oauth_config_problem(config) is None
