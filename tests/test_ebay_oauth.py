from types import SimpleNamespace

from cryptography.fernet import Fernet

from ebay_oauth import (
    STATE_TTL_SECONDS,
    build_authorize_url,
    effective_oauth_scope,
    oauth_config_problem,
    ru_name_problem,
    user_facing_oauth_error,
)


def _full_cfg(**overrides):
    base = dict(
        ebay_environment="production",
        ebay_client_id="cid",
        ebay_client_secret="sec",
        ebay_ru_name="Roma-App-PRD-xxx",
        ebay_oauth_scope="https://api.ebay.com/oauth/api_scope extra.scope",
        oauth_state_secret="s" * 16,
        oauth_callback_base_url="https://oauth.example",
        accounts_encryption_key=Fernet.generate_key().decode(),
    )
    base.update(overrides)
    return SimpleNamespace(**base)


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
    config = _full_cfg()
    url = build_authorize_url(42, config)
    assert "redirect_uri=Roma-App-PRD-xxx" in url
    assert "https://" not in url.split("redirect_uri=")[1].split("&")[0]
    assert "%20" in url
    assert "buy.order" not in url
    assert "auth.ebay.com" in url
    assert oauth_config_problem(config) is None


def test_oauth_config_requires_secret_and_encryption():
    assert oauth_config_problem(_full_cfg(ebay_client_secret="")) is not None
    assert oauth_config_problem(_full_cfg(accounts_encryption_key="")) is not None
    assert oauth_config_problem(_full_cfg(oauth_callback_base_url="")) is not None
    assert oauth_config_problem(_full_cfg(accounts_encryption_key="not-fernet")) is not None
    assert oauth_config_problem(_full_cfg()) is None


def test_user_facing_invalid_request():
    msg = user_facing_oauth_error(Exception("eBay OAuth HTTP 400: invalid_request"))
    assert "invalid_request" in msg.lower() or "RuName" in msg
    assert "EBAY_RU_NAME" not in msg


def test_oauth_origin_problem_when_port_closed():
    from ebay_oauth import oauth_origin_problem

    cfg = _full_cfg(oauth_callback_port=59998)
    msg = oauth_origin_problem(cfg)
    assert msg is not None
    assert "59998" in msg


def test_ebay_connect_problem_includes_origin():
    from ebay_oauth import ebay_connect_problem

    cfg = _full_cfg(oauth_callback_port=59997)
    msg = ebay_connect_problem(cfg)
    assert msg is not None
    assert "OAuth" in msg or "oauth" in msg.lower() or "8443" in msg or "59997" in msg


def test_state_ttl_at_least_15_min():
    assert STATE_TTL_SECONDS >= 15 * 60
