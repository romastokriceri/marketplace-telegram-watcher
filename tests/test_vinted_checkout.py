"""Custodial checkout: proxy resolve + click_pay flag."""

from __future__ import annotations

from vinted_actor import PrepareCheckoutResult, checkout_click_pay_enabled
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


def test_resolve_browser_proxy_prefers_mac(monkeypatch):
    monkeypatch.delenv("VINTED_CONNECT_PROXY", raising=False)
    monkeypatch.setenv("VINTED_CONNECT_USE_PROXY", "1")
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")

    class FakePool:
        def current(self):
            return "http://u:p@9.9.9.9:1"

    monkeypatch.setattr(
        "vinted_proxy_pool.preferred_proxy_url",
        lambda: "http://127.0.0.1:18080",
    )
    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=2.0: "127.0.0.1" in url,
    )
    monkeypatch.setattr("vinted_proxy_pool.get_pool", lambda: FakePool())
    assert resolve_browser_proxy() == "http://127.0.0.1:18080"


def test_checkout_click_pay_default_on(monkeypatch):
    monkeypatch.delenv("VINTED_CHECKOUT_CLICK_PAY", raising=False)
    assert checkout_click_pay_enabled() is True
    monkeypatch.setenv("VINTED_CHECKOUT_CLICK_PAY", "0")
    assert checkout_click_pay_enabled() is False


def test_prepare_checkout_result_paid_flag():
    r = PrepareCheckoutResult(
        True, "de", "https://www.vinted.de/checkout/1", "ok", "btn", paid=True
    )
    assert r.paid is True
    assert r.ok is True
