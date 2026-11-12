"""CLI оператора для Vinted-акаунтів на Mac-схемі.

  python vinted_account_ctl.py status [chat_id [domain]]
  python vinted_account_ctl.py retry <chat_id> <domain>     # повтор входу з тимчасового пароля
  python vinted_account_ctl.py check <chat_id> <domain>     # session_check на Mac
  python vinted_account_ctl.py deactivate-legacy [chat_id] [--yes]
      # старі сесії з blob (імпорт файлом) позначає revoked; без --yes лише показує. НІЧОГО НЕ ВИДАЛЯЄ.

domain: fr або vinted.fr. Паролі й cookies не друкуються.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from typing import Callable

import sessions_db
import vinted_accounts_db as va
import vinted_login_flow as flow

USAGE = __doc__ or ""


def _host(domain: str) -> str | None:
    d = (domain or "").strip().lower()
    if d.startswith("vinted."):
        try:
            va.validate_domain(d)
        except ValueError:
            return None
        return d
    return va.host_for_short(d)


def _fmt_ts(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def cmd_status(args: list[str], config, out: Callable[[str], None]) -> int:
    db = config.accounts_db_path
    if args:
        try:
            chat_id = int(args[0])
        except ValueError:
            out("chat_id має бути числом")
            return 2
        accounts = va.list_accounts(chat_id, db)
        if len(args) > 1:
            host = _host(args[1])
            if host is None:
                out("Невідомий домен")
                return 2
            accounts = [a for a in accounts if a.domain == host]
    else:
        accounts = va.list_all_accounts(db)
    if not accounts:
        out("Акаунтів немає.")
        return 0
    out("chat_id      account_id  domain        status         tries  last_login        blocked_until     last_error     password_pending")
    for a in accounts:
        pending = va.has_credentials(a.chat_id, a.domain, db_path=db) if a.account_id == va.client_account_id(a.chat_id) else False
        out(
            f"{a.chat_id:<12} {a.account_id:<11} {a.domain:<13} {a.status:<14} {a.attempts:<6} "
            f"{_fmt_ts(a.last_login_at):<17} {_fmt_ts(a.blocked_until):<17} "
            f"{(a.last_error_code or '-'):<14} {'так' if pending else 'ні'}"
        )
    return 0


def cmd_retry(args: list[str], config, out: Callable[[str], None]) -> int:
    if len(args) != 2:
        out(USAGE)
        return 2
    try:
        chat_id = int(args[0])
    except ValueError:
        out("chat_id має бути числом")
        return 2
    host = _host(args[1])
    if host is None:
        out("Невідомий домен")
        return 2
    outcome = flow.run_login_blocking(
        chat_id,
        host,
        encryption_key=config.accounts_encryption_key,
        db_path=config.accounts_db_path,
        on_stage=out,
    )
    out(f"{outcome.title}: {outcome.message}")
    out(f"Статус: {outcome.status}. {outcome.next_step}")
    return 0 if outcome.ok else 1


def cmd_check(args: list[str], config, out: Callable[[str], None]) -> int:
    if len(args) != 2:
        out(USAGE)
        return 2
    try:
        chat_id = int(args[0])
    except ValueError:
        out("chat_id має бути числом")
        return 2
    host = _host(args[1])
    if host is None:
        out("Невідомий домен")
        return 2
    res = flow.run_check_blocking(chat_id, host, db_path=config.accounts_db_path)
    out(f"{'ok' if res.ok else 'не ok'}: {res.message} (статус: {res.status})")
    return 0 if res.ok else 1


def cmd_deactivate_legacy(args: list[str], config, out: Callable[[str], None]) -> int:
    """Старі сесії з blob_enc (active/invalid) -> revoked. Рядки й blob лишаються на місці."""
    apply = "--yes" in args
    rest = [a for a in args if a != "--yes"]
    if len(rest) > 1:
        # Зайві аргументи (напр. коментар, вставлений разом з командою) не ігноруємо:
        # --yes застосовується до вибірки, тож вибірка має бути однозначною.
        out(f"Зайві аргументи: {' '.join(rest[1:])[:60]}. Очікую [chat_id] [--yes].")
        return 2
    chat_filter = None
    if rest:
        try:
            chat_filter = int(rest[0])
        except ValueError:
            out("chat_id має бути числом")
            return 2
    db = config.accounts_db_path
    sessions_db.init_db(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT chat_id, domain, status, linked_at FROM user_sessions
            WHERE platform = ? AND blob_enc != '' AND status IN (?, ?)
            ORDER BY chat_id, domain
            """,
            (sessions_db.PLATFORM_VINTED, sessions_db.STATUS_ACTIVE, sessions_db.STATUS_INVALID),
        ).fetchall()
    rows = [r for r in rows if chat_filter is None or r["chat_id"] == chat_filter]
    if not rows:
        out("Старих сесій із blob не знайдено.")
        return 0
    out("chat_id      domain  status   linked")
    for r in rows:
        out(f"{r['chat_id']:<12} {r['domain']:<7} {r['status']:<8} {_fmt_ts(r['linked_at'])}")
    if not apply:
        out(f"Знайдено {len(rows)}. Це лише перегляд: додайте --yes, щоб позначити revoked (нічого не видаляється).")
        return 0
    for r in rows:
        sessions_db.set_session_status(
            r["chat_id"], sessions_db.PLATFORM_VINTED, r["domain"],
            sessions_db.STATUS_REVOKED, db_path=db,
        )
    out(f"Позначено revoked: {len(rows)}. Рядки й зашифровані blob лишились у БД.")
    return 0


COMMANDS = {
    "status": cmd_status,
    "retry": cmd_retry,
    "check": cmd_check,
    "deactivate-legacy": cmd_deactivate_legacy,
}


def main(argv: list[str] | None = None, config=None, out: Callable[[str], None] = print) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS:
        out(USAGE)
        return 2
    if config is None:
        from config import load_config

        config = load_config()
    va.init_db(config.accounts_db_path)
    return COMMANDS[argv[0]](argv[1:], config, out)


if __name__ == "__main__":
    sys.exit(main())
