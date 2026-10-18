from decimal import Decimal

import pytest

from config import DEFAULT_MAX_BID_LIMIT, load_config


def test_blank_bid_limit_uses_warned_fallback(monkeypatch, caplog):
    monkeypatch.delenv("GIXEN_MAX_BID_LIMIT", raising=False)
    with caplog.at_level("WARNING"):
        config = load_config()
    assert DEFAULT_MAX_BID_LIMIT == Decimal("100")
    assert config.gixen_max_bid_limit == Decimal("100")
    assert "using DEFAULT_MAX_BID_LIMIT=100" in caplog.text


@pytest.mark.parametrize("value", ["abc", "-5", "0", "NaN", "Infinity"])
def test_invalid_bid_limit_fails_startup(monkeypatch, value):
    monkeypatch.setenv("GIXEN_MAX_BID_LIMIT", value)
    with pytest.raises(ValueError, match="GIXEN_MAX_BID_LIMIT"):
        load_config()
