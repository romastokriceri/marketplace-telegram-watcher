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
