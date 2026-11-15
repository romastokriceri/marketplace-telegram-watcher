"""Зберегти тестовий акаунт Vinted у БД сервера (для test_account_run.py і сторінки «Тестовий акаунт»).

Запускати на сервері, у теці проєкту:

  python save_test_account.py [--chat-id N]

Пароль вводиться без відображення, нікуди не друкується й не логується. Зберігаються лише
email і пароль (Fernet, ключ ACCOUNTS_ENCRYPTION_KEY). Адресу й картку вносять на сайті Vinted.
Використовуйте окремий ТЕСТОВИЙ акаунт, а не робочий.
"""
from __future__ import annotations

import getpass
import sys

import test_account_db as tdb
from test_account_run import _owner_chat_id, _split_chat_id, setting

DEFAULT_DOMAIN = "vinted.fr"


def main(argv: list[str], *, ask=input, ask_secret=getpass.getpass, out=print) -> int:
    argv, chat_override, ok = _split_chat_id(argv)
    if not ok or argv:
        out(__doc__)
        return 2
    key = setting("ACCOUNTS_ENCRYPTION_KEY")
    db = setting("ACCOUNTS_DB_PATH") or tdb.DEFAULT_DB
    chat_id = chat_override if chat_override is not None else _owner_chat_id()
    if not chat_id:
        out("Не вдалось визначити chat_id: задайте OWNER_CHAT_ID у .env або --chat-id.")
        return 2
    if not key:
        out("ACCOUNTS_ENCRYPTION_KEY не заданий (.env): без ключа пароль не можна зберегти.")
        return 2

    domain = (ask(f"Домен Vinted [{DEFAULT_DOMAIN}]: ") or "").strip() or DEFAULT_DOMAIN
    email = (ask("Email тестового акаунта: ") or "").strip()
    password = ask_secret("Пароль (не відображається): ")
    if password != ask_secret("Ще раз пароль: "):
        out("Паролі не збігаються. Нічого не збережено.")
        return 1
    try:
        tdb.save(chat_id, key, domain=domain, email=email, password=password,
                 label="test1", db_path=db)
    except ValueError as exc:  # тексти tdb не містять пароля
        out(f"Не збережено: {exc}")
        return 1
    finally:
        password = ""
    meta = tdb.get_meta(chat_id, key, db)
    out(f"Збережено для chat_id={chat_id}: {meta['email_masked']} · {meta['domain']}.")
    out("Далі: python test_account_run.py login")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
