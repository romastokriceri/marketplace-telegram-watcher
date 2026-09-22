"""Vinted Connect login UI: session-refresh + DE email CTA."""

from __future__ import annotations

import pytest


def test_login_email_clicks_include_mit_email_fortfahren():
    from vinted_session_capture import _LOGIN_EMAIL_CLICKS

    joined = " | ".join(_LOGIN_EMAIL_CLICKS)
    assert "Mit E-Mail fortfahren" in joined
    # Too-broad matchers caused wrong clicks on register copy
    assert "button:has-text('email')" not in _LOGIN_EMAIL_CLICKS
    assert "button:has-text('E-Mail')" not in _LOGIN_EMAIL_CLICKS


def test_cookie_and_country_gate_selectors():
    import inspect

    from vinted_session_capture import (
        _ANY_COUNTRY_LABELS,
        _COOKIE_ACCEPT_SELECTORS,
        _COOKIE_CONFIRM_SELECTORS,
        _DOMAIN_COUNTRY_LABELS,
        _dismiss_cookies,
        _dismiss_country_picker,
        _dismiss_gate_modals,
    )

    assert "Deutschland" in _DOMAIN_COUNTRY_LABELS["de"]
    assert "France" in _DOMAIN_COUNTRY_LABELS["fr"]
    assert "España" in _DOMAIN_COUNTRY_LABELS["es"]
    assert "Deutschland" in _ANY_COUNTRY_LABELS
    assert "Österreich" in _ANY_COUNTRY_LABELS
    assert inspect.iscoroutinefunction(_dismiss_cookies)
    assert inspect.iscoroutinefunction(_dismiss_country_picker)
    assert inspect.iscoroutinefunction(_dismiss_gate_modals)
    joined = " | ".join(_COOKIE_ACCEPT_SELECTORS)
    assert "Alle zulassen" in joined
    assert "Accept all" in joined
    confirm = " | ".join(_COOKIE_CONFIRM_SELECTORS)
    assert "Bestätigen" in confirm
    src = inspect.getsource(_dismiss_country_picker)
    assert "будь-яка" in src or "_ANY_COUNTRY_LABELS" in src


@pytest.mark.asyncio
async def test_wait_out_does_not_pass_on_session_refresh_alone(monkeypatch):
    """Empty session-refresh must NOT count as passed human-check."""
    from vinted_session_capture import _wait_out_human_check

    class FakePage:
        url = "https://www.vinted.de/session-refresh?ref_url=%2Fmember%2Flogin"

        async def title(self):
            return "Session refresh"

        async def content(self):
            return "<html><body><div class='spinner'></div></body></html>"

        async def wait_for_timeout(self, _ms):
            return None

        def locator(self, _sel):
            class L:
                async def count(self_inner):
                    return 0

                @property
                def first(self_inner):
                    return self_inner

                async def is_visible(self_inner):
                    return False

            return L()

    ticks = {"n": 0}

    def fake_mono():
        ticks["n"] += 1
        return 0.0 if ticks["n"] < 6 else 100.0

    monkeypatch.setattr("vinted_session_capture.time.monotonic", fake_mono)
    ok = await _wait_out_human_check(FakePage(), max_s=1.0)
    assert ok is False
