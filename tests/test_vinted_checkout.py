"""Custodial checkout: proxy resolve + click_pay flag."""

from __future__ import annotations

from vinted_actor import (
    PrepareCheckoutResult,
    _is_checkout_url,
    checkout_click_pay_enabled,
)
from vinted_proxy_pool import playwright_proxy_config, resolve_browser_proxy


def test_playwright_proxy_config_auth():
    conf = playwright_proxy_config("http://user:pass@1.2.3.4:8080")
    assert conf["server"] == "http://1.2.3.4:8080"
    assert conf["username"] == "user"
    assert conf["password"] == "pass"


def test_playwright_proxy_config_loopback():
    conf = playwright_proxy_config("http://127.0.0.1:18080")
    assert conf["server"] == "http://127.0.0.1:18080"
    assert "username" not in conf


def test_resolve_browser_proxy_pool_before_mac_backup(monkeypatch):
    monkeypatch.delenv("VINTED_CONNECT_PROXY", raising=False)
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "backup")

    class FakePool:
        def current(self):
            return "http://u:p@9.9.9.9:1"

    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", lambda url, timeout=2.0: True)
    assert resolve_browser_proxy() == "http://u:p@9.9.9.9:1"


def test_resolve_browser_proxy_mac_when_preferred_role(monkeypatch):
    monkeypatch.delenv("VINTED_CONNECT_PROXY", raising=False)
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "preferred")

    class FakePool:
        def current(self):
            return "http://127.0.0.1:18080"

    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", lambda url, timeout=2.0: True)
    assert resolve_browser_proxy() == "http://127.0.0.1:18080"


def test_resolve_browser_proxy_dead_mac_uses_pool(monkeypatch):
    monkeypatch.delenv("VINTED_CONNECT_PROXY", raising=False)
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")

    class FakePool:
        def current(self):
            return "http://u:p@9.9.9.9:1"

    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", lambda url, timeout=2.0: True)
    assert resolve_browser_proxy() == "http://u:p@9.9.9.9:1"


def test_resolve_browser_proxy_does_not_trust_dead_explicit_proxy(monkeypatch):
    monkeypatch.setenv("VINTED_CONNECT_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")

    class FakePool:
        def current(self):
            return "http://u:p@9.9.9.9:1"

        def mark_bad(self, url, seconds):
            pass

        def rotate(self):
            return "http://u:p@9.9.9.9:1"

    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=2.0: url != "http://127.0.0.1:18080",
    )
    assert resolve_browser_proxy() == "http://u:p@9.9.9.9:1"


def test_resolve_browser_proxy_dead_mac_empty_pool_returns_none(monkeypatch):
    monkeypatch.delenv("VINTED_CONNECT_PROXY", raising=False)
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")

    class FakePool:
        def current(self):
            return None

    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    monkeypatch.setattr(
        "vinted_proxy_pool.preferred_proxy_url",
        lambda: "http://127.0.0.1:18080",
    )
    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=2.0: False,
    )
    assert resolve_browser_proxy() is None


def test_checkout_click_pay_is_always_manual(monkeypatch):
    monkeypatch.delenv("VINTED_CHECKOUT_CLICK_PAY", raising=False)
    assert checkout_click_pay_enabled() is False
    monkeypatch.setenv("VINTED_CHECKOUT_CLICK_PAY", "0")
    assert checkout_click_pay_enabled() is False
    monkeypatch.setenv("VINTED_CHECKOUT_CLICK_PAY", "1")
    assert checkout_click_pay_enabled() is False


def test_prepare_checkout_result_paid_flag():
    r = PrepareCheckoutResult(
        True, "de", "https://www.vinted.de/checkout/1", "ok", "btn", paid=True
    )
    assert r.paid is True
    assert r.ok is True


def test_item_url_is_not_checkout_url():
    item = "https://www.vinted.de/items/123"
    assert _is_checkout_url(item, item) is False
    assert _is_checkout_url("https://www.vinted.de/checkout/123", item) is True


def test_resolve_buyer_prefers_owner(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet

    import sessions_db
    from vinted_actor import resolve_buyer_chat_id

    key = Fernet.generate_key().decode()
    db = str(tmp_path / "acc.db")
    sessions_db.init_db(db)
    owner = 111
    stranger = 999
    sessions_db.record_consent(owner, sessions_db.PLATFORM_VINTED, db)
    sessions_db.import_storage_state_dict(
        owner,
        key,
        {
            "cookies": [
                {
                    "name": "access_token_web",
                    "value": "x",
                    "domain": ".vinted.fr",
                    "path": "/",
                }
            ]
        },
        db_path=db,
        preferred_domain="fr",
    )
    monkeypatch.delenv("VINTED_BUYER_CHAT_ID", raising=False)
    cid, err = resolve_buyer_chat_id(
        stranger,
        db_path=db,
        owner_chat_id=owner,
        domain="fr",
    )
    assert err == "ok"
    assert cid == owner


def test_resolve_buyer_no_session(tmp_path, monkeypatch):
    import sessions_db
    from vinted_actor import resolve_buyer_chat_id

    db = str(tmp_path / "acc.db")
    sessions_db.init_db(db)
    monkeypatch.delenv("VINTED_BUYER_CHAT_ID", raising=False)
    cid, err = resolve_buyer_chat_id(
        1, db_path=db, owner_chat_id=2, domain="de"
    )
    assert cid is None
    assert "сесії" in err.lower() or "Немає" in err
