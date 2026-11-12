import sqlite3
import sys
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sessions_db  # noqa: E402
import vinted_accounts_db as va  # noqa: E402

KEY = Fernet.generate_key().decode()
CHAT = 111
DOM = "vinted.fr"


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "accounts.db")
    sessions_db.init_db(path)
    va.init_db(path)
    return path


def test_migration_idempotent(db):
    va.init_db(db)
    va.init_db(db)
    va.ensure_account(CHAT, DOM, db_path=db)
    va.ensure_account(CHAT, DOM, db_path=db)
    assert len(va.list_accounts(CHAT, db)) == 1


def test_ensure_account_defaults(db):
    acc = va.ensure_account(CHAT, DOM, db_path=db)
    assert acc.account_id == "c111" and acc.status == va.AWAITING_LOGIN and acc.attempts == 0


@pytest.mark.parametrize("bad", ["", "a b", "../x", "x" * 41])
def test_bad_account_id(db, bad):
    with pytest.raises(ValueError):
        va.ensure_account(CHAT, DOM, account_id=bad, db_path=db)


def test_bad_domain(db):
    with pytest.raises(ValueError):
        va.ensure_account(CHAT, "evil.com", db_path=db)


@pytest.mark.parametrize(
    "code,status",
    [
        ("ok", va.LOGGED_IN),
        ("login_timeout", va.NEEDS_HUMAN),
        ("datadome_challenge", va.NEEDS_HUMAN),
        ("blocked", va.BLOCKED),
        ("profile_busy", va.AWAITING_LOGIN),
        ("agent_unreachable", va.AWAITING_LOGIN),
        ("login_required", va.AWAITING_LOGIN),
        ("bad_credentials", va.ERROR),
        ("login_error", va.ERROR),
        ("agent_auth", va.ERROR),
        ("something_new", va.ERROR),
    ],
)
def test_code_to_status(db, code, status):
    va.ensure_account(CHAT, DOM, db_path=db)
    assert va.apply_agent_code("c111", DOM, code, db_path=db) == status
    assert va.get_account("c111", DOM, db).status == status


def test_ok_resets_attempts_and_sets_login_time(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.try_begin_login("c111", DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "login_error", db_path=db)
    assert va.get_account("c111", DOM, db).attempts == 1
    va.apply_agent_code("c111", DOM, "ok", now=1000.0, db_path=db)
    acc = va.get_account("c111", DOM, db)
    assert acc.attempts == 0 and acc.last_login_at == 1000.0 and acc.last_error_code == ""


def test_check_ok_does_not_touch_login_time(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", source=va.SOURCE_CHECK, now=500.0, db_path=db)
    acc = va.get_account("c111", DOM, db)
    assert acc.last_login_at is None and acc.last_check_at == 500.0


def test_blocked_sets_cooldown_and_blocks_login(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "blocked", now=1000.0, db_path=db)
    assert va.get_account("c111", DOM, db).blocked_until == 1000.0 + va.BLOCK_COOLDOWN_S
    assert va.try_begin_login("c111", DOM, now=1000.0 + 3600, db_path=db) == "blocked"
    assert va.try_begin_login("c111", DOM, now=1000.0 + va.BLOCK_COOLDOWN_S + 1, db_path=db) == "started"


def test_login_lock_busy_then_stale(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    assert va.try_begin_login("c111", DOM, now=1000.0, db_path=db) == "started"
    assert va.try_begin_login("c111", DOM, now=1010.0, db_path=db) == "busy"
    assert va.try_begin_login("c111", DOM, now=1000.0 + va.LOGIN_STALE_S + 1, db_path=db) == "started"
    assert va.get_account("c111", DOM, db).attempts == 2


def test_login_lock_missing(db):
    assert va.try_begin_login("c999", DOM, db_path=db) == "missing"


def test_credentials_roundtrip_and_ttl(db):
    va.put_credentials(CHAT, DOM, "a@b.c", "s3cret-pw", KEY, ttl_s=100, now=1000.0, db_path=db)
    assert va.get_credentials(CHAT, DOM, KEY, now=1050.0, db_path=db) == {
        "email": "a@b.c", "password": "s3cret-pw"}
    assert va.get_credentials(CHAT, DOM, KEY, now=1100.0, db_path=db) is None
    assert not va.has_credentials(CHAT, DOM, now=1100.0, db_path=db)


def test_credentials_wrong_key_returns_none(db):
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, db_path=db)
    assert va.get_credentials(CHAT, DOM, Fernet.generate_key().decode(), db_path=db) is None


def test_password_never_plaintext_in_db_file(db):
    va.put_credentials(CHAT, DOM, "a@b.c", "plain-pw-XYZ", KEY, db_path=db)
    assert b"plain-pw-XYZ" not in Path(db).read_bytes()


def test_logged_in_deletes_password_and_ciphertext(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.put_credentials(CHAT, DOM, "a@b.c", "plain-pw-XYZ", KEY, db_path=db)
    token = sqlite3.connect(db).execute("SELECT password_enc FROM pending_credentials").fetchone()[0]
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    assert not va.has_credentials(CHAT, DOM, db_path=db)
    raw = Path(db).read_bytes()
    assert token.encode() not in raw  # secure_delete затирає сторінку


def test_failed_login_keeps_password_for_retry(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, db_path=db)
    va.apply_agent_code("c111", DOM, "login_timeout", db_path=db)
    assert va.has_credentials(CHAT, DOM, db_path=db)


def test_purge_expired(db):
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, ttl_s=10, now=1000.0, db_path=db)
    va.put_credentials(CHAT, "vinted.de", "a@b.c", "pw", KEY, ttl_s=999, now=1000.0, db_path=db)
    assert va.purge_expired(now=1500.0, db_path=db) == 1
    assert va.has_credentials(CHAT, "vinted.de", now=1500.0, db_path=db)


def test_logged_in_activates_user_sessions_without_blob(db):
    sessions_db.record_consent(CHAT, sessions_db.PLATFORM_VINTED, db)
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    sess = sessions_db.list_sessions(CHAT, sessions_db.PLATFORM_VINTED, db)
    assert [(s.domain, s.status) for s in sess] == [("fr", sessions_db.STATUS_ACTIVE)]
    assert sessions_db.has_active_session(CHAT, sessions_db.PLATFORM_VINTED, db)
    assert sessions_db.load_blob(CHAT, "vinted", "fr", KEY, db) is None
    assert sess[0].consented_at > 0


def test_non_ok_invalidates_existing_session_only(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    va.apply_agent_code("c111", DOM, "login_required", source=va.SOURCE_CHECK, db_path=db)
    sess = sessions_db.list_sessions(CHAT, sessions_db.PLATFORM_VINTED, db)
    assert sess[0].status == sessions_db.STATUS_INVALID
    # для регіону без рядка нічого не створюється
    va.ensure_account(CHAT, "vinted.de", db_path=db)
    va.apply_agent_code("c111", "vinted.de", "blocked", db_path=db)
    assert [s.domain for s in sessions_db.list_sessions(CHAT, "vinted", db)] == ["fr"]


def test_test_account_does_not_touch_user_sessions(db):
    va.ensure_account(CHAT, DOM, account_id="test1", db_path=db)
    va.apply_agent_code("test1", DOM, "ok", db_path=db)
    assert sessions_db.list_sessions(CHAT, sessions_db.PLATFORM_VINTED, db) == []


def test_test_account_and_client_account_coexist(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.ensure_account(CHAT, DOM, account_id="test1", db_path=db)
    assert {a.account_id for a in va.list_accounts(CHAT, db)} == {"c111", "test1"}


def test_delete_account_leaves_no_rows(db):
    sessions_db.record_consent(CHAT, sessions_db.PLATFORM_VINTED, db)
    va.ensure_account(CHAT, DOM, db_path=db)
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, db_path=db)
    va.delete_account(CHAT, DOM, db_path=db)
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM vinted_accounts").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM pending_credentials").fetchone()[0] == 0
        assert c.execute(
            "SELECT COUNT(*) FROM user_sessions WHERE chat_id=? AND domain='fr'", (CHAT,)
        ).fetchone()[0] == 0


def test_set_status_validates(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    with pytest.raises(ValueError):
        va.set_status("c111", DOM, "weird", db_path=db)
    va.set_status("c111", DOM, va.NEEDS_HUMAN, detail="2FA", db_path=db)
    assert va.get_account("c111", DOM, db).status_detail == "2FA"


def test_test_account_login_keeps_client_pending_credentials(db):
    """Успішний вхід test1 не має стирати тимчасовий пароль клієнтського акаунта."""
    va.ensure_account(CHAT, DOM, db_path=db)
    va.ensure_account(CHAT, DOM, account_id="test1", db_path=db)
    va.put_credentials(CHAT, DOM, "a@b.c", "pw", KEY, db_path=db)
    va.apply_agent_code("test1", DOM, "ok", db_path=db)
    assert va.has_credentials(CHAT, DOM, db_path=db)


def test_mac_login_archives_old_blob_instead_of_destroying_it(db):
    sessions_db.record_consent(CHAT, "vinted", db)
    sessions_db.save_blob(CHAT, "vinted", "fr", {"cookies": [{"name": "x", "value": "OLD",
        "domain": ".vinted.fr"}]}, KEY, consented_at=1.0, db_path=db)
    old_blob = sqlite3.connect(db).execute(
        "SELECT blob_enc FROM user_sessions WHERE domain='fr'").fetchone()[0]
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT blob_enc FROM user_sessions WHERE domain='fr'").fetchone()[0] == ""
        arch = c.execute("SELECT blob_enc, status FROM user_sessions_archive").fetchall()
    assert arch == [(old_blob, "active")]
    # лише blob без вмісту не архівується повторно
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM user_sessions_archive").fetchone()[0] == 1


def test_no_archive_table_needed_for_fresh_accounts(db):
    va.ensure_account(CHAT, DOM, db_path=db)
    va.apply_agent_code("c111", DOM, "ok", db_path=db)
    with sqlite3.connect(db) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "user_sessions_archive" not in tables
