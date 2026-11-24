"""B5: усі коди prepare мають окрему гілку, статус акаунта й повідомлення (фейковий агент)."""
import asyncio
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402
import vinted_actor  # noqa: E402
import vinted_checkout_codes as codes  # noqa: E402
from fake_mac_agent import SECRET, FakeAgent  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT = 111
ITEM = "https://www.vinted.fr/items/123-example"
CONTRACT_PREPARE_CODES = [
    "checkout_ready", "login_required", "checkout_incomplete", "item_unavailable",
    "buy_not_found", "datadome_challenge", "blocked", "profile_busy", "delivery_not_set",
    "pay_screen_not_found", "browser_error",
]
SERVER_CODES = ["account_missing", "account_login_required", "blocked_cooldown", "agent_unreachable", "agent_auth",
                "agent_unconfigured", "agent_error", "bad_request"]


@pytest.fixture()
def db(tmp_path):
    p = str(tmp_path / "accounts.db")
    sessions_db.init_db(p)
    va.init_db(p)
    va.ensure_account(CHAT, "vinted.fr", db_path=p)
    va.apply_agent_code("c111", "vinted.fr", "ok", db_path=p)
    return p


@pytest.fixture()
def agent(monkeypatch):
    a = FakeAgent().start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", a.url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.setattr(vinted_actor, "PROFILE_BUSY_RETRY_DELAY_S", 0.0)
    yield a
    a.stop()


def prep(db, **kw):
    kw.setdefault("chat_id", CHAT)
    return asyncio.run(vinted_actor._prepare_checkout_on_mac(
        item_url=ITEM, domain="fr", checkout_id="5", db_path=db, **kw))


# ---- таблиця кодів ----

@pytest.mark.parametrize("code", CONTRACT_PREPARE_CODES + SERVER_CODES)
def test_every_code_has_a_message(code):
    info = codes.describe_prepare(code)
    assert info.message and info.code == code


def test_recoverable_and_relogin_flags():
    assert codes.describe_prepare("login_required").relogin
    assert codes.describe_prepare("login_required").recoverable
    assert codes.describe_prepare("account_login_required").relogin
    assert codes.describe_prepare("account_login_required").recoverable
    assert not codes.describe_prepare("account_missing").recoverable is False
    assert codes.describe_prepare("datadome_challenge").human_retry
    for c in ("item_unavailable", "buy_not_found", "pay_screen_not_found", "browser_error"):
        assert not codes.describe_prepare(c).recoverable
    assert codes.describe_prepare("delivery_not_set").recoverable
    assert codes.describe_prepare("blocked").recoverable  # повтор пізніше, не зараз


def test_incomplete_message_uses_summary():
    both = codes.describe_prepare("checkout_incomplete", summary={"address_present": False, "card_present": False})
    assert "адреси і картки" in both.message
    card = codes.describe_prepare("checkout_incomplete", summary={"address_present": True, "card_present": False})
    assert "картки" in card.message and "адреси" not in card.message
    assert "адресу й картку" in codes.describe_prepare("checkout_incomplete").next_step


def test_unknown_code_falls_back_to_agent_message():
    assert codes.describe_prepare("brand_new", "щось нове").message == "щось нове"
    assert codes.describe_prepare("brand_new").message


def test_clean_summary_filters_types():
    raw = {"total_cents": 1999, "currency": "eur", "shipping_cents": True, "address_present": True,
           "card_present": 1, "card_last4": "4417", "delivery_label": " Ship to home ", "evil": "x"}
    assert codes.clean_summary(raw) == {"total_cents": 1999, "currency": "EUR",
                                        "address_present": True, "card_last4": "4417",
                                        "delivery_label": "Ship to home"}
    assert codes.clean_summary({"card_last4": "44171"}) is None
    assert codes.clean_summary("x") is None and codes.clean_summary(None) is None


# ---- шлях через фейковий агент ----

@pytest.mark.parametrize("code", [c for c in CONTRACT_PREPARE_CODES if c != "checkout_ready"])
def test_every_failure_code_maps_to_its_own_result(db, agent, code):
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": code, "message": "agent text"})
    res = prep(db)
    assert res.ok is False and res.code == code
    assert res.message == codes.describe_prepare(code).message


@pytest.mark.parametrize("code,status", [
    ("login_required", va.AWAITING_LOGIN),
    ("blocked", va.BLOCKED),
    ("datadome_challenge", va.NEEDS_HUMAN),
])
def test_status_changing_codes_update_account(db, agent, code, status):
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": code})
    prep(db)
    assert va.get_account("c111", "vinted.fr", db).status == status


@pytest.mark.parametrize("code", ["item_unavailable", "buy_not_found", "checkout_incomplete", "delivery_not_set",
                                   "pay_screen_not_found", "browser_error", "profile_busy"])
def test_other_codes_keep_logged_in(db, agent, code):
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": code})
    prep(db)
    assert va.get_account("c111", "vinted.fr", db).status == va.LOGGED_IN


def test_ready_returns_checkout_and_clean_summary(db, agent):
    agent.set("POST", "/v1/prepare", 200, {
        "ok": True, "code": "checkout_ready", "checkout_id": "co-9", "message": "Ready.",
        "summary": {"total_cents": 2150, "currency": "EUR", "shipping_cents": 350,
                    "address_present": True, "card_present": True, "card_last4": "4417",
                    "secret": "nope"}})
    res = prep(db)
    assert res.ok and res.checkout_id == "co-9" and res.local_browser and res.persistent_browser
    assert res.summary == {"total_cents": 2150, "currency": "EUR", "shipping_cents": 350,
                           "address_present": True, "card_present": True, "card_last4": "4417"}


def test_ready_without_checkout_id_is_an_error(db, agent):
    agent.set("POST", "/v1/prepare", 200, {"ok": True, "code": "checkout_ready"})
    res = prep(db)
    assert not res.ok and res.code == "agent_error"


def test_profile_busy_is_retried_exactly_once(db, agent):
    agent.set("POST", "/v1/prepare", 200, {"ok": False, "code": "profile_busy"})
    res = prep(db)
    assert res.code == "profile_busy" and agent.count("/v1/prepare") == 2


def test_profile_busy_then_ready(db, agent):
    agent.routes[("POST", "/v1/prepare")] = lambda body, n: (
        200, {"ok": False, "code": "profile_busy"} if n == 1
        else {"ok": True, "code": "checkout_ready", "checkout_id": "co-1"}, 0)
    res = prep(db)
    assert res.ok and agent.count("/v1/prepare") == 2


def test_agent_down_and_wrong_secret(db, agent, monkeypatch):
    monkeypatch.setenv("MAC_AGENT_SECRET", "wrong")
    res = prep(db)
    assert res.code == "agent_auth" and "секрет" in res.message
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    agent.stop()
    assert prep(db).code == "agent_unreachable"


def test_not_ok_without_code_is_agent_error(db, agent):
    agent.set("POST", "/v1/prepare", 200, {"ok": False})
    assert prep(db).code == "agent_error"


# ---- гейт стану акаунта на сервері ----

def test_gate_account_missing_makes_no_call(db, agent):
    res = asyncio.run(vinted_actor._prepare_checkout_on_mac(
        item_url=ITEM, domain="fr", checkout_id="5", chat_id=999, db_path=db))
    assert res.code == "account_missing" and agent.count("/v1/prepare") == 0


@pytest.mark.parametrize("status", [va.AWAITING_LOGIN, va.NEEDS_HUMAN, va.ERROR, va.LOGGING_IN])
def test_gate_not_logged_in_requires_login(db, agent, status):
    va.set_status("c111", "vinted.fr", status, db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": False})
    res = prep(db)
    assert res.code == "login_required" and agent.count("/v1/prepare") == 0
    assert agent.count("/v1/session/check") == 1


def test_stale_server_status_is_recovered_from_live_mac_session(db, agent):
    va.set_status("c111", "vinted.fr", va.NEEDS_HUMAN, db_path=db)
    agent.set("POST", "/v1/session/check", 200, {"ok": True, "code": "ok", "logged_in": True})
    agent.set("POST", "/v1/prepare", 200, {"ok": True, "code": "checkout_ready", "checkout_id": "co-1"})
    res = prep(db)
    assert res.ok and agent.count("/v1/session/check") == 1 and agent.count("/v1/prepare") == 1


def test_gate_blocked_cooldown_makes_no_call(db, agent):
    va.apply_agent_code("c111", "vinted.fr", "blocked", db_path=db)
    res = prep(db)
    assert res.code == "blocked_cooldown" and agent.count("/v1/prepare") == 0


def test_bad_region_and_missing_ids(db, agent):
    res = asyncio.run(vinted_actor._prepare_checkout_on_mac(
        item_url=ITEM, domain="xx", checkout_id="5", chat_id=CHAT, db_path=db))
    assert res.code == "bad_request"
    res = asyncio.run(vinted_actor._prepare_checkout_on_mac(
        item_url=ITEM, domain="fr", checkout_id="5", db_path=db))
    assert res.code == "bad_request" and agent.count("/v1/prepare") == 0


def test_test_account_id_can_be_used_explicitly(db, agent):
    va.ensure_account(CHAT, "vinted.fr", account_id="test1", db_path=db)
    va.apply_agent_code("test1", "vinted.fr", "ok", db_path=db)
    agent.set("POST", "/v1/prepare", 200, {"ok": True, "code": "checkout_ready", "checkout_id": "t"})
    res = asyncio.run(vinted_actor._prepare_checkout_on_mac(
        item_url=ITEM, domain="fr", checkout_id="5", account_id="test1", db_path=db))
    assert res.ok
    assert [b for m, p, b in agent.seen if p == "/v1/prepare"][0]["account_id"] == "test1"


# ---- регресія головної поломки: акаунт після Mac-входу не має blob ----

@pytest.mark.parametrize("user_sessions_flag", [None, "1", "0"])
def test_prepare_checkout_works_for_blobless_mac_account(db, agent, monkeypatch, user_sessions_flag):
    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    if user_sessions_flag is None:
        monkeypatch.delenv("MAC_AGENT_USER_SESSIONS", raising=False)
    else:
        monkeypatch.setenv("MAC_AGENT_USER_SESSIONS", user_sessions_flag)
    assert sessions_db.load_blob(CHAT, "vinted", "fr", KEY, db) is None  # blob порожній
    agent.set("POST", "/v1/prepare", 200, {"ok": True, "code": "checkout_ready", "checkout_id": "co-2"})
    res = asyncio.run(vinted_actor.prepare_checkout(CHAT, ITEM, KEY, db, checkout_id="5"))
    assert res.ok and res.checkout_id == "co-2"
    sent = [b for m, p, b in agent.seen if p == "/v1/prepare"][0]
    assert "storage_state" not in sent and sent["account_id"] == "c111" and sent["domain"] == "vinted.fr"


def test_cancel_goes_through_mac_client(agent, monkeypatch):
    monkeypatch.setenv("CHECKOUT_MODE", "local_playwright")
    agent.set("POST", "/v1/cancel/abc", 200, {"cancelled": True})
    asyncio.run(vinted_actor.cancel_checkout("abc"))
    assert agent.count("/v1/cancel/abc") == 1
