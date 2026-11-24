"""B6: підтвердження оплати: сума, ідемпотентність, кожен код pay(), захист від повтору."""
import asyncio
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("telegram")

import purchase_handlers  # noqa: E402
import purchase_intents as pi  # noqa: E402
import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_actor  # noqa: E402
import vinted_checkout_codes as codes  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
BUYER = 111
ITEM = "https://www.vinted.fr/items/123-example"
CO = "co-9"
READY = {"ok": True, "code": "checkout_ready", "checkout_id": CO, "message": "Ready.",
         "summary": {"total_cents": 2150, "currency": "EUR", "shipping_cents": 350,
                     "address_present": True, "card_present": True, "card_last4": "4417"},
         "pay_armed": True}
PAY_CODES = ["order_confirmed", "pay_clicked_unverified", "amount_mismatch", "not_ready",
             "already_paid", "three_ds_required", "pay_error", "pay_disabled"]


class FakeBot:
    def __init__(self):
        self.edits, self.sends = [], []

    async def edit_message_text(self, **kw):
        self.edits.append(kw)

    async def send_message(self, **kw):
        self.sends.append(kw)
        return SimpleNamespace(message_id=1)


class FakeQuery:
    def __init__(self, data, chat_id=BUYER, message_id=7):
        self.data = data
        self.message = SimpleNamespace(chat_id=chat_id, message_id=message_id, message_thread_id=None)
        self.answers, self.edits = [], []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, **kw):
        self.edits.append((text, kw))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    accounts = str(tmp_path / "accounts.db")
    intents = str(tmp_path / "intents.db")
    sessions_db.init_db(accounts)
    va.init_db(accounts)
    pi.init_db(intents)
    va.ensure_account(BUYER, "vinted.fr", db_path=accounts)
    va.apply_agent_code("c111", "vinted.fr", "ok", db_path=accounts)
    cfg = SimpleNamespace(
        accounts_encryption_key=KEY, accounts_db_path=accounts, purchase_intents_db_path=intents,
        checkout_prefs_db_path=str(tmp_path / "p.db"), checkout_metrics_db_path=str(tmp_path / "m.db"),
        owner_chat_id=BUYER, owner_client_chat_id=None)
    agent = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", agent.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    monkeypatch.setenv("VINTED_PAY_ON_CONFIRM", "1")
    # Never let a developer's real buyer binding leak into this isolated
    # fake-agent scenario: it would make the retry inspect a different
    # account and return no_account before it reaches /v1/session/check.
    monkeypatch.delenv("VINTED_BUYER_CHAT_ID", raising=False)
    monkeypatch.setattr(vinted_actor, "PROFILE_BUSY_RETRY_DELAY_S", 0.0)
    bot = FakeBot()
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"config": cfg}), bot=bot)
    iid = pi.create_offered(platform="vinted", item_id="123", title="Jacket", price=19.5,
                            currency="EUR", url=ITEM, posted_chat_id=-100, db_path=intents)
    pi.mark_awaiting_confirm(iid, BUYER, intents)
    agent.set("POST", "/v1/prepare", 200, READY)
    agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": True, "code": "order_confirmed"})
    yield SimpleNamespace(cfg=cfg, agent=agent, ctx=ctx, bot=bot, iid=iid, db=intents)
    agent.stop()


def intent(e):
    return pi.get_intent(e.iid, e.db)


async def _prep(e):
    await purchase_handlers._run_vinted_prep(
        e.ctx, chat_id=BUYER, intent=intent(e), status_chat_id=BUYER, status_message_id=7)


async def _press(e, data, user=BUYER):
    q = FakeQuery(data)
    update = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=user))
    await purchase_handlers.purchase_callback(update, e.ctx)
    tasks = list(e.ctx.application.bot_data.get("vinted_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks)
    return q


def run(coro):
    return asyncio.run(coro)


def last_text(e):
    return (e.bot.edits or e.bot.sends)[-1]["text"]


def last_buttons(e):
    m = (e.bot.edits or e.bot.sends)[-1].get("reply_markup")
    return [b.callback_data for r in m.inline_keyboard for b in r] if m else []


# ---- підготовка: сума й кнопка ----

def test_ready_saves_checkout_and_shows_total_and_pay_button(env):
    run(_prep(env))
    it = intent(env)
    assert (it.status, it.checkout_id, it.expected_total_cents, it.expected_currency) == (
        pi.STATUS_CONFIRMED, CO, 2150, "EUR")
    text = last_text(env)
    assert "21.50 EUR" in text and "доставка 3.50 EUR" in text and "…4417" in text
    assert "Регіон: Vinted FR" in text and "адреса підтверджена" in text
    assert last_buttons(env) == [f"buy:pay:{env.iid}", f"buy:no:{env.iid}"]


def test_ready_shows_selected_delivery_without_exposing_address(env):
    env.agent.set(
        "POST",
        "/v1/prepare",
        200,
        {**READY, "summary": {**READY["summary"], "delivery_label": "Ship to pick-up point"}},
    )
    run(_prep(env))
    text = last_text(env)
    assert "Спосіб доставки: Ship to pick-up point" in text
    assert "адреса підтверджена" in text


def test_ready_without_total_has_no_pay_button(env):
    env.agent.set("POST", "/v1/prepare", 200, {**READY, "summary": {"card_present": True}})
    run(_prep(env))
    assert last_buttons(env) == [f"buy:no:{env.iid}"] and "не повернув суму" in last_text(env)
    assert intent(env).expected_total_cents is None


def test_ready_with_flag_off_says_pay_manually(env, monkeypatch):
    monkeypatch.setenv("VINTED_PAY_ON_CONFIRM", "0")
    run(_prep(env))
    assert "VINTED_PAY_ON_CONFIRM=0" in last_text(env)


def test_unarmed_mac_hides_pay_button_and_explains_why(env):
    env.agent.set("POST", "/v1/prepare", 200, {**READY, "pay_armed": False})
    run(_prep(env))
    assert last_buttons(env) == [f"buy:no:{env.iid}"]
    assert "безпечному режимі" in last_text(env)


def test_agent_checkout_id_need_not_equal_intent_id(env):
    run(_prep(env))
    assert intent(env).status == pi.STATUS_CONFIRMED and CO != str(env.iid)


# ---- прапорець і основний сценарій ----

def test_flag_off_pay_button_does_nothing(env, monkeypatch):
    run(_prep(env))
    monkeypatch.setenv("VINTED_PAY_ON_CONFIRM", "0")
    q = run(_press(env, f"buy:pay:{env.iid}"))
    assert "вимкнена" in q.answers[0][0] and env.agent.count(f"/v1/pay/{CO}") == 0
    assert intent(env).pay_attempted_at is None


async def _pay_scenario(e):
    await _prep(e)
    return await _press(e, f"buy:pay:{e.iid}")


def test_pay_happy_path_sends_confirmed_amount_once(env):
    run(_pay_scenario(env))
    it = intent(env)
    assert it.status == pi.STATUS_PAID and it.pay_code == "order_confirmed" and it.pay_attempted_at
    body = [b for m, p, b in env.agent.seen if p == f"/v1/pay/{CO}"]
    assert body == [{"expected_total_cents": 2150, "currency": "EUR"}]
    assert "підтвердив замовлення" in last_text(env) and last_buttons(env) == []


def test_double_click_pays_exactly_once(env):
    async def scenario():
        await _prep(env)
        return await asyncio.gather(_press(env, f"buy:pay:{env.iid}"), _press(env, f"buy:pay:{env.iid}"))

    run(scenario())
    assert env.agent.count(f"/v1/pay/{CO}") == 1


def test_press_after_paid_does_nothing(env):
    async def scenario():
        await _pay_scenario(env)
        return await _press(env, f"buy:pay:{env.iid}")

    q = run(scenario())
    assert env.agent.count(f"/v1/pay/{CO}") == 1 and q.answers[-1][1] is True


def test_other_user_cannot_confirm(env):
    async def scenario():
        await _prep(env)
        return await _press(env, f"buy:pay:{env.iid}", user=999)

    q = run(scenario())
    assert env.agent.count(f"/v1/pay/{CO}") == 0 and "лише той" in q.answers[0][0]


def test_human_challenge_retry_checks_mac_session_before_preparing(env):
    """A human retry must reconcile needs_human instead of being blocked by it."""
    async def scenario():
        env.agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "datadome_challenge"})
        await _prep(env)
        assert va.get_account("c111", "vinted.fr", env.cfg.accounts_db_path).status == va.NEEDS_HUMAN
        env.agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": True})
        env.agent.set("POST", "/v1/prepare", 200, READY)
        return await _press(env, f"buy:retry:{env.iid}")

    q = run(scenario())
    assert env.agent.count("/v1/session/check") == 1
    assert env.agent.count("/v1/prepare") == 2
    assert intent(env).status == pi.STATUS_CONFIRMED
    assert q.answers[0][0] == "Перевіряю сесію у Chrome на Mac…"


# ---- кожен код pay() ----

@pytest.mark.parametrize("code,status,released", [
    ("order_confirmed", pi.STATUS_PAID, False),
    ("already_paid", pi.STATUS_PAID, False),
    ("pay_clicked_unverified", pi.STATUS_PAY_UNVERIFIED, False),
    ("pay_error", pi.STATUS_PAY_UNVERIFIED, False),
    ("three_ds_required", pi.STATUS_THREE_DS, False),
    ("amount_mismatch", pi.STATUS_CONFIRMED, True),
    ("not_ready", pi.STATUS_AWAITING_CONFIRM, True),
    ("pay_disabled", pi.STATUS_CONFIRMED, True),
])
def test_pay_code_outcomes(env, code, status, released):
    env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": code == "order_confirmed", "code": code})
    run(_pay_scenario(env))
    it = intent(env)
    assert it.status == status and it.pay_code == code
    assert (it.pay_attempted_at is None) is released
    assert last_text(env)


@pytest.mark.parametrize("code", ["pay_clicked_unverified", "pay_error"])
def test_unverified_warns_not_to_pay_twice(env, code):
    env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": False, "code": code})
    run(_pay_scenario(env))
    assert "не оплачуйте вдруге" in last_text(env)


def test_amount_mismatch_can_be_retried_and_offers_cancel(env):
    async def scenario():
        env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": False, "code": "amount_mismatch"})
        await _pay_scenario(env)
        first_buttons = last_buttons(env)
        env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": True, "code": "order_confirmed"})
        await _press(env, f"buy:pay:{env.iid}")
        return first_buttons

    buttons = run(scenario())
    assert buttons == [f"buy:no:{env.iid}"] and intent(env).status == pi.STATUS_PAID
    assert env.agent.count(f"/v1/pay/{CO}") == 2  # перший раз клік не виконувався


def test_mac_down_before_send_releases_attempt(env):
    async def scenario():
        await _prep(env)
        env.agent.stop()
        return await _press(env, f"buy:pay:{env.iid}")

    run(scenario())
    it = intent(env)
    assert it.status == pi.STATUS_CONFIRMED and it.pay_attempted_at is None
    assert "Нічого не списано" in last_text(env)


def test_ambiguous_failure_is_never_retried(env, monkeypatch):
    monkeypatch.setattr(purchase_handlers.mac_client, "pay",
                        lambda *a, **k: {"ok": False, "code": "agent_unreachable", "maybe_sent": True})
    run(_pay_scenario(env))
    it = intent(env)
    assert it.status == pi.STATUS_PAY_UNVERIFIED and it.pay_attempted_at
    assert "не оплачуйте вдруге" in last_text(env)


def test_unknown_pay_code_is_treated_as_unverified(env):
    env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": False, "code": "brand_new"})
    run(_pay_scenario(env))
    assert intent(env).status == pi.STATUS_PAY_UNVERIFIED


def test_ok_without_code_is_not_trusted_as_paid(env):
    env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": True})
    run(_pay_scenario(env))
    assert intent(env).status == pi.STATUS_PAY_UNVERIFIED


# ---- скасування ----

def test_cancel_uses_saved_checkout_id(env):
    env.agent.set("POST", f"/v1/cancel/{CO}", 200, {"cancelled": True})

    async def scenario():
        await _prep(env)
        return await _press(env, f"buy:no:{env.iid}")

    run(scenario())
    assert env.agent.count(f"/v1/cancel/{CO}") == 1 and intent(env).status == pi.STATUS_CANCELLED


@pytest.mark.parametrize("code", ["order_confirmed", "pay_clicked_unverified", "three_ds_required"])
def test_cancel_refused_after_payment_started(env, code):
    env.agent.set("POST", f"/v1/pay/{CO}", 200, {"ok": code == "order_confirmed", "code": code})
    env.agent.set("POST", f"/v1/cancel/{CO}", 200, {"cancelled": True})

    async def scenario():
        await _pay_scenario(env)
        return await _press(env, f"buy:no:{env.iid}")

    q = run(scenario())
    assert env.agent.count(f"/v1/cancel/{CO}") == 0 and q.answers[-1][1] is True
    assert intent(env).status != pi.STATUS_CANCELLED


# ---- purchase_intents: міграція й claim ----

def test_migration_adds_columns_to_old_schema(tmp_path):
    db = str(tmp_path / "old.db")
    with sqlite3.connect(db) as c:
        c.execute("""CREATE TABLE purchase_intents (id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL,
            item_id TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', price REAL NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', seller_hint TEXT NOT NULL DEFAULT '',
            posted_chat_id INTEGER NOT NULL DEFAULT 0, requester_chat_id INTEGER, status TEXT NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
        c.execute("INSERT INTO purchase_intents (platform,item_id,status,created_at,updated_at) VALUES ('vinted','1','offered',1,1)")
    pi.init_db(db)
    pi.init_db(db)  # ідемпотентно
    it = pi.get_intent(1, db)
    assert it.status == "offered" and it.checkout_id == "" and it.expected_total_cents is None
    assert it.pay_attempted_at is None


def test_claim_requires_saved_checkout_and_is_single_use(tmp_path):
    db = str(tmp_path / "i.db")
    iid = pi.create_offered(platform="vinted", item_id="1", title="", price=1, currency="EUR",
                            url="u", posted_chat_id=1, db_path=db)
    pi.mark_confirmed(iid, db)
    assert pi.claim_pay(iid, db) is False  # суму не збережено
    pi.save_checkout(iid, "co", 100, "eur", db)
    assert pi.get_intent(iid, db).expected_currency == "EUR"
    assert pi.claim_pay(iid, db) is True and pi.claim_pay(iid, db) is False
    pi.release_pay(iid, pi.STATUS_CONFIRMED, "pay_disabled", db)
    assert pi.claim_pay(iid, db) is True


def test_claim_is_atomic_across_threads(tmp_path):
    db = str(tmp_path / "i.db")
    iid = pi.create_offered(platform="vinted", item_id="1", title="", price=1, currency="EUR",
                            url="u", posted_chat_id=1, db_path=db)
    pi.mark_confirmed(iid, db)
    pi.save_checkout(iid, "co", 100, "EUR", db)
    wins = []
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        wins.append(pi.claim_pay(iid, db))

    ts = [threading.Thread(target=worker) for _ in range(12)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert wins.count(True) == 1


def test_save_checkout_resets_previous_attempt(tmp_path):
    db = str(tmp_path / "i.db")
    iid = pi.create_offered(platform="vinted", item_id="1", title="", price=1, currency="EUR",
                            url="u", posted_chat_id=1, db_path=db)
    pi.mark_confirmed(iid, db)
    pi.save_checkout(iid, "co1", 100, "EUR", db)
    pi.claim_pay(iid, db)
    pi.release_pay(iid, pi.STATUS_AWAITING_CONFIRM, "not_ready", db)
    pi.save_checkout(iid, "co2", 250, "EUR", db)
    it = pi.get_intent(iid, db)
    assert (it.checkout_id, it.expected_total_cents, it.pay_attempted_at) == ("co2", 250, None)


# ---- таблиця кодів і клавіатура ----

@pytest.mark.parametrize("code", PAY_CODES + ["agent_auth", "agent_unconfigured", "bad_request"])
def test_every_pay_code_has_info(code):
    info = codes.describe_pay(code)
    assert info.message and info.status


def test_describe_pay_maybe_sent_logic():
    assert codes.describe_pay("agent_unreachable", False).release is True
    assert codes.describe_pay("agent_unreachable", True).release is False
    assert codes.describe_pay("whatever").status == "pay_unverified"


def test_keyboard_pay_button_only_when_can_pay():
    kb = lambda **k: [b.callback_data for r in purchase_handlers._pay_keyboard(
        "", ITEM, intent_id=5, persistent_browser=True, local_browser=True, **k).inline_keyboard for b in r]
    assert kb() == ["buy:no:5"]
    assert kb(can_pay=True) == ["buy:pay:5", "buy:no:5"]


def test_claim_stays_closed_even_if_status_is_forced_back(tmp_path):
    """Інваріант: pay_attempted_at сам по собі блокує повторну оплату, незалежно від статусу."""
    db = str(tmp_path / "i.db")
    iid = pi.create_offered(platform="vinted", item_id="1", title="", price=1, currency="EUR",
                            url="u", posted_chat_id=1, db_path=db)
    pi.mark_confirmed(iid, db)
    pi.save_checkout(iid, "co", 100, "EUR", db)
    assert pi.claim_pay(iid, db) is True
    pi.mark_confirmed(iid, db)  # хтось повернув статус: оплата все одно вже запускалась
    assert pi.claim_pay(iid, db) is False
