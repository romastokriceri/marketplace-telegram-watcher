from decimal import Decimal

import httpx

from snipe import bidslammer_adapter as adapter


def test_add_uses_documented_endpoint(monkeypatch):
    calls = []

    def fake_get(url, *, params, timeout):
        calls.append((url, params, timeout))
        return httpx.Response(200, json={"status": "OK", "short_message": "Bid added"})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    monkeypatch.setenv("EBAY_SNIPER_MAX_BID_LIMIT", "50")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)
    result = adapter.add("12345678901", Decimal("12.5"), 7)
    assert result.ok
    assert calls[0][0].endswith("/addBid")
    assert calls[0][1]["item_no"] == "12345678901"
    assert calls[0][1]["bid"] == "12.50"
    assert calls[0][1]["delay"] == 7


def test_add_rejects_unsafe_delay_before_network(monkeypatch):
    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    try:
        adapter.add("12345678901", Decimal("12.5"), 16)
    except ValueError as exc:
        assert "lead time" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_status_only_marks_documented_success_as_win(monkeypatch):
    def fake_get(url, *, params, timeout):
        return httpx.Response(200, json={"bidResult": {"success": 1, "status": "Won"}})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)
    result = adapter.check_status("12345678901")
    assert result.terminal and result.won


def test_status_temporary_error_is_not_a_loss(monkeypatch):
    def fake_get(url, *, params, timeout):
        return httpx.Response(200, json={"bidResult": {"success": 0, "status": "error", "message": "try later"}})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)
    result = adapter.check_status("12345678901")
    assert not result.terminal and not result.won


def test_status_missing_success_is_not_a_loss(monkeypatch):
    def fake_get(url, *, params, timeout):
        return httpx.Response(200, json={"bidResult": {"status": "Lost"}})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)
    result = adapter.check_status("12345678901")
    assert not result.terminal


def test_status_explicit_non_win_is_terminal(monkeypatch):
    def fake_get(url, *, params, timeout):
        return httpx.Response(200, json={"bidResult": {"success": 0, "status": "Outbid", "message": "lost"}})

    monkeypatch.setenv("BIDSLAMMER_API_KEY", "not-a-real-key")
    monkeypatch.setattr(adapter.httpx, "get", fake_get)
    result = adapter.check_status("12345678901")
    assert result.terminal and not result.won
