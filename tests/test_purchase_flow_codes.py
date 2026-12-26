"""B5: що бачить клієнт у Telegram для кожного результату prepare (інтеграція з фейковим агентом)."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("telegram")

import purchase_handlers  # noqa: E402
import purchase_intents  # noqa: E402
import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_actor  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
BUYER = 111
GROUP = -100500
ITEM = "https://www.vinted.fr/items/123-example"


class FakeBot:
    def __init__(self):
        self.edits, self.sends = [], []

    async def edit_message_text(self, **kw):
        self.edits.append(kw)

    async def send_message(self, **kw):
        self.sends.append(kw)
        return SimpleNamespace(message_id=1)

    @property
    def last(self):
        return (self.edits or self.sends)[-1]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    accounts = str(tmp_path / "accounts.db")
    intents = str(tmp_path / "intents.db")
    sessions_db.init_db(accounts)
    va.init_db(accounts)
    purchase_intents.init_db(intents)
    va.ensure_account(BUYER, "vinted.fr", db_path=accounts)
    va.apply_agent_code("c111", "vinted.fr", "ok", db_path=accounts)
    cfg = SimpleNamespace(
        accounts_encryption_key=KEY, accounts_db_path=accounts,
        purchase_intents_db_path=intents, checkout_prefs_db_path=str(tmp_path / "prefs.db"),
        checkout_metrics_db_path=str(tmp_path / "metrics.db"), owner_chat_id=BUYER,
        owner_client_chat_id=None, access_db_path=str(tmp_path / "access.db"))
    agent = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    monkeypatch.setattr(vinted_actor, "PROFILE_BUSY_RETRY_DELAY_S", 0.0)
    bot = FakeBot()
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"config": cfg}), bot=bot)
    iid = purchase_intents.create_offered(
        platform="vinted", item_id="123", title="Jacket", price=19.5, currency="EUR",
        url=ITEM, posted_chat_id=GROUP, db_path=intents)
    purchase_intents.mark_awaiting_confirm(iid, BUYER, intents)
    yield cfg, agent, ctx, bot, iid
    agent.stop()


def run_prep(env, status_chat=BUYER):
    cfg, agent, ctx, bot, iid = env
    intent = purchase_intents.get_intent(iid, cfg.purchase_intents_db_path)
    asyncio.run(purchase_handlers._run_vinted_prep(
        ctx, chat_id=BUYER, intent=intent, status_chat_id=status_chat, status_message_id=7))
    return purchase_intents.get_intent(iid, cfg.purchase_intents_db_path).status, bot.last


def buttons(kw):
    markup = kw.get("reply_markup")
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


def test_ready_marks_confirmed(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": True, "code": "checkout_ready", "checkout_id": str(iid),
                                           "message": "Ready."})
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_CONFIRMED and "Checkout готовий" in kw["text"]


def test_login_required_in_dm_offers_relogin_and_keeps_intent_alive(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "login_required"})
    status, kw = run_prep(env, status_chat=BUYER)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM
    assert "застаріла" in kw["text"] and "Повторити вхід" in kw["text"] + "".join(
        b.text for r in kw["reply_markup"].inline_keyboard for b in r)
    assert buttons(kw) == ["account:vinted:retry:fr"]
    assert va.get_account("c111", "vinted.fr", cfg.accounts_db_path).status == va.AWAITING_LOGIN


def test_login_required_in_group_has_text_only(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "login_required"})
    status, kw = run_prep(env, status_chat=GROUP)
    assert buttons(kw) == [] and "Мої акаунти" in kw["text"]


def test_second_click_after_failed_login_is_gated_without_mac_call(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "login_required"})
    run_prep(env)
    calls = agent.count("/v1/prepare")
    # Second click: the session is checked on the Mac first, with no new checkout started.
    agent.set("POST", "/v1/session/check", 200,
              {"ok": True, "code": "ok", "logged_in": False})
    status, kw = run_prep(env)
    assert agent.count("/v1/prepare") == calls
    assert agent.count("/v1/session/check") == 1
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM


@pytest.mark.parametrize("summary,expect", [
    ({"address_present": False, "card_present": True}, "адреси"),
    ({"address_present": True, "card_present": False}, "картки"),
])
def test_checkout_incomplete_tells_what_is_missing(env, summary, expect):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "checkout_incomplete", "summary": summary})
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM
    assert f"бракує {expect}" in kw["text"] and "сайті Vinted" in kw["text"]


def test_blocked_keeps_intent_without_buttons_and_blocks_account(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "blocked"})
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM and buttons(kw) == []
    assert "3 годин" in kw["text"]
    assert va.get_account("c111", "vinted.fr", cfg.accounts_db_path).status == va.BLOCKED


def test_datadome_offers_human_retry_and_cancel(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "datadome_challenge"})
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM
    assert buttons(kw) == [f"buy:retry:{iid}", f"buy:no:{iid}"]


@pytest.mark.parametrize("code", ["item_unavailable", "buy_not_found", "pay_screen_not_found", "browser_error"])
def test_final_failures_mark_failed(env, code):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": code})
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_FAILED and buttons(kw) == []


def test_profile_busy_retries_once_then_stays_recoverable(env):
    cfg, agent, ctx, bot, iid = env
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "profile_busy"})
    status, kw = run_prep(env)
    assert agent.count("/v1/prepare") == 2
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM and "через хвилину" in kw["text"]


def test_mac_down_is_recoverable(env):
    cfg, agent, ctx, bot, iid = env
    agent.stop()
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM and "Mac недоступний" in kw["text"]


def test_delivery_guard_keeps_intent_alive_and_shows_observed_total(env):
    cfg, agent, _ctx, _bot, _iid = env
    agent.set("POST", "/v1/prepare", 200, {
        "ok": False, "code": "delivery_not_set",
        "summary": {"total_cents": 2150, "shipping_cents": 350, "currency": "EUR"},
    })
    status, kw = run_prep(env)
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM
    assert "Побачена сума в checkout: <b>21.50 EUR</b>" in kw["text"]
    assert "Доставка" in kw["text"] or "достав" in kw["text"]


def test_operator_buyer_chat_label_uses_resolved_buyer_for_old_intent(env):
    cfg, _agent, _ctx, _bot, iid = env
    intent = purchase_intents.get_intent(iid, cfg.purchase_intents_db_path)
    assert intent.requester_chat_id == BUYER
    assert purchase_handlers._operator_buyer_chat_label(cfg, intent, 777) == "777"

    # A legacy intent without requester still has a meaningful owner fallback.
    purchase_intents.create_offered(
        platform="vinted", item_id="old", title="Old", price=1, currency="EUR",
        url=ITEM, posted_chat_id=GROUP, db_path=cfg.purchase_intents_db_path,
    )
    old = purchase_intents.get_intent(iid + 1, cfg.purchase_intents_db_path)
    assert old is not None and old.requester_chat_id is None
    assert purchase_handlers._operator_buyer_chat_label(cfg, old) == str(BUYER)


def test_account_not_connected(env):
    cfg, agent, ctx, bot, iid = env
    va.delete_account(BUYER, "vinted.fr", db_path=cfg.accounts_db_path)
    status, kw = run_prep(env)
    assert agent.count("/v1/prepare") == 0 and "не підключено" in kw["text"]
    assert status == purchase_intents.STATUS_AWAITING_CONFIRM


def test_no_prefs_block_and_no_residential_text_in_local_mode(env):
    cfg, agent, ctx, bot, iid = env
    intent = purchase_intents.get_intent(iid, cfg.purchase_intents_db_path)
    assert purchase_handlers._prefs_status_block(cfg, BUYER, intent) == ""
