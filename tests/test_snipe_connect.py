import asyncio
import time
import urllib.parse
from decimal import Decimal
from types import SimpleNamespace

import httpx
from cryptography.fernet import Fernet

import accounts_db
import snipe_connect
from snipe import bidslammer_adapter as adapter


def _make_config(tmp_path, **overrides):
    key = Fernet.generate_key().decode()
    db_path = str(tmp_path / "accounts.db")
    accounts_db.init_db(db_path)
    defaults = dict(
        oauth_state_secret="test-secret-123",
        oauth_callback_base_url="https://bot.example.com",
        accounts_encryption_key=key,
        accounts_db_path=db_path,
        ebay_client_id="cid",
        ebay_client_secret="csec",
        ebay_ru_name="MyApp-PRD-123",
        ebay_oauth_scope="https://api.ebay.com/oauth/api_scope",
        ebay_environment="production",
        owner_chat_id=100,
        owner_client_chat_id=200,
        bidslammer_api_key="global-fallback-key",
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_build_snipe_connect_url_and_verify(tmp_path):
    cfg = _make_config(tmp_path)
    url = snipe_connect.build_snipe_connect_url(200, cfg)
    assert url.startswith("https://bot.example.com/snipe/connect?token=")
    token = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["token"][0]
    assert snipe_connect.verify_token(token, cfg.oauth_state_secret) == 200


def test_resolve_user_bidslammer_key_priority(tmp_path):
    cfg = _make_config(tmp_path)
    # Without DB entries -> resolve_user returns None, resolve returns global fallback
    assert snipe_connect.resolve_user_bidslammer_api_key(200, cfg) is None
    assert snipe_connect.resolve_bidslammer_api_key(200, cfg) == "global-fallback-key"

    # Save owner key and client key
    accounts_db.save_account(100, "bidslammer", "owner-key", None, 0.0, cfg.accounts_encryption_key, cfg.accounts_db_path)
    accounts_db.save_account(200, "bidslammer", "client-key", None, 0.0, cfg.accounts_encryption_key, cfg.accounts_db_path)

    assert snipe_connect.resolve_user_bidslammer_api_key(200, cfg) == "client-key"
    assert snipe_connect.resolve_user_bidslammer_api_key(999, cfg) == "owner-key"


def test_adapter_uses_explicit_api_key(monkeypatch):
    seen_keys = []

    def fake_get(url, params=None, timeout=None):
        seen_keys.append(params.get("key"))
        return httpx.Response(200, json={"status": "OK"})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "env-key")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)

    res = adapter.add("123456789012", Decimal("15.00"), 5, api_key="user-key-99")
    assert res.ok
    assert seen_keys == ["user-key-99"]


def test_verify_api_key_outcomes(monkeypatch):
    monkeypatch.setattr(
        adapter.httpx,
        "get",
        lambda url, params=None, timeout=None: httpx.Response(200, json=[]),
    )
    ok, _ = adapter.verify_api_key("good-key")
    assert ok is True

    monkeypatch.setattr(
        adapter.httpx,
        "get",
        lambda url, params=None, timeout=None: httpx.Response(401, json={"status": "error", "message": "bad api key"}),
    )
    ok, msg = adapter.verify_api_key("bad-key")
    assert ok is False
    assert "Power Pack" in msg


def test_snipe_connect_web_form_pulls_ebay_and_saves_key(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCOUNTS_DB_PATH", str(tmp_path / "init_accounts.db"))
    import oauth_server

    cfg = _make_config(tmp_path)
    monkeypatch.setattr(oauth_server, "config", cfg)

    # Link eBay for client chat_id=200
    accounts_db.save_account(
        200, "ebay", "ebay-access-tok", "ebay-refresh-tok",
        time.time() + 3600, cfg.accounts_encryption_key, cfg.accounts_db_path,
    )

    async def fake_get_user(token, environment="production"):
        assert token == "ebay-access-tok"
        return "client_ebay_nick"

    async def fake_notify(chat_id, text):
        return None

    monkeypatch.setattr(oauth_server, "get_my_ebay_user_id", fake_get_user)
    monkeypatch.setattr(oauth_server, "_notify", fake_notify)

    token = snipe_connect.mint_token(200, cfg.oauth_state_secret)

    resp = asyncio.run(oauth_server.snipe_connect_page(token=token))
    assert resp.status_code == 200
    body_get = resp.body.decode("utf-8")
    assert "client_ebay_nick" in body_get
    assert "bidslammer.com" in body_get

    # Invalid key should fail and not save
    monkeypatch.setattr(adapter, "verify_api_key", lambda k: (False, "Невірний ключ"))
    resp_bad = asyncio.run(oauth_server.snipe_connect_submit(token=token, api_key="wrong"))
    assert resp_bad.status_code == 200
    assert "Невірний ключ" in resp_bad.body.decode("utf-8")
    assert not accounts_db.has_account(200, "bidslammer", cfg.accounts_db_path)

    # Valid key should save encrypted in accounts_db
    monkeypatch.setattr(adapter, "verify_api_key", lambda k: (True, "OK"))
    resp_ok = asyncio.run(oauth_server.snipe_connect_submit(token=token, api_key="valid-bs-key"))
    assert resp_ok.status_code == 200
    assert "BidSlammer підключено" in resp_ok.body.decode("utf-8")
    saved = accounts_db.get_account(200, "bidslammer", cfg.accounts_encryption_key, cfg.accounts_db_path)
    assert saved is not None
    assert saved.access_token == "valid-bs-key"
