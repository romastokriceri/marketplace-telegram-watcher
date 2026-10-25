from __future__ import annotations

from checkout.timing import CheckoutTrace
import purchase_intents


def test_checkout_trace_is_secret_free_and_persists(tmp_path):
    trace = CheckoutTrace("probe-test-1", kind="probe")
    with trace.stage("item_navigation"):
        pass
    trace.persist(tmp_path / "timings.jsonl", result_code="probe_ready")

    saved = (tmp_path / "timings.jsonl").read_text(encoding="utf-8")
    assert "probe-test-1" in saved
    assert "item_navigation" in saved
    assert "cookie" not in saved.lower()
    assert trace.elapsed_ms >= 0


def test_random_recent_vinted_intent_uses_only_posted_vinted_urls(tmp_path):
    db_path = str(tmp_path / "purchase_intents.db")
    purchase_intents.create_offered(
        platform="vinted",
        item_id="42",
        title="test item",
        price=1,
        currency="EUR",
        url="https://www.vinted.de/items/42-test",
        posted_chat_id=1,
        db_path=db_path,
    )
    purchase_intents.create_offered(
        platform="ebay",
        item_id="ignored",
        title="not vinted",
        price=1,
        currency="USD",
        url="https://www.ebay.com/itm/ignored",
        posted_chat_id=1,
        db_path=db_path,
    )

    picked = purchase_intents.random_recent_vinted_intent(db_path=db_path)

    assert picked is not None
    assert picked.item_id == "42"
