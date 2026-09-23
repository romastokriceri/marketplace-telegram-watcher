"""Connect progress stages for client UI."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_emit_progress_calls_async_callback():
    from vinted_session_capture import _emit_progress

    seen: list[str] = []

    async def cb(msg: str) -> None:
        seen.append(msg)

    await _emit_progress(cb, "Запуск браузера…")
    assert seen == ["Запуск браузера…"]


@pytest.mark.asyncio
async def test_emit_progress_accepts_sync_callback():
    from vinted_session_capture import _emit_progress

    seen: list[str] = []

    def cb(msg: str) -> None:
        seen.append(msg)

    await _emit_progress(cb, "Cookies і вибір країни…")
    assert seen == ["Cookies і вибір країни…"]


@pytest.mark.asyncio
async def test_emit_progress_swallows_callback_errors():
    from vinted_session_capture import _emit_progress

    def cb(_msg: str) -> None:
        raise RuntimeError("boom")

    await _emit_progress(cb, "x")  # must not raise


def test_waiting_page_contains_poll_script():
    pytest.importorskip("uvicorn")
    pytest.importorskip("fastapi")
    from oauth_server import _waiting_page

    resp = _waiting_page("tokensecretvalue1234567890ab")
    body = resp.body.decode("utf-8")
    assert "/vinted/connect/status" in body
    assert "stage" in body
    assert "tokensecretvalue1234567890ab" in body
