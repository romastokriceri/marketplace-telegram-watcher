"""Vinted Connect token + sessions_db dict import."""

from __future__ import annotations

from types import SimpleNamespace

import sessions_db
from cryptography.fernet import Fernet
from vinted_connect import (
    TOKEN_TTL_SECONDS,
    build_connect_url,
    connect_config_problem,
    mint_token,
    verify_token,
)


def test_mint_verify_token():
    secret = "abc123secret"
    tok = mint_token(42, secret)
    assert verify_token(tok, secret) == 42
    assert verify_token(tok, "wrong") is None


def test_build_connect_url():
    key = Fernet.generate_key().decode()
    cfg = SimpleNamespace(
        oauth_state_secret="secret-secret-secret",
        oauth_callback_base_url="https://connect.example",
        accounts_encryption_key=key,
    )
    assert connect_config_problem(cfg) is None  # type: ignore[arg-type]
    url = build_connect_url(99, cfg)  # type: ignore[arg-type]
    assert url.startswith("https://connect.example/vinted/connect?token=")


def test_import_storage_state_dict(tmp_path):
    key = Fernet.generate_key().decode()
    db = str(tmp_path / "acc.db")
    sessions_db.init_db(db)
    chat_id = 7
    sessions_db.record_consent(chat_id, sessions_db.PLATFORM_VINTED, db)
    state = {
        "cookies": [
            {
                "name": "access_token_web",
                "value": "x",
                "domain": ".vinted.de",
                "path": "/",
            }
        ]
    }
    domain = sessions_db.import_storage_state_dict(chat_id, key, state, db_path=db)
    assert domain == "de"
    assert sessions_db.has_active_session(chat_id, sessions_db.PLATFORM_VINTED, db)
    loaded = sessions_db.load_blob(
        chat_id, sessions_db.PLATFORM_VINTED, "de", key, db
    )
    assert loaded is not None
    assert loaded["cookies"][0]["value"] == "x"


def test_token_ttl_constant():
    assert TOKEN_TTL_SECONDS >= 60
