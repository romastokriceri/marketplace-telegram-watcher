"""
Безпечне повне видалення одного користувача з усіх БД проєкту.

Заміна для delete.py — той видаляв з access.db і watches.db за ДВОМА
РІЗНИМИ chat_id (610667954 і 7676349613), без прев'ю і без бекапу. Якщо
один з них — одруківка, дізнатись про це можна було тільки постфактум.

Використання:
    python cleanup_user.py 610667954                # прев'ю, попросить підтвердження
    python cleanup_user.py 610667954 --yes           # без інтерактивного підтвердження
    python cleanup_user.py 610667954 --dry-run        # тільки прев'ю, нічого не видаляє

Що робить:
    1. Для кожної відомої БД рахує, скільки рядків буде видалено, і показує їх
    2. Питає підтвердження (якщо не --yes / --dry-run)
    3. Робить .bak-копію кожної БД, яку буде змінено
    4. Видаляє, звітує скільки рядків прибрано з кожної БД

Свідомо НЕ чіпає:
    - профіль Chrome на Mac (acct-c<chat_id>-<домен>): лише нагадує про ручне видалення
    - group_topics.db — схема таблиці не переглядалась (group_topics.py не
      надавався), тож замість вгадувати назви колонок і ризикувати видалити
      не те, скрипт лише попереджає, що там може лишитись осиротілий запис
    - stats.db — не прив'язана до конкретного юзера (агреговані лічильники
      по платформах), видаляти нема чого
"""
import argparse
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from config import load_config

# (шлях_до_бд_з_конфігу, назва_таблиці, назва_колонки_з_chat_id)
TARGETS = [
    ("access_db_path", "users", "chat_id"),
    ("db_path", "watches", "owner_chat_id"),
    ("accounts_db_path", "user_accounts", "chat_id"),
    ("accounts_db_path", "user_sessions", "chat_id"),
    ("accounts_db_path", "user_sessions_archive", "chat_id"),
    ("accounts_db_path", "vinted_accounts", "chat_id"),
    ("accounts_db_path", "pending_credentials", "chat_id"),
    ("accounts_db_path", "test_account", "chat_id"),
    ("checkout_prefs_db_path", "checkout_prefs", "chat_id"),
    ("snipes_db_path", "snipes", "owner_chat_id"),
    ("purchase_intents_db_path", "purchase_intents", "posted_chat_id"),
    ("purchase_intents_db_path", "purchase_intents", "requester_chat_id"),
]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _preview(db_path: str, table: str, column: str, chat_id: int) -> list[sqlite3.Row]:
    if not Path(db_path).exists():
        return []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        if not _table_exists(conn, table):
            return []
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE {column} = ?", (chat_id,)
        ).fetchall()
    return rows


def _backup(db_path: str) -> str | None:
    if not Path(db_path).exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{db_path}.bak-{stamp}"
    shutil.copy2(db_path, backup_path)
    return backup_path


def _delete(db_path: str, table: str, column: str, chat_id: int) -> int:
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA secure_delete=ON")  # затирає видалені сторінки (паролі, blob)
        cursor = conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (chat_id,))
        conn.commit()
        return cursor.rowcount


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("chat_id", type=int, help="chat_id користувача, якого видаляємо")
    parser.add_argument("--yes", action="store_true", help="не питати підтвердження")
    parser.add_argument("--dry-run", action="store_true", help="лише показати, нічого не видаляти")
    args = parser.parse_args()

    config = load_config()
    path_for = {
        "access_db_path": config.access_db_path,
        "db_path": config.db_path,
        "accounts_db_path": config.accounts_db_path,
        "snipes_db_path": config.snipes_db_path,
        "purchase_intents_db_path": config.purchase_intents_db_path,
        "checkout_prefs_db_path": config.checkout_prefs_db_path,
    }

    print(f"Прев'ю видалення для chat_id={args.chat_id}:\n")
    found_any = False
    previews: dict[tuple[str, str, str], list[sqlite3.Row]] = {}

    for path_key, table, column in TARGETS:
        db_path = path_for[path_key]
        rows = _preview(db_path, table, column, args.chat_id)
        previews[(path_key, table, column)] = rows
        if rows:
            found_any = True
            print(f"  {db_path} :: {table} — {len(rows)} рядок(ів)")
            for row in rows:
                shown = dict(row)
                for key in shown:
                    if key.endswith("_enc") and shown[key]:
                        shown[key] = "<encrypted>"
                print(f"      {shown}")
        else:
            print(f"  {db_path} :: {table} — нічого не знайдено")

    print(
        "\n⚠️  Профіль Chrome на Mac цей скрипт НЕ видаляє: виконайте на Mac "
        "`rm -rf \"$HOME/Library/Application Support/marketplace-vinted/acct-c<chat_id>-*\"`."
        "\n⚠️  group_topics.db НЕ перевіряється автоматично (схема таблиці не відома "
        "цьому скрипту) — якщо в юзера були призначені теми супергрупи, там може "
        "лишитись осиротілий запис. Перевір вручну за потреби."
    )

    if not found_any:
        print("\nНічого видаляти — chat_id не знайдено в жодній з відомих БД.")
        return

    if args.dry_run:
        print("\n--dry-run: зупиняюсь тут, нічого не видалено.")
        return

    if not args.yes:
        answer = input(f"\nВидалити ВСЕ вище для chat_id={args.chat_id}? Введи 'yes' для підтвердження: ")
        if answer.strip().lower() != "yes":
            print("Скасовано.")
            sys.exit(1)

    print()
    for path_key, table, column in TARGETS:
        rows = previews[(path_key, table, column)]
        if not rows:
            continue
        db_path = path_for[path_key]
        backup_path = _backup(db_path)
        deleted = _delete(db_path, table, column, args.chat_id)
        print(f"  {db_path} :: видалено {deleted} рядок(ів) (бекап: {backup_path})")

    print("\nГотово.")


if __name__ == "__main__":
    main()
