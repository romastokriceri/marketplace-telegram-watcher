"""Unit tests for checkout prefs store + apply helpers."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

import checkout_prefs
from vinted_checkout_apply import ApplyPrefsResult


def _key() -> str:
    return Fernet.generate_key().decode()


def test_prefs_roundtrip(tmp_path):
    key = _key()
    db = str(tmp_path / "prefs.db")
    checkout_prefs.init_db(db)
    saved = checkout_prefs.upsert_prefs(
        42,
        "fr",
        key,
        recipient_name="Anastasiia Razumna",
        address_line="17 Place Pierre Jacques Dormoy",
        postal_code="33800",
        city="Bordeaux",
        phone="+33603510727",
        payment_last4="9639",
        delivery_method="pickup",
        carrier_hint="Chronopost",
        pickup_point_hint="PREMIER COURRIER",
        db_path=db,
    )
    assert saved.payment_last4 == "9639"
    assert saved.delivery_method == checkout_prefs.DELIVERY_PICKUP

    loaded = checkout_prefs.get_prefs(42, "FR", key, db)
    assert loaded is not None
    assert loaded.recipient_name == "Anastasiia Razumna"
    assert loaded.city == "Bordeaux"
    assert loaded.pickup_point_hint == "PREMIER COURRIER"
    assert not loaded.is_empty()
    assert loaded.has_shipping()
    assert loaded.has_payment()


def test_prefs_partial_update(tmp_path):
    key = _key()
    db = str(tmp_path / "prefs.db")
    checkout_prefs.upsert_prefs(
        1, "de", key, city="Berlin", payment_last4="1234", db_path=db
    )
    checkout_prefs.upsert_prefs(
        1, "de", key, postal_code="10115", db_path=db
    )
    loaded = checkout_prefs.get_prefs(1, "de", key, db)
    assert loaded is not None
    assert loaded.city == "Berlin"
    assert loaded.postal_code == "10115"
    assert loaded.payment_last4 == "1234"


def test_prefs_clear_and_summary(tmp_path):
    key = _key()
    db = str(tmp_path / "prefs.db")
    empty = checkout_prefs.format_summary(None).lower()
    assert "vinted" in empty or "немає" in empty or "нема" in empty or "підтягнути" in empty
    checkout_prefs.upsert_prefs(
        7,
        "fr",
        key,
        recipient_name="Test",
        city="Bordeaux",
        postal_code="33800",
        payment_last4="7895",
        delivery_method="home",
        db_path=db,
    )
    prefs = checkout_prefs.get_prefs(7, "fr", key, db)
    summary = checkout_prefs.format_summary(prefs)
    assert "FR" in summary.upper() or "fr" in summary.lower()
    assert "****7895" in summary
    assert "Home" in summary
    flags = checkout_prefs.completeness_flags(prefs)
    assert flags["card"] is True
    assert flags["address"] is True
    assert flags["delivery"] is True

    checkout_prefs.clear_prefs(7, "fr", db)
    assert checkout_prefs.get_prefs(7, "fr", key, db) is None


def test_pickup_without_hint_still_complete():
    prefs = checkout_prefs.CheckoutPrefs(
        chat_id=1,
        domain="fr",
        delivery_method=checkout_prefs.DELIVERY_PICKUP,
    )
    flags = checkout_prefs.completeness_flags(prefs)
    assert flags["delivery"] is True
    summary = checkout_prefs.format_summary(prefs)
    assert "Pickup" in summary or "pickup" in summary.lower()
    assert "—" in summary


def test_normalize_last4_from_masked():
    key = _key()
    db = str(__import__("tempfile").mkdtemp() + "/p.db")
    checkout_prefs.init_db(db)
    p = checkout_prefs.upsert_prefs(
        1, "fr", key, payment_last4="**** 3896", db_path=db
    )
    assert p.payment_last4 == "3896"


def test_apply_prefs_result_dataclass():
    r = ApplyPrefsResult(False, "no card")
    assert r.ok is False
    assert "card" in r.message


def test_selectors_lists_nonempty():
    import vinted_checkout_selectors as sel

    assert sel.HOME_DELIVERY_SELECTORS
    assert sel.PICKUP_DELIVERY_SELECTORS
    assert sel.ADDRESS_NAME_SELECTORS
    assert sel.PICKUP_SEARCH_SELECTORS


@pytest.mark.asyncio
async def test_apply_pickup_without_exact_point_blocks_pay():
    from vinted_checkout_apply import apply_checkout_prefs

    class _Loc:
        async def is_visible(self, timeout=0):
            return False

        async def click(self, timeout=0):
            return None

        async def fill(self, *_a, **_k):
            return None

        async def inner_text(self, timeout=0):
            return ""

        @property
        def first(self):
            return self

        def nth(self, _i):
            return self

        async def count(self):
            return 0

    class _Page:
        def locator(self, *_a, **_k):
            return _Loc()

        def get_by_text(self, *_a, **_k):
            return _Loc()

    prefs = checkout_prefs.CheckoutPrefs(
        chat_id=1,
        domain="fr",
        delivery_method=checkout_prefs.DELIVERY_PICKUP,
        payment_last4="",  # з акаунта
    )
    result = await apply_checkout_prefs(_Page(), prefs)
    assert result.ok is False
    assert "Pay" in result.message
    assert "Pay" in result.message


@pytest.mark.asyncio
async def test_apply_checkout_prefs_missing_card_blocks_pay():
    """Якщо last4 задано, а на сторінці немає картки — ok=False (не клікати Pay)."""
    from vinted_checkout_apply import apply_checkout_prefs

    class _Loc:
        async def is_visible(self, timeout=0):
            return False

        async def click(self, timeout=0):
            return None

        async def fill(self, *_a, **_k):
            return None

        async def inner_text(self, timeout=0):
            return ""

        def first(self):
            return self

        def nth(self, _i):
            return self

        async def count(self):
            return 0

    class _Page:
        def locator(self, *_a, **_k):
            return _Loc()

        def get_by_text(self, *_a, **_k):
            return _Loc()

    prefs = checkout_prefs.CheckoutPrefs(
        chat_id=1,
        domain="fr",
        payment_last4="9639",
        delivery_method=checkout_prefs.DELIVERY_HOME,
    )
    result = await apply_checkout_prefs(_Page(), prefs)
    assert result.ok is False
    assert "home delivery" in result.message.lower()
