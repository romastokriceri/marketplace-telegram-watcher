"""A4: знайдені селектори summary, розбір картки, приховування персональних даних у дампі кнопок."""

from __future__ import annotations

import asyncio

import pytest

from checkout import mac_agent

TOTAL = "[data-testid='single-checkout-order-summary-total-to-pay-price']"
SHIPPING = "[data-testid='checkout-order-summary-v2-price-shipping-price']"
CARD = "[data-testid='payment-details']"


def run(coro):
    return asyncio.run(coro)


class TextLocator:
    def __init__(self, text):
        self.text = text

    @property
    def first(self):
        return self

    async def is_visible(self, timeout=0):
        return True

    async def inner_text(self, timeout=0):
        return self.text


class SummaryPage:
    def __init__(self, texts):
        self.texts = texts

    def locator(self, selector):
        return TextLocator(self.texts.get(selector))


def test_default_selectors_are_the_ones_found_on_the_real_checkout():
    assert mac_agent._SUMMARY_SEL == {"total": [TOTAL], "shipping": [SHIPPING], "card": [CARD]}


def test_summary_is_read_from_the_default_selectors(monkeypatch):
    for name in ("TOTAL", "SHIPPING", "CARD"):
        monkeypatch.delenv(f"MAC_AGENT_SUMMARY_SEL_{name}", raising=False)
    page = SummaryPage({TOTAL: "7,90\u00a0€", SHIPPING: "1,95\u00a0€", CARD: "Mastercardtermine par4242"})
    s = run(mac_agent._read_summary(page, address_present=True, card_present=True))
    assert (s.total_cents, s.currency, s.shipping_cents, s.card_last4) == (790, "EUR", 195, "4242")
    assert s.address_present is True and s.card_present is True


@pytest.mark.parametrize(
    "text,card_text,expected",
    [
        ("Mastercardtermine par4242", False, "4242"),
        ("Visa se termine par 1111", False, "1111"),
        ("Visa ending in 0005", False, "0005"),
        ("Visa endet auf 9999", False, "9999"),
        ("Visa •••• 4242", False, "4242"),
        ("Mastercard", False, None),
        ("exp 2027", False, None),
        ("Visa 4242", False, None),
        ("Visa 4242", True, "4242"),
        ("Visa 12/2027 4242", True, None),
        ("Visa", True, None),
        ("", True, None),
    ],
)
def test_parse_card_last4_variants(text, card_text, expected):
    assert mac_agent.parse_card_last4(text, card_text=card_text) == expected


def test_button_dump_hides_address_payment_and_contact_text_only():
    items = [
        "shipping-address-details | Jan Kowalski 1 Rue Exemple 75001, Pa",
        "payment-details | Mastercardtermine par4242",
        "pickup_point_empty_state | Choisir un point relais",
        "pickup-point-selected | 12 Rue Autre 75002 Paris",
        "single-checkout-order-summary-purchase-button | Payer",
        "service-fee-info-circle | ",
        "member-name-link | Jan",
    ]
    out = mac_agent._redact_button_dump(items)
    assert out == [
        "shipping-address-details | <hidden>",
        "payment-details | <hidden>",
        "pickup_point_empty_state | Choisir un point relais",
        "pickup-point-selected | <hidden>",
        "single-checkout-order-summary-purchase-button | Payer",
        "service-fee-info-circle | ",
        "member-name-link | <hidden>",
    ]
    assert mac_agent._redact_button_dump(None) == []


class ButtonPage:
    url = "https://www.vinted.fr/checkout?transaction_id=SECRET123"

    async def evaluate(self, js):
        return ["shipping-address-details | Jan Kowalski 1 Rue Exemple", "single-checkout-order-summary-purchase-button | Payer"]


def test_dbg_buttons_prints_no_name_or_address(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_buttons(ButtonPage(), "pay_screen"))
    out = capsys.readouterr().out
    assert "shipping-address-details | <hidden>" in out and "Payer" in out
    assert "Kowalski" not in out and "Rue Exemple" not in out and "SECRET123" not in out
