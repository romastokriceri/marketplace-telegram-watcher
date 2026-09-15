from vinted_checkout_selectors import (
    BUY_BUTTON_SELECTORS,
    approve_pending,
    propose_from_failure,
)


def test_propose_buy_selector_from_html():
    html = '<button data-testid="item-sidebar--buy-button">Buy</button>'
    pending = propose_from_failure(
        "buy",
        "https://www.vinted.de/items/1",
        html,
        list(BUY_BUTTON_SELECTORS[:2]),
    )
    assert pending is not None
    assert pending.kind == "buy"
    assert "item-sidebar--buy-button" in pending.new_selector
    applied = approve_pending(pending.id)
    assert applied is not None
    assert BUY_BUTTON_SELECTORS[0] == pending.new_selector
