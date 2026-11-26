"""A5: /v1/pay. Головне: без обох прапорів Pay не натискається ніколи, а коли можна, то рівно один раз.

Лише фейкові сторінки: без Playwright, мережі й справжнього Vinted.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from checkout import mac_agent
from checkout.mac_agent import MacVintedAgent, PayRequest, profile_key

SECRET = "s3cret-for-tests"
PAY_BTN = "[data-testid='single-checkout-order-summary-purchase-button']"
TOTAL = "[data-testid='single-checkout-order-summary-total-to-pay-price']"
NO_ADDRESS = "[data-testid='empty-shipping-address-details']"
NO_CARD = "[data-testid='payment-card-add-button']"
CID = "req-00000001"
REQ = PayRequest(expected_total_cents=790, currency="EUR")


class FakeEl:
    def __init__(self, visible=True, enabled=True, text="", on_click=None, click_error=None):
        self.visible, self.enabled, self.text = visible, enabled, text
        self.on_click, self.click_error = on_click, click_error


class FakeLoc:
    def __init__(self, el, page, selector):
        self.el, self.page, self.selector = el, page, selector

    @property
    def first(self):
        return self

    async def _yield(self):
        if self.page.yield_in_calls:
            await asyncio.sleep(0)  # let another coroutine run, like a real browser round trip

    async def is_visible(self, timeout=0):
        await self._yield()
        return self.el.visible

    async def is_enabled(self, timeout=0):
        await self._yield()
        return self.el.enabled

    async def inner_text(self, timeout=0):
        return self.el.text

    async def click(self, timeout=0):
        if self.el.click_error:
            raise self.el.click_error
        self.page.clicks.append(self.selector)
        if self.el.on_click:
            self.el.on_click(self.page)


class FakeFrame:
    def __init__(self, url):
        self.url = url


class PayPage:
    def __init__(self, url="https://www.vinted.fr/checkout", total="7,90\u00a0€"):
        self.url = url
        self.clicks, self.frames, self.closed = [], [], False
        self.yield_in_calls = False
        self.els = {PAY_BTN: FakeEl(), TOTAL: FakeEl(text=total)}

    def is_closed(self):
        return self.closed

    def locator(self, selector):
        return FakeLoc(self.els.get(selector) or FakeEl(visible=False), self, selector)

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)


class FakeCtx:
    async def close(self):
        pass


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("MAC_AGENT_LOCK_WAIT_S", "0.2")
    monkeypatch.setenv("MAC_AGENT_PAY_WAIT_S", "0.05")
    monkeypatch.setenv("MAC_AGENT_PAY_OBSERVE_S", "0")
    for name in ("MAC_AGENT_ALLOW_PAY", "MAC_AGENT_PAY_DRY", "MAC_AGENT_PAY_3DS_RE", "MAC_AGENT_PAY_CONFIRM_RE",
                 "MAC_AGENT_DEBUG", "MAC_AGENT_SUMMARY_SEL_TOTAL", "MAC_AGENT_SUMMARY_SEL_SHIPPING",
                 "MAC_AGENT_SUMMARY_SEL_CARD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(mac_agent, "_BLOCK_FILE", tmp_path / "state.json")
    monkeypatch.setattr(mac_agent, "_PAY_3DS_RE", [])
    monkeypatch.setattr(mac_agent, "_PAY_CONFIRM_RE", [])
    monkeypatch.setattr(mac_agent, "agent", MacVintedAgent())


def run(coro):
    return asyncio.run(coro)


def real_click(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "1")
    monkeypatch.setenv("MAC_AGENT_PAY_DRY", "0")


def park(page, checkout_id=CID, domain="fr", account="test1"):
    key = profile_key(account, "vinted.fr")
    ctx = FakeCtx()
    mac_agent.agent._slots[key] = mac_agent._Slot(
        key, ctx, "parked", mac_agent.ParkedCheckout(checkout_id, domain, page, ctx, account)
    )
    return key


def pay(checkout_id=CID, request=REQ):
    return run(mac_agent.agent.pay(checkout_id, request))


# ---------------------------------------------------------------- прапори


def test_flags_parse_and_default_to_the_safe_side(monkeypatch):
    assert mac_agent._pay_allowed() is False and mac_agent._pay_dry() is True
    for value in ("1", "true", "YES"):
        monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", value)
        assert mac_agent._pay_allowed() is True
    for value in ("0", "", "no", "2", "maybe"):
        monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", value)
        assert mac_agent._pay_allowed() is False
    for value in ("0", "false", "No"):
        monkeypatch.setenv("MAC_AGENT_PAY_DRY", value)
        assert mac_agent._pay_dry() is False
    for value in ("1", "", "yes", "garbage"):
        monkeypatch.setenv("MAC_AGENT_PAY_DRY", value)
        assert mac_agent._pay_dry() is True


def test_without_allow_pay_nothing_is_looked_at_or_clicked(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_PAY_DRY", "0")  # even an explicit PAY_DRY=0 does not enable it
    page = PayPage()
    park(page)
    r = pay()
    assert r.code == "pay_disabled" and r.ok is False and page.clicks == []


def test_allow_pay_alone_is_a_dry_run_and_never_clicks(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "1")
    page = PayPage()
    park(page)
    for _ in range(3):
        r = pay()
        assert r.code == "would_click" and r.ok is False and r.total_cents == 790 and r.currency == "EUR"
    assert page.clicks == []
    assert CID not in mac_agent.agent._paid  # a dry run never uses up the checkout


def test_dry_run_prints_would_click(monkeypatch, capsys):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "1")
    park(PayPage())
    pay()
    assert "would click" in capsys.readouterr().out


# ---------------------------------------------------------------- рівно один клік


def test_real_click_happens_once_on_the_exact_button_and_ends_unverified(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    park(page)
    r = pay()
    assert page.clicks == [PAY_BTN]
    assert r.code == "pay_clicked_unverified" and r.ok is False and r.url_path == "/checkout"
    assert r.total_cents == 790 and r.currency == "EUR"
    again = pay()
    assert again.code == "already_paid" and page.clicks == [PAY_BTN]


def test_real_click_uses_supported_pay_button_fallback(monkeypatch):
    real_click(monkeypatch)
    fallback = "button[data-testid='checkout-pay-button']"
    page = PayPage()
    page.els[PAY_BTN] = FakeEl(visible=False)
    page.els[fallback] = FakeEl()
    park(page)
    result = pay()
    assert result.code == "pay_clicked_unverified" and page.clicks == [fallback]


def test_two_simultaneous_calls_click_only_once(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    page.yield_in_calls = True  # both calls get past the first "already paid" check before either clicks
    park(page)

    async def both():
        return await asyncio.gather(mac_agent.agent.pay(CID, REQ), mac_agent.agent.pay(CID, REQ))

    results = run(both())
    assert sorted(r.code for r in results) == ["already_paid", "pay_clicked_unverified"]
    assert page.clicks == [PAY_BTN]


def test_already_paid_is_reported_even_after_the_window_was_closed(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    park(page)

    async def go():
        first = await mac_agent.agent.pay(CID, REQ)
        await mac_agent.agent.cancel(CID)  # the window is gone
        return first, await mac_agent.agent.pay(CID, REQ)

    first, second = run(go())
    assert first.code == "pay_clicked_unverified" and second.code == "already_paid"
    assert page.clicks == [PAY_BTN]


def test_a_failed_click_still_blocks_a_second_one(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    page.els[PAY_BTN] = FakeEl(click_error=RuntimeError("detached"))
    park(page)
    r = pay()
    assert r.code == "pay_error" and "повторного кліку не буде" in r.message and "detached" not in r.message
    page.els[PAY_BTN] = FakeEl()
    assert pay().code == "already_paid" and page.clicks == []


def test_after_a_click_the_window_stays_open_with_a_fresh_ttl(monkeypatch):
    real_click(monkeypatch)
    park(PayPage())

    async def go():
        r = await mac_agent.agent.pay(CID, REQ)
        return r, set(mac_agent.agent._ttl_tasks), set(mac_agent.agent._slots)

    r, ttl_keys, slot_keys = run(go())
    assert r.code == "pay_clicked_unverified"
    assert ttl_keys == slot_keys == {profile_key("test1", "vinted.fr")}


# ---------------------------------------------------------------- перевірки перед кліком


def test_wrong_or_unknown_checkout_is_not_ready(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    park(page)
    assert pay("some-other-id").code == "not_ready"
    assert page.clicks == []


@pytest.mark.parametrize(
    "mutate,expected",
    [
        (lambda p: setattr(p, "closed", True), "not_ready"),
        (lambda p: setattr(p, "url", "https://www.vinted.fr/items/123"), "not_ready"),
        (lambda p: setattr(p, "url", "https://evil.example/checkout"), "not_ready"),
        (lambda p: setattr(p, "url", "https://www.vinted.de/checkout"), "not_ready"),
        (lambda p: p.els.__setitem__(NO_ADDRESS, FakeEl(visible=True)), "not_ready"),
        (lambda p: p.els.__setitem__(NO_CARD, FakeEl(visible=True)), "not_ready"),
        (lambda p: p.els.__setitem__(PAY_BTN, FakeEl(visible=False)), "not_ready"),
        (lambda p: p.els.__setitem__(PAY_BTN, FakeEl(enabled=False)), "not_ready"),
        (lambda p: p.els.__setitem__(TOTAL, FakeEl(text="")), "not_ready"),
        (lambda p: p.els.__setitem__(TOTAL, FakeEl(text="Gratuit")), "not_ready"),
        (lambda p: p.els.__setitem__(TOTAL, FakeEl(text="8,00\u00a0€")), "amount_mismatch"),
        (lambda p: p.els.__setitem__(TOTAL, FakeEl(text="7,90\u00a0£")), "amount_mismatch"),
        (lambda p: p.els.__setitem__("body", FakeEl(text="Accès temporairement limité")), "pay_error"),
    ],
)
def test_any_failed_precheck_means_no_click(monkeypatch, mutate, expected):
    real_click(monkeypatch)
    page = PayPage()
    mutate(page)
    park(page)
    r = pay()
    assert r.code == expected and r.ok is False
    assert page.clicks == [] and CID not in mac_agent.agent._paid
    assert "не натиснуто" in r.message


def test_amount_mismatch_reports_both_amounts_and_never_clicks(monkeypatch):
    real_click(monkeypatch)
    page = PayPage(total="9,99\u00a0€")
    park(page)
    r = pay()
    assert r.code == "amount_mismatch" and r.total_cents == 999
    assert "9.99" in r.message and "7.90" in r.message and page.clicks == []


def test_a_block_page_starts_the_cooldown(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    page.els["body"] = FakeEl(text="Accès temporairement limité")
    park(page)
    assert pay().code == "pay_error"
    assert mac_agent._block_cooldown_left("test1") > 0


# ---------------------------------------------------------------- після кліку: лише за правилами


def test_three_ds_is_reported_only_when_a_rule_says_so(monkeypatch):
    real_click(monkeypatch)
    monkeypatch.setenv("MAC_AGENT_PAY_3DS_RE", r"^acs\.bank\.example/")
    page = PayPage()

    def go_to_bank(p):
        p.url = "https://acs.bank.example/challenge?token=SECRET"

    page.els[PAY_BTN] = FakeEl(on_click=go_to_bank)
    park(page)
    r = pay()
    assert r.code == "three_ds_required" and r.ok is False
    assert r.url_path == "/challenge" and "SECRET" not in r.model_dump_json()


def test_three_ds_in_an_iframe_is_found_by_the_frame_url(monkeypatch):
    real_click(monkeypatch)
    monkeypatch.setenv("MAC_AGENT_PAY_3DS_RE", r"3ds\.psp\.example/")
    page = PayPage()
    page.els[PAY_BTN] = FakeEl(on_click=lambda p: p.frames.append(FakeFrame("https://3ds.psp.example/frame?x=1")))
    park(page)
    assert pay().code == "three_ds_required"


def test_confirmation_is_the_only_ok_true_and_needs_a_rule(monkeypatch):
    real_click(monkeypatch)
    monkeypatch.setenv("MAC_AGENT_PAY_CONFIRM_RE", r"vinted\.fr/.*/order/confirmed")
    page = PayPage()
    page.els[PAY_BTN] = FakeEl(on_click=lambda p: setattr(p, "url", "https://www.vinted.fr/transactions/order/confirmed?id=1"))
    park(page)
    r = pay()
    assert r.ok is True and r.code == "order_confirmed" and r.url_path == "/transactions/order/confirmed"


def test_without_rules_a_redirect_is_never_called_3ds_or_confirmed(monkeypatch):
    real_click(monkeypatch)
    page = PayPage()
    page.els[PAY_BTN] = FakeEl(on_click=lambda p: setattr(p, "url", "https://www.vinted.fr/transactions/order/confirmed"))
    park(page)
    r = pay()
    assert r.code == "pay_clicked_unverified" and r.ok is False and r.url_path == "/transactions/order/confirmed"


def test_an_invalid_rule_regex_is_ignored_not_fatal(monkeypatch):
    real_click(monkeypatch)
    monkeypatch.setenv("MAC_AGENT_PAY_3DS_RE", "([unclosed")
    park(PayPage())
    assert pay().code == "pay_clicked_unverified"


def test_debug_line_shows_path_and_frame_hosts_but_never_the_query(monkeypatch, capsys):
    real_click(monkeypatch)
    monkeypatch.setenv("MAC_AGENT_DEBUG", "1")
    page = PayPage(url="https://www.vinted.fr/checkout?transaction_id=SECRET123")
    page.frames = [FakeFrame("https://3ds.psp.example/x?card=SECRET456")]
    park(page)
    pay()
    out = capsys.readouterr().out
    assert "[dbg:pay] path=/checkout" in out and "3ds.psp.example" in out
    assert "SECRET123" not in out and "SECRET456" not in out


# ---------------------------------------------------------------- маршрут


def test_after_click_line_tells_whether_the_pay_button_is_still_there(monkeypatch, capsys):
    real_click(monkeypatch)
    page = PayPage(url="https://www.vinted.fr/checkout?transaction_id=SECRET123")
    park(page)
    r = pay()
    out = capsys.readouterr().out
    assert r.code == "pay_clicked_unverified"  # без правил вердикт не вигадується
    assert "[pay] after-click" in out and "pay_button_still_visible=True" in out
    assert "path=/checkout" in out and "SECRET123" not in out

    page2 = PayPage()
    page2.els[PAY_BTN] = FakeEl(on_click=lambda p: p.els.__setitem__(PAY_BTN, FakeEl(visible=False)))
    park(page2, checkout_id="req-00000002")
    pay("req-00000002")
    assert "pay_button_still_visible=False" in capsys.readouterr().out


# ---------------------------------------------------------------- маршрут


async def post(checkout_id=CID, body=None, secret=SECRET):
    transport = httpx.ASGITransport(app=mac_agent.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        return await client.post(
            f"/v1/pay/{checkout_id}",
            json=body or {"expected_total_cents": 790, "currency": "EUR"},
            headers={"X-Mac-Agent-Secret": secret},
        )


def test_route_requires_the_secret_and_a_valid_body():
    assert run(post(secret="wrong")).status_code == 401
    for body in ({"expected_total_cents": 0, "currency": "EUR"}, {"expected_total_cents": -5, "currency": "EUR"},
                 {"expected_total_cents": 790, "currency": "EU"}, {"currency": "EUR"}):
        assert run(post(body=body)).status_code == 422


def test_route_is_disabled_by_default_and_clicks_nothing():
    page = PayPage()
    park(page)
    body = run(post()).json()
    assert body["code"] == "pay_disabled" and body["ok"] is False and page.clicks == []


def test_route_dry_run_end_to_end(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "1")
    page = PayPage()
    park(page)
    body = run(post()).json()
    assert body["code"] == "would_click" and body["total_cents"] == 790 and page.clicks == []
    wrong = run(post(body={"expected_total_cents": 100, "currency": "EUR"})).json()
    assert wrong["code"] == "amount_mismatch"


def test_route_rejects_an_oversized_checkout_id(monkeypatch):
    monkeypatch.setenv("MAC_AGENT_ALLOW_PAY", "1")
    body = run(post(checkout_id="x" * 200)).json()
    assert body["code"] == "not_ready" and "Невірний checkout_id" in body["message"]
