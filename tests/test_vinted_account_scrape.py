"""Unit tests for Vinted account prefs scrape parsing + UX helpers."""

from __future__ import annotations

from cryptography.fernet import Fernet

import checkout_prefs
from vinted_account_scrape import (
    ScrapedAccountPrefs,
    apply_scrape_to_prefs,
    merge_api_payload,
    parse_account_html,
)


def test_parse_account_html_address_and_card():
    html = """
    <html><body>
      <input name="name" value="Anastasiia Razumna"/>
      <input name="address_line1" value="17 Place Pierre Jacques Dormoy"/>
      <input name="postal_code" value="33800"/>
      <input autocomplete="address-level2" value="Bordeaux"/>
      <input type="tel" name="phone" value="+33603510727"/>
      <div>Visa ****9629</div>
      <div>Pickup point · Mondial Relay PREMIER COURRIER</div>
    </body></html>
    """
    scraped = parse_account_html(html)
    assert scraped.recipient_name == "Anastasiia Razumna"
    assert "Place Pierre" in scraped.address_line
    assert scraped.postal_code == "33800"
    assert scraped.city == "Bordeaux"
    assert "336" in scraped.phone
    assert scraped.payment_last4 == "9629"
    assert scraped.delivery_method == checkout_prefs.DELIVERY_PICKUP


def test_merge_api_payload_addresses():
    scraped = ScrapedAccountPrefs()
    payload = {
        "user_addresses": [
            {
                "name": "Test User",
                "line1": "1 Rue Test",
                "postal_code": "75001",
                "city": "Paris",
                "phone_number": "+33123456789",
            }
        ],
        "payment_cards": [{"last4": "1234", "brand": "visa"}],
    }
    scraped = merge_api_payload(scraped, payload)
    assert scraped.recipient_name == "Test User"
    assert scraped.city == "Paris"
    assert scraped.payment_last4 == "1234"


def test_apply_scrape_to_prefs(tmp_path):
    key = Fernet.generate_key().decode()
    db = str(tmp_path / "prefs.db")
    scraped = ScrapedAccountPrefs(
        recipient_name="A R",
        city="Bordeaux",
        postal_code="33800",
        payment_last4="9629",
        delivery_method="pickup",
        pickup_point_hint="PREMIER COURRIER",
    )
    prefs = apply_scrape_to_prefs(1, "fr", key, scraped, db_path=db)
    assert prefs.city == "Bordeaux"
    assert prefs.payment_last4 == "9629"
    assert prefs.pickup_point_hint == "PREMIER COURRIER"


def test_telegram_region_helpers_import():
    import telegram_bot as tb

    assert callable(tb._active_vinted_domains)
    assert callable(tb._checkout_domain_keyboard)
    assert callable(tb._checkout_prefs_keyboard)
    assert callable(tb._sync_checkout_from_vinted)
