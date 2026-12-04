from decimal import Decimal

from snipe import bidslammer_adapter, justsnipe_adapter, myibidder_adapter, provider


def test_provider_router_returns_expected_adapters():
    assert provider.get_adapter("bidslammer_api") is bidslammer_adapter
    assert provider.get_adapter("myibidder") is myibidder_adapter
    assert provider.get_adapter("justsnipe") is justsnipe_adapter
    assert provider.normalize_provider("bidslammer_api") == "bidslammer"
    assert provider.normalize_provider("myibidder") == "myibidder"
    assert provider.normalize_provider("justsnipe") == "justsnipe"


def test_backup_adapters_share_contract():
    for mod in (myibidder_adapter, justsnipe_adapter):
        ok, _ = mod.verify_api_key("user:pass")
        assert ok is True
        ok_empty, _ = mod.verify_api_key("")
        assert ok_empty is False

        res = mod.add("123456789012", Decimal("25.00"), 5, api_key="user:pass")
        assert res.ok is False and res.error_code == "NotImplemented"
        st = mod.check_status("123456789012", api_key="user:pass")
        assert st.terminal is False and st.status == "pending"
