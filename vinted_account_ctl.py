"""CLI оператора для Vinted-акаунтів на Mac-схемі.

  python vinted_account_ctl.py status [chat_id [domain]]
  python vinted_account_ctl.py retry <chat_id> <domain>     # повтор входу з тимчасового пароля
  python vinted_account_ctl.py check <chat_id> <domain>     # session_check на Mac

domain: fr або vinted.fr. Паролі й cookies не друкуються.
"""
from __future__ import annotations

import sys
import time
from typing import Callable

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


COMMANDS = {"status": cmd_status, "retry": cmd_retry, "check": cmd_check}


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
