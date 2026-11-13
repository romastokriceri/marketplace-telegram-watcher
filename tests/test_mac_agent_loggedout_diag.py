"""A6 діагностика: _dbg_logged_out_matches друкує лише безпечні поля й лише при MAC_AGENT_DEBUG=1."""

from __future__ import annotations

import asyncio

from checkout import mac_agent


class El:
    def __init__(self, tag="a", testid="", href="", visible=True):
        self.tag, self.testid, self.href, self.visible = tag, testid, href, visible

    async def is_visible(self):
        return self.visible

    async def get_attribute(self, name):
        return {"data-testid": self.testid, "href": self.href}.get(name)

    async def evaluate(self, js):
        return self.tag


class Cands:
    def __init__(self, els):
        self.els = els

    async def count(self):
        return len(self.els)

    def nth(self, i):
        return self.els[i]


class Loc:
    def __init__(self, els):
        self.els = els

    def filter(self, has_text):
        return Cands(self.els)


class DiagPage:
    url = "https://www.vinted.fr/?ref=SECRET-QUERY"

    def __init__(self, els=None, boom=None):
        self.els, self.boom = els or [], boom

    def locator(self, selector):
        if self.boom:
            raise self.boom
        return Loc(self.els)


def run(coro):
    return asyncio.run(coro)


def test_off_by_default_touches_nothing(monkeypatch, capsys):
    monkeypatch.delenv("MAC_AGENT_DEBUG", raising=False)
    run(mac_agent._dbg_logged_out_matches(DiagPage(boom=RuntimeError("must not be called"))))
    assert capsys.readouterr().out == ""


def test_prints_safe_fields_and_strips_the_query(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    els = [El("a", "header-login", "/member/login?ref=SECRET-REF", True), El("button", "", "", False)]
    run(mac_agent._dbg_logged_out_matches(DiagPage(els)))
    out = capsys.readouterr().out
    assert "#0 tag=a testid='header-login' href_path='/member/login' visible=True" in out
    assert "#1 tag=button testid='' href_path='' visible=False" in out
    assert "matches=2 url_path=/" in out
    assert "SECRET-QUERY" not in out and "SECRET-REF" not in out


def test_zero_matches_is_reported(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_logged_out_matches(DiagPage([])))
    assert "matches=0" in capsys.readouterr().out


def test_errors_print_only_the_exception_type(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_logged_out_matches(DiagPage(boom=RuntimeError("do-not-print-me"))))
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "do-not-print-me" not in out
