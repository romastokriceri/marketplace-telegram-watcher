import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import save_test_account as sta  # noqa: E402
import test_account_db as tdb  # noqa: E402

KEY = Fernet.generate_key().decode()
PW = "plain-pw-XYZ-123"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "accounts.db")
    values = {"ACCOUNTS_ENCRYPTION_KEY": KEY, "ACCOUNTS_DB_PATH": db, "OWNER_CHAT_ID": "357987606"}
    monkeypatch.setattr(sta, "setting", lambda name: values.get(name, ""))
    monkeypatch.setattr(sta, "_owner_chat_id", lambda: int(values["OWNER_CHAT_ID"]) if values["OWNER_CHAT_ID"] else 0)
    return db, values


def run(answers, secrets, argv=()):
    lines = []
    it = iter(answers)
    st = iter(secrets)
    code = sta.main(list(argv), ask=lambda prompt: next(it), ask_secret=lambda prompt: next(st), out=lines.append)
    return code, "\n".join(lines)


def test_saves_under_owner_chat_and_run_script_can_read_it(env):
    db, _ = env
    code, out = run(["", "t@x.y"], [PW, PW])
    assert code == 0 and "357987606" in out and "vinted.fr" in out
    creds = tdb.get_credentials(357987606, KEY, db)
    assert creds["email"] == "t@x.y" and creds["password"] == PW and creds["domain"] == "vinted.fr"
    assert PW not in out and "t@x.y" not in out  # лише маскований email


def test_chat_override_and_custom_domain(env):
    db, _ = env
    assert run(["vinted.de", "a@b.c"], [PW, PW], ["--chat-id", "42"])[0] == 0
    assert tdb.get_credentials(42, KEY, db)["domain"] == "vinted.de"
    assert tdb.get_credentials(357987606, KEY, db) is None


def test_password_mismatch_saves_nothing(env):
    db, _ = env
    code, out = run(["", "t@x.y"], [PW, "other"])
    assert code == 1 and "не збігаються" in out
    assert tdb.get_credentials(357987606, KEY, db) is None


@pytest.mark.parametrize("domain,email,pw,expect", [
    ("evil.com", "t@x.y", "p", "невірний домен"),
    ("vinted.fr", "  ", "p", "email порожній"),
    ("vinted.fr", "t@x.y", "", "пароль порожній"),
])
def test_validation_errors_do_not_leak_password(env, domain, email, pw, expect):
    code, out = run([domain, email], [pw, pw])
    assert code == 1 and expect in out and PW not in out


def test_missing_key_or_chat_id(env):
    db, values = env
    values["ACCOUNTS_ENCRYPTION_KEY"] = ""
    assert run([], [])[0] == 2
    values["ACCOUNTS_ENCRYPTION_KEY"] = KEY
    values["OWNER_CHAT_ID"] = ""
    assert run([], [])[0] == 2


def test_extra_arguments_rejected(env):
    assert run([], [], ["whatever"])[0] == 2
    assert run([], [], ["--chat-id"])[0] == 2
