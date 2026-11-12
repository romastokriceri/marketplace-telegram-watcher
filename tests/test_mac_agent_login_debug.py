"""A3: діагностика кандидатів на помилку входу (лише MAC_AGENT_DEBUG=1)."""

from __future__ import annotations

import asyncio

from checkout import mac_agent


class DbgPage:
    url = "https://www.vinted.fr/member/login/email?ref_url=%2Fsecret-path"

    def __init__(self, rows=None, boom=None):
        self.rows, self.boom = rows, boom

    async def evaluate(self, js):
        if self.boom:
            raise self.boom
        return self.rows


def run(coro):
    return asyncio.run(coro)


def row(text, kind="text"):
    return {"kind": kind, "tag": "p", "testid": "", "role": "", "visible": True, "text": text}


def test_debug_off_does_not_touch_the_page(monkeypatch, capsys):
    monkeypatch.delenv("MAC_AGENT_DEBUG", raising=False)
    run(mac_agent._dbg_login_error_candidates(DbgPage(boom=RuntimeError("must not be called"))))
    assert capsys.readouterr().out == ""


def test_debug_on_prints_rows_hides_emails_and_the_query(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_login_error_candidates(DbgPage([row("Mot de passe incorrect"), row("x@y.org")])))
    out = capsys.readouterr().out
    assert "candidates=2" in out and "path=/member/login/email" in out
    assert "Mot de passe incorrect" in out and "<hidden>" in out
    assert "x@y.org" not in out and "ref_url" not in out and "secret-path" not in out


def test_debug_on_with_no_rows_still_reports_the_count(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_login_error_candidates(DbgPage([])))
    assert "candidates=0" in capsys.readouterr().out


def test_debug_error_prints_only_the_exception_type(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_login_error_candidates(DbgPage(boom=RuntimeError("do-not-print-me"))))
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "do-not-print-me" not in out
