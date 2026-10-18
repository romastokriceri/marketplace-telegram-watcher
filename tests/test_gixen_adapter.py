from decimal import Decimal
from types import SimpleNamespace

import pytest

from snipe import gixen_adapter


def test_add_calls_fake_gixen_client_with_explicit_bid_and_offset(monkeypatch):
    calls = []

    class FakeClient:
        def add_snipe(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(success=True, status="active")

    monkeypatch.setenv("GIXEN_MAX_BID_LIMIT", "50")
    monkeypatch.setattr(gixen_adapter, "_client_for_process", lambda: FakeClient())
    result = gixen_adapter.add("12345678901", Decimal("12.50"), 120)
    assert result.ok and result.gixen_status == "active"
    assert calls == [{"item_id": "12345678901", "max_bid": 12.5, "offset": 120}]


def test_invalid_item_id_is_rejected_before_client(monkeypatch):
    called = False

    def client():
        nonlocal called
        called = True
        raise AssertionError("must not contact Gixen")

    monkeypatch.setattr(gixen_adapter, "_client_for_process", client)
    with pytest.raises(ValueError):
        gixen_adapter.remove("not-an-item")
    assert not called


def test_wrong_password_error_maps_to_auth_failed(monkeypatch):
    from gixenpy import GixenError

    def client():
        raise GixenError("Gixen didn't accept the login. Check credentials.")

    monkeypatch.setattr(gixen_adapter, "_client_for_process", client)
    result = gixen_adapter.add("12345678901", Decimal("1.00"))
    assert not result.ok
    assert result.error_code == "AuthFailed"
