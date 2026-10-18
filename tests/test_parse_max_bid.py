from decimal import Decimal

import pytest

from snipe_handlers import parse_max_bid


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12", "12.00"),
        ("12.5", "12.50"),
        ("12,5", "12.50"),
        (" 12,50 ", "12.50"),
        ("0.01", "0.01"),
        ("49.999", "50.00"),
    ],
)
def test_parse_max_bid_valid(raw, expected):
    assert parse_max_bid(raw, Decimal("50")) == Decimal(expected)


@pytest.mark.parametrize("raw", ["", "   ", "abc", "0", "-1", "nan", "inf", "1e9", "51"])
def test_parse_max_bid_invalid(raw):
    with pytest.raises(ValueError):
        parse_max_bid(raw, Decimal("50"))
