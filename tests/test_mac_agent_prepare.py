"""A4: суми й summary, cooldown-стан, перевірка блокування в prepare, паузи, дампи лише в DEBUG.

Лише фейкові сторінки: без Playwright, мережі й справжнього Vinted. Справжній
~/.vinted_agent_state.json не чіпається (_BLOCK_FILE переспрямовано в tmp_path).
"""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import CheckoutSummary, MacVintedAgent, PrepareRequest
from checkout.timing import CheckoutTrace

SECRET = "s3cret-for-tests"
URL = "https://www.vinted.fr/items/123-test-item"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_VINTED_PROFILE_DIR", str(tmp_path / "profiles"))
    monkeypatch.setenv("MAC_VINTED_TIMINGS_PATH", str(tmp_path / "t.jsonl"))
    monkeypatch.setenv("MAC_VINTED_SHOTS_DIR", str(tmp_path / "shots"))
    monkeypatch.delenv("MAC_AGENT_DEBUG", raising=False)
    monkeypatch.delenv("MAC_AGENT_STEP_PAUSE_MAX_MS", raising=False)
    for name in ("TOTAL", "SHIPPING", "CARD", "DELIVERY"):
        monkeypatch.delenv(f"MAC_AGENT_SUMMARY_SEL_{name}", raising=False)
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "_LEGACY_BLOCK_FILE", tmp_path / "legacy_block")
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- суми


@pytest.mark.parametrize(
    "text,expected",
    [
        ("12,50 €", (1250, "EUR")),
        ("€12.50", (1250, "EUR")),
        ("Total 1 234,56 €", (123456, "EUR")),
        ("1.234,56 €", (123456, "EUR")),
        ("£1,234.50", (123450, "GBP")),
        ("1,234 €", (123400, "EUR")),
        ("12 €", (1200, "EUR")),
        ("0,99 €", (99, "EUR")),
        ("12,5 EUR", (1250, "EUR")),
        ("49,00 zł", (4900, "PLN")),
        ("$7.00", (700, "USD")),
        ("Total\u00a012,50\u00a0€", (1250, "EUR")),
        ("19,99", (1999, None)),
    ],
)
def test_parse_money(text, expected):
    assert mac_agent.parse_money(text) == expected


@pytest.mark.parametrize("text", ["", "Gratuit", "no digits here", None])
def test_parse_money_without_a_number_is_none(text):
    assert mac_agent.parse_money(text) is None


def test_parse_money_returns_int_cents():
    cents, _ = mac_agent.parse_money("19,99 €")
    assert isinstance(cents, int) and cents == 1999


@pytest.mark.parametrize(
    "text,expected",
    [("•••• 4242", "4242"), ("**** 1111", "1111"), ("Visa ···· 0005", "0005"), ("Mastercard •••• 9999 12/27", "9999"),
     ("exp 2027", None), ("4242", None), ("", None), (None, None)],
)
def test_parse_card_last4(text, expected):
    assert mac_agent.parse_card_last4(text) == expected


# ---------------------------------------------------------------- summary


class TextLocator:
    def __init__(self, text, visible=True):
        self.text, self.visible = text, visible

    @property
    def first(self):
        return self

    async def is_visible(self, timeout=0):
        return self.visible

    async def inner_text(self, timeout=0):
        return self.text


class SummaryPage:
    def __init__(self, texts):
        self.texts = texts
        self.asked = []

    def locator(self, selector):
        self.asked.append(selector)
        return TextLocator(self.texts.get(selector))


def test_summary_without_selectors_keeps_only_the_known_flags(monkeypatch):
    monkeypatch.setattr(mac_agent, "_SUMMARY_SEL", {"total": [], "shipping": [], "card": [], "delivery": []})
    page = SummaryPage({})
    s = run(mac_agent._read_summary(page, address_present=True, card_present=True))
    assert s == CheckoutSummary(address_present=True, card_present=True)
    assert page.asked == []  # no selectors known: it does not even look


def test_summary_reads_total_shipping_and_card_from_configured_selectors(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_TOTAL", "#total")
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_SHIPPING", "#ship")
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_CARD", "#card")
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_DELIVERY", "#delivery")
    page = SummaryPage({"#total": "Total 14,70 €", "#ship": "3,20 €", "#card": "Visa •••• 4242", "#delivery": "Ship to home"})
    s = run(mac_agent._read_summary(page, address_present=True, card_present=True))
    assert (s.total_cents, s.currency, s.shipping_cents, s.card_last4, s.delivery_label) == (1470, "EUR", 320, "4242", "Ship to home")


def test_summary_with_unparsable_text_stays_none(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_TOTAL", "#total")
    s = run(mac_agent._read_summary(SummaryPage({"#total": "Gratuit"}), address_present=True, card_present=False))
    assert s.total_cents is None and s.currency is None and s.card_present is False


def test_summary_never_raises(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SUMMARY_SEL_TOTAL", "#total")

    class Broken:
        def locator(self, selector):
            raise RuntimeError("boom")

    s = run(mac_agent._read_summary(Broken(), address_present=True, card_present=True))
    assert s.total_cents is None and s.address_present is True


def test_prepare_response_summary_defaults_to_null_and_roundtrips():
    base = mac_agent.PrepareResponse(ok=False, code="blocked", message="x")
    assert base.model_dump()["summary"] is None
    full = mac_agent.PrepareResponse(
        ok=True, code="checkout_ready", message="x", summary=CheckoutSummary(total_cents=1470, currency="EUR")
    )
    assert full.model_dump()["summary"]["total_cents"] == 1470


def test_prepare_request_accepts_explicit_home_delivery():
    request = PrepareRequest(
        request_id="request-123", item_url=URL, account_id="test1", delivery="home"
    )
    assert request.delivery == "home"


def test_home_delivery_clicks_option_container_and_requires_checked_state(monkeypatch):
    class Hidden:
        @property
        def first(self):
            return self

        async def is_visible(self, timeout=0):
            return False

    class Card:
        selected = False

        @property
        def first(self):
            return self

        def locator(self, _selector):
            return Hidden()

        async def is_visible(self, timeout=0):
            return True

        async def inner_text(self, timeout=0):
            return "Ship to home 17,49 €"

        async def evaluate(self, _script):
            return "yes" if self.selected else "no"

        async def click(self, timeout=0):
            self.selected = True

    class Page:
        def __init__(self):
            self.card = Card()

        def locator(self, selector):
            return self.card if selector == "[data-testid='pickup-option-home']" else Hidden()

        async def wait_for_timeout(self, _milliseconds):
            return None

    async def summary(_page, **_kwargs):
        return CheckoutSummary(shipping_cents=455, total_cents=840, currency="EUR")

    monkeypatch.setattr(mac_agent, "_read_summary", summary)
    monkeypatch.setattr(mac_agent, "_human_pause_ms", lambda: 0)
    ok, note, seen = run(mac_agent._select_home_delivery(Page()))
    assert ok and "radio" in note and seen.shipping_cents == 455


# ---------------------------------------------------------------- cooldown-стан


def test_no_state_file_means_no_cooldown():
    assert mac_agent._block_cooldown_left() == 0.0
    assert mac_agent._block_cooldown_left("test1") == 0.0


def test_block_sets_global_and_account_cooldown_as_json(tmp_path):
    mac_agent._mark_blocked("test1")
    state = json.loads((tmp_path / "state.json").read_text())
    assert set(state) == {"global_until", "accounts"} and "test1" in state["accounts"]
    assert 3 * 3600 - 5 < mac_agent._block_cooldown_left("test1") <= 3 * 3600
    assert mac_agent._block_cooldown_left() > 0  # global: every account is held back
    assert mac_agent._block_cooldown_left("other") > 0


def test_account_cooldown_outlasts_an_expired_global_one(tmp_path):
    now = time.time()
    (tmp_path / "state.json").write_text(json.dumps({"global_until": now - 10, "accounts": {"test1": now + 600}}))
    assert mac_agent._block_cooldown_left() == 0.0
    assert mac_agent._block_cooldown_left("other") == 0.0
    assert 590 < mac_agent._block_cooldown_left("test1") <= 600


def test_old_single_number_file_is_read_as_a_global_cooldown(tmp_path):
    (tmp_path / "state.json").write_text(str(time.time() + 900))
    assert 890 < mac_agent._block_cooldown_left("anyone") <= 900


@pytest.mark.parametrize("junk", ["", "not json", "[1, 2]", '{"global_until": "x"}', "null"])
def test_corrupt_state_file_never_raises_and_means_no_cooldown(tmp_path, junk):
    (tmp_path / "state.json").write_text(junk)
    assert mac_agent._block_cooldown_left("test1") == 0.0
    mac_agent._mark_blocked("test1")  # and can be rewritten
    assert mac_agent._block_cooldown_left("test1") > 0


def test_expired_account_entries_are_pruned_on_the_next_block(tmp_path):
    now = time.time()
    (tmp_path / "state.json").write_text(json.dumps({"global_until": 0, "accounts": {"old": now - 5}}))
    mac_agent._mark_blocked("new")
    assert set(json.loads((tmp_path / "state.json").read_text())["accounts"]) == {"new"}


def test_a_shorter_block_never_shortens_the_global_cooldown(tmp_path):
    far = time.time() + 10 * 3600
    (tmp_path / "state.json").write_text(json.dumps({"global_until": far, "accounts": {}}))
    mac_agent._mark_blocked("test1")
    assert json.loads((tmp_path / "state.json").read_text())["global_until"] == far


def test_invalid_account_id_is_not_stored(tmp_path):
    mac_agent._mark_blocked("../evil")
    assert json.loads((tmp_path / "state.json").read_text())["accounts"] == {}


def test_legacy_file_is_migrated_once_and_only_when_still_active(tmp_path):
    (tmp_path / "legacy_block").write_text(str(time.time() + 1200))
    mac_agent._migrate_legacy_block()
    assert 1190 < mac_agent._block_cooldown_left("x") <= 1200
    (tmp_path / "state.json").unlink()
    (tmp_path / "legacy_block").write_text(str(time.time() - 100))
    mac_agent._migrate_legacy_block()
    assert not (tmp_path / "state.json").exists()


# ---------------------------------------------------------------- маршрут і кроки prepare


async def post_prepare(account="test1", secret=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.post(
            "/v1/prepare",
            json={"request_id": "req-00000001", "item_url": URL, "account_id": account, "domain": "vinted.fr"},
            headers={"X-Mac-Agent-Secret": secret},
        )


def test_prepare_in_cooldown_returns_blocked_without_touching_the_agent(monkeypatch):
    mac_agent._mark_blocked("test1")
    touched = []

    async def must_not_run(*a, **k):
        touched.append(1)
        raise AssertionError("agent.prepare must not run during the cooldown")

    monkeypatch.setattr(mac_agent.agent, "prepare", must_not_run)
    body = run(post_prepare("test1")).json()
    assert body["ok"] is False and body["code"] == "blocked" and "Chrome не відкривався" in body["message"]
    assert body["domain"] == "fr" and body["summary"] is None
    assert touched == []


def test_prepare_account_cooldown_does_not_hold_back_other_accounts_when_global_is_clear(tmp_path, monkeypatch):
    (tmp_path / "state.json").write_text(json.dumps({"global_until": 0, "accounts": {"test1": time.time() + 600}}))
    calls = []

    async def fake_prepare(payload):
        calls.append(payload.account_id)
        return mac_agent.PrepareResponse(ok=True, code="checkout_ready", message="ok")

    monkeypatch.setattr(mac_agent.agent, "prepare", fake_prepare)
    assert run(post_prepare("test1")).json()["code"] == "blocked"
    assert run(post_prepare("test2")).json()["code"] == "checkout_ready"
    assert calls == ["test2"]


def test_prepare_route_still_requires_the_secret():
    assert run(post_prepare(secret="wrong")).status_code == 401


def _blocked_call(monkeypatch, blocked: bool):
    async def fake_blocked(page):
        return blocked

    monkeypatch.setattr(mac_agent, "_careful_blocked", fake_blocked)
    agent = MacVintedAgent()
    trace = CheckoutTrace("req-00000001", kind="prepare")
    request = PrepareRequest(request_id="req-00000001", item_url=URL, account_id="test1", domain="vinted.fr")
    return run(agent._blocked_response(trace, object(), request, "fr"))


def test_blocked_page_stops_prepare_and_starts_the_cooldown(monkeypatch):
    response = _blocked_call(monkeypatch, True)
    assert response.ok is False and response.code == "blocked" and response.domain == "fr"
    assert mac_agent._block_cooldown_left("test1") > 0 and mac_agent._block_cooldown_left() > 0


def test_normal_page_does_not_start_a_cooldown(monkeypatch):
    assert _blocked_call(monkeypatch, False) is None
    assert mac_agent._block_cooldown_left("test1") == 0.0


# ---------------------------------------------------------------- паузи і дампи


def test_step_pause_is_between_half_a_second_and_two_by_default():
    values = {mac_agent._step_pause_ms() for _ in range(200)}
    assert min(values) >= 500 and max(values) <= 2000 and len(values) > 1


def test_step_pause_can_be_switched_off_or_capped(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_STEP_PAUSE_MAX_MS", "0")
    assert mac_agent._step_pause_ms() == 0
    monkeypatch.setenv("MAC_AGENT_STEP_PAUSE_MAX_MS", "300")
    assert all(0 < mac_agent._step_pause_ms() <= 300 for _ in range(50))


def test_step_pause_waits_on_the_page_only_when_enabled(monkeypatch):
    waited = []

    class P:
        async def wait_for_timeout(self, ms):
            waited.append(ms)

    run(mac_agent._step_pause(P()))
    assert len(waited) == 1 and 500 <= waited[0] <= 2000
    monkeypatch.setenv("MAC_AGENT_STEP_PAUSE_MAX_MS", "0")
    run(mac_agent._step_pause(P()))
    assert len(waited) == 1


class DumpPage:
    url = "https://www.vinted.fr/checkout?transaction_id=SECRET123"

    def __init__(self, rows=None, boom=None):
        self.rows, self.boom, self.calls = rows, boom, 0

    async def evaluate(self, js):
        self.calls += 1
        if self.boom:
            raise self.boom
        return self.rows


def test_dumps_are_silent_and_do_not_touch_the_page_without_debug(capsys):
    page = DumpPage(rows=[], boom=RuntimeError("must not be called"))
    run(mac_agent._dbg_summary_candidates(page))
    run(mac_agent._dbg_buttons(page, "x"))  # used to be ON by default
    assert page.calls == 0 and capsys.readouterr().out == ""


def test_summary_dump_prints_testids_and_amounts_but_not_the_url_query(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    rows = [{"testid": "order-total", "tag": "span", "children": 0, "amounts": ["14,70 €"], "masked_card": False}]
    run(mac_agent._dbg_summary_candidates(DumpPage(rows=rows)))
    out = capsys.readouterr().out
    assert "candidates=1" in out and "path=/checkout" in out and "order-total" in out and "14,70 €" in out
    assert "SECRET123" not in out and "transaction_id" not in out


def test_summary_dump_error_prints_only_the_exception_type(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    run(mac_agent._dbg_summary_candidates(DumpPage(boom=RuntimeError("do-not-print-me"))))
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "do-not-print-me" not in out
