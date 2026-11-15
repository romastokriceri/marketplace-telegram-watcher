import purchase_intents


def test_purchase_intent_confirm_flow(tmp_path):
    db = str(tmp_path / "pi.db")
    purchase_intents.init_db(db)
    iid = purchase_intents.create_offered(
        platform="vinted",
        item_id="42",
        title="Jacket",
        price=19.5,
        currency="EUR",
        url="https://www.vinted.de/items/42",
        posted_chat_id=100,
        seller_hint="seller1",
        db_path=db,
    )
    intent = purchase_intents.get_intent(iid, db)
    assert intent is not None
    assert intent.status == purchase_intents.STATUS_OFFERED

    purchase_intents.mark_awaiting_confirm(iid, 200, db)
    intent = purchase_intents.get_intent(iid, db)
    assert intent.status == purchase_intents.STATUS_AWAITING_CONFIRM
    assert intent.requester_chat_id == 200

    purchase_intents.mark_confirmed(iid, db)
    assert purchase_intents.get_intent(iid, db).status == purchase_intents.STATUS_CONFIRMED

    purchase_intents.mark_payment_started(iid, db)
    assert (
        purchase_intents.get_intent(iid, db).status
        == purchase_intents.STATUS_PAYMENT_STARTED
    )


def test_persistent_pay_keyboard_requires_second_confirmation():
    from purchase_handlers import _pay_keyboard

    markup = _pay_keyboard(
        "https://www.vinted.de/items/42",
        "https://www.vinted.de/items/42",
        intent_id=42,
        persistent_browser=True,
    )
    buttons = [button for row in markup.inline_keyboard for button in row]
    # У persistent-режимі URL-кнопки немає навмисно (див. _pay_keyboard): лише підтвердження і скасування
    assert [b.callback_data for b in buttons] == ["buy:pay:42", "buy:no:42"]
    assert all(b.url is None for b in buttons)
