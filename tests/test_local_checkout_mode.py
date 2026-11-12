from __future__ import annotations

import pytest

from fake_mac_agent import SECRET, FakeAgent

from purchase_handlers import _pay_keyboard
from vinted_actor import (
    _prepare_checkout_on_mac,
    local_checkout_mode_enabled,
    resolve_local_buyer_chat_id,
)


def test_local_checkout_mode_is_explicit(monkeypatch):
    monkeypatch.delenv("CHECKOUT_MODE", raising=False)
    assert local_checkout_mode_enabled() is False

    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    assert local_checkout_mode_enabled() is True


def test_mac_checkout_keyboard_has_no_pay_or_listing_url():
    markup = _pay_keyboard(
        "",
        "https://www.vinted.de/items/123-example",
        intent_id=123,
        persistent_browser=True,
        local_browser=True,
    )
    buttons = [button for row in markup.inline_keyboard for button in row]

    assert all(button.callback_data != "buy:pay:123" for button in buttons)
    assert all(button.url is None for button in buttons)
    assert buttons[0].callback_data == "buy:no:123"


@pytest.mark.asyncio
async def test_mac_agent_prepare_returns_only_a_parked_local_checkout(monkeypatch):
    agent = FakeAgent().start()
    try:
        monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
        monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
        agent.set(
            "POST",
            "/v1/prepare",
            200,
            {
                "ok": True,
                "code": "checkout_ready",
                "message": "Ready in local Chrome.",
                "checkout_id": "intent-123",
                "domain": "de",
                "trace_id": "intent-123",
                "elapsed_ms": 321,
                "timings": [{"name": "item_navigation", "duration_ms": 123, "outcome": "ok"}],
            },
        )
        result = await _prepare_checkout_on_mac(
            item_url="https://www.vinted.de/items/123-example",
            domain="de",
            checkout_id="intent-123",
            chat_id=7,
        )
    finally:
        agent.stop()

    sent = [body for method, path, body in agent.seen if path == "/v1/prepare"][0]
    # Сервер передає лише акаунт і регіон: жодних cookies, паролів чи storage_state.
    assert sent == {
        "request_id": "checkout-intent-123",
        "item_url": "https://www.vinted.de/items/123-example",
        "account_id": "c7",
        "domain": "vinted.de",
    }
    assert result.ok is True
    assert result.local_browser is True
    assert result.checkout_url == ""
    assert result.checkout_id == "intent-123"
    assert result.elapsed_ms == 321
    assert result.timings[0]["name"] == "item_navigation"


def test_local_buyer_requires_explicit_binding_for_multiple_owners(monkeypatch):
    monkeypatch.delenv("VINTED_BUYER_CHAT_ID", raising=False)
    buyer, reason = resolve_local_buyer_chat_id(
        11, owner_chat_id=12, owner_client_chat_id=13
    )
    assert buyer is None
    assert "VINTED_BUYER_CHAT_ID" in reason

    monkeypatch.setenv("VINTED_BUYER_CHAT_ID", "13")
    buyer, reason = resolve_local_buyer_chat_id(
        11, owner_chat_id=12, owner_client_chat_id=13
    )
    assert buyer == 13
    assert reason == "ok"


@pytest.mark.asyncio
async def test_mac_agent_prepare_fails_closed_on_unauthorized(monkeypatch):
    agent = FakeAgent().start()
    try:
        monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
        monkeypatch.setenv("MAC_AGENT_SECRET", "wrong-secret")
        result = await _prepare_checkout_on_mac(
            item_url="https://www.vinted.de/items/123-example",
            domain="de",
            checkout_id="intent-123",
            chat_id=7,
        )
    finally:
        agent.stop()

    assert result.ok is False
    assert result.code == "agent_auth"
    assert "секрет" in result.message
