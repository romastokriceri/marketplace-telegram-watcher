from ebay_trading import bid_increment, compute_trend_bid


def test_bid_increment_steps():
    assert bid_increment(10) == 0.5
    assert bid_increment(100) == 2.5
    assert bid_increment(1000) == 25.0


def test_trend_bid_caps_at_max():
    amount = compute_trend_bid(current_price=40.0, max_bid=100.0, bid_count=2)
    assert amount == 100.0


def test_trend_bid_none_when_floor_above_max():
    amount = compute_trend_bid(
        current_price=90.0, max_bid=50.0, bid_count=5, minimum_to_bid=91.0
    )
    assert amount is None


def test_trend_bid_uses_max_when_no_price():
    assert compute_trend_bid(current_price=None, max_bid=33.0) == 33.0
