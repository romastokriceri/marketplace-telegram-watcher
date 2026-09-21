"""Live hits to Vinted — skip unless VINTED_LIVE=1.

Приклади:

  VINTED_LIVE=1 pytest tests/test_vinted_live_hit.py -v -s
  VINTED_LIVE=1 VINTED_LIVE_CHAT_ID=… VINTED_LIVE_ITEM_URL=… \\
    pytest tests/test_vinted_live_hit.py -v -s -k checkout
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("VINTED_LIVE", "").strip().lower() not in {"1", "true", "yes", "on"},
    reason="Set VINTED_LIVE=1 to hit real Vinted",
)


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def test_mac_preferred_tcp_listening():
    from vinted_proxy_pool import preferred_proxy_url

    pref = preferred_proxy_url()
    if not pref:
        pytest.skip("VINTED_HTTP_PROXY not set")
    parsed = urlparse(pref if "://" in pref else f"http://{pref}")
    host, port = parsed.hostname or "127.0.0.1", int(parsed.port or 80)
    with socket.create_connection((host, port), timeout=2.0):
        pass


def test_resolve_browser_proxy_available():
    from vinted_proxy_pool import resolve_browser_proxy

    url = resolve_browser_proxy()
    assert url, "browser proxy None — Connect/checkout will Datadome on DC"


def test_homepage_via_browser_proxy_not_datadome():
    from vinted_proxy_pool import resolve_browser_proxy

    proxy = resolve_browser_proxy()
    if not proxy:
        pytest.skip("no browser proxy")

    domain = (os.getenv("VINTED_LIVE_DOMAIN") or "de").strip() or "de"
    hosts = {
        "de": "www.vinted.de",
        "fr": "www.vinted.fr",
        "uk": "www.vinted.co.uk",
        "es": "www.vinted.es",
        "it": "www.vinted.it",
        "pl": "www.vinted.pl",
        "us": "www.vinted.com",
    }
    url = f"https://{hosts.get(domain, hosts['de'])}/"

    try:
        from curl_cffi import requests as creq

        resp = creq.get(
            url,
            proxies={"http": proxy, "https": proxy},
            timeout=25,
            impersonate=os.getenv("VINTED_CURL_IMPERSONATE", "chrome131"),
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            },
        )
        body = (resp.text or "").lower()
        assert resp.status_code == 200, f"HTTP {resp.status_code}"
        body_l = body
        # нормальний SSR містить DATADOME_CLIENT_SIDE_KEY — це не challenge
        hard_block = any(
            n in body_l
            for n in (
                "geo.captcha",
                "cf-challenge",
                "captcha-delivery.com",
                "please verify you are a human",
            )
        )
        assert not hard_block, "Datadome/captcha challenge page"
        assert "vinted" in body_l
    except ImportError:
        pytest.skip("curl_cffi missing")


@pytest.mark.asyncio
async def test_check_session_if_chat_configured():
    chat = (os.getenv("VINTED_LIVE_CHAT_ID") or "").strip()
    key = (os.getenv("ACCOUNTS_ENCRYPTION_KEY") or "").strip()
    if not chat or not key:
        pytest.skip("need VINTED_LIVE_CHAT_ID + ACCOUNTS_ENCRYPTION_KEY")
    db = (os.getenv("ACCOUNTS_DB_PATH") or "data/accounts.db").strip()

    import vinted_actor

    result = await vinted_actor.check_session(int(chat), key, db, headless=True)
    assert result.ok, result.message


@pytest.mark.asyncio
async def test_prepare_checkout_to_pay_screen():
    """Buy → Pay screen. Pay click only if VINTED_LIVE_CLICK_PAY=1."""
    chat = (os.getenv("VINTED_LIVE_CHAT_ID") or "").strip()
    key = (os.getenv("ACCOUNTS_ENCRYPTION_KEY") or "").strip()
    item_url = (os.getenv("VINTED_LIVE_ITEM_URL") or "").strip()
    if not chat or not key or not item_url:
        pytest.skip(
            "need VINTED_LIVE_CHAT_ID + ACCOUNTS_ENCRYPTION_KEY + VINTED_LIVE_ITEM_URL"
        )
    db = (os.getenv("ACCOUNTS_DB_PATH") or "data/accounts.db").strip()
    click_pay = _truthy("VINTED_LIVE_CLICK_PAY", "0")

    import vinted_actor

    result = await vinted_actor.prepare_checkout(
        int(chat),
        item_url,
        key,
        db,
        headless=not _truthy("VINTED_LIVE_HEADED", "0"),
        click_pay=click_pay,
    )
    assert result.ok, result.message
    assert result.checkout_url
    if click_pay:
        assert result.paid, "expected paid=True when VINTED_LIVE_CLICK_PAY=1"
