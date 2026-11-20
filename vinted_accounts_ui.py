"""Меню «Мої акаунти» для Vinted через Mac: рядки статусів, повтор входу, перевірка.

Тут вся логіка, яку можна перевірити без запуску бота. telegram_bot.py лише викликає
ці функції з account_callback і accounts_menu_keyboard.

Вхід і перевірка тривають до кількох хвилин, а PTB обробляє оновлення послідовно,
тому обидві дії йдуть у фонове завдання (spawn) і повідомляють результат окремо.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

import mac_client
import sessions_db
import vinted_accounts_db as va
import vinted_login_flow as flow

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    va.AWAITING_LOGIN: "🟡 потрібен вхід",
    va.LOGGING_IN: "⏳ вхід виконується",
    va.NEEDS_HUMAN: "🟠 потрібне підтвердження на Mac",
    va.BLOCKED: "⛔ тимчасове обмеження Vinted",
    va.ERROR: "🔴 помилка входу",
}
RETRY_STATUSES = (va.AWAITING_LOGIN, va.NEEDS_HUMAN, va.ERROR)

ReplyMarkupFactory = Callable[[int], Any]


def _minutes_left(until: float | None, now: float) -> int:
    if not until or until <= now:
        return 0
    return int((until - now) // 60) + 1


def account_rows(
    chat_id: int, db_path: str, *, now: float | None = None
) -> list[list[InlineKeyboardButton]]:
    """Рядки меню для клієнтських акаунтів, які ще не logged_in (logged_in показує старий блок)."""
    now = time.time() if now is None else now
    rows: list[list[InlineKeyboardButton]] = []
    for acc in va.list_client_accounts(chat_id, db_path):
        if acc.status == va.LOGGED_IN:
            continue
        try:
            short = va.short_domain(acc.domain)
        except ValueError:
            continue
        label = f"{STATUS_LABELS.get(acc.status, acc.status)} · Vinted {short}"
        left = _minutes_left(acc.blocked_until, now) if acc.status == va.BLOCKED else 0
        if left:
            label += f" (~{left} хв)"
        rows.append([InlineKeyboardButton(label, callback_data="account:noop")])
        if acc.status in RETRY_STATUSES:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🔁 Повторити вхід на Mac ({acc.domain})",
                        callback_data=f"account:vinted:retry:{short}",
                    )
                ]
            )
        if acc.status != va.LOGGING_IN:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"🗑 Видалити Vinted {short}",
                        callback_data=f"account:unlink:vinted:{short}",
                    )
                ]
            )
    return rows


@dataclass(frozen=True)
class RetryDecision:
    kind: str  # start | need_connect | blocked | busy | missing | unknown
    host: str = ""
    text: str = ""


def decide_retry(
    chat_id: int, short: str, db_path: str, *, now: float | None = None
) -> RetryDecision:
    now = time.time() if now is None else now
    host = va.host_for_short(short)
    if host is None:
        return RetryDecision("unknown", text="Невідомий регіон Vinted.")
    acc = va.get_account(va.client_account_id(chat_id), host, db_path)
    if acc is None:
        return RetryDecision("missing", host, "Акаунт не знайдено. Підключіть Vinted заново.")
    left = _minutes_left(acc.blocked_until, now)
    if left:
        return RetryDecision(
            "blocked", host,
            f"Vinted тимчасово обмежив доступ. Повтор можливий приблизно через {left} хв.",
        )
    if acc.status == va.LOGGING_IN and now - acc.updated_at < va.LOGIN_STALE_S:
        return RetryDecision("busy", host, "Вхід уже виконується. Зачекайте кілька хвилин.")
    if va.has_credentials(chat_id, host, now=now, db_path=db_path):
        return RetryDecision("start", host)
    return RetryDecision("need_connect", host)


def spawn(bot_data: dict, coro: Awaitable[Any]) -> asyncio.Task:
    """create_task із утриманням посилання (інакше завдання можуть зібратися GC)."""
    tasks: set = bot_data.setdefault("vinted_tasks", set())
    task = asyncio.ensure_future(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def _send(bot, chat_id: int, text: str, reply_markup: Any = None) -> None:
    try:
        await bot.send_message(
            chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup
        )
    except TelegramError:
        logger.exception("Could not send Vinted status message to chat_id=%s", chat_id)


async def retry_and_report(
    bot,
    chat_id: int,
    host: str,
    *,
    config,
    reply_markup_factory: ReplyMarkupFactory | None = None,
) -> None:
    try:
        outcome = await flow.run_login(
            chat_id,
            host,
            encryption_key=config.accounts_encryption_key,
            db_path=config.accounts_db_path,
        )
    except Exception as exc:  # noqa: BLE001 - тексти винятків можуть містити дані входу
        logger.error("Vinted retry failed: %s", type(exc).__name__)
        await _send(bot, chat_id, "❌ Повтор входу: внутрішня помилка. Напишіть оператору.")
        return
    markup = reply_markup_factory(chat_id) if reply_markup_factory else None
    if outcome.ok:
        text = f"✅ Vinted ({html.escape(host)}) підключено."
    else:
        text = (
            f"❌ <b>{html.escape(outcome.title)}</b>\n{html.escape(outcome.message)}\n"
            f"{html.escape(outcome.next_step)}"
        )
    await _send(bot, chat_id, text, markup)
    owner = getattr(config, "owner_chat_id", None)
    if outcome.notify_operator and owner and owner != chat_id:
        await _send(
            bot, owner,
            f"⚠️ Vinted обмежив доступ: акаунт c{chat_id}, {html.escape(host)}. Пауза 3 год.",
        )


LegacyCheck = Callable[[int, str], Awaitable[tuple[bool, str]]]


async def check_and_report(
    bot,
    chat_id: int,
    *,
    config,
    reply_markup_factory: ReplyMarkupFactory | None = None,
    legacy_check: LegacyCheck | None = None,
) -> None:
    """Перевіряє всі Vinted-акаунти клієнта.

    Акаунти з рядком у vinted_accounts перевіряє Mac (session_check). Старі сесії з blob
    (імпорт файлом), для яких такого рядка немає, перевіряє legacy_check; якщо його не
    передано (режим Mac), лише повідомляє, що стара сесія не використовується.
    """
    db_path = config.accounts_db_path
    lines: list[str] = []
    covered_short: set[str] = set()
    try:
        for acc in va.list_client_accounts(chat_id, db_path):
            try:
                short = va.short_domain(acc.domain)
            except ValueError:
                continue
            covered_short.add(short)
            res = await flow.run_check(chat_id, acc.domain, db_path=db_path)
            icon = "✅" if res.ok else "❌"
            lines.append(f"{icon} {short}: {res.message}")
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path):
            if s.status != sessions_db.STATUS_ACTIVE or s.domain in covered_short:
                continue
            if legacy_check is not None:
                ok, message = await legacy_check(chat_id, s.domain)
                lines.append(f"{'✅' if ok else '❌'} {s.domain}: {message}")
            else:
                # У режимі Mac сервер не ходить на Vinted зі старими cookies (антибот, ризик для IP).
                lines.append(
                    f"ℹ️ {s.domain}: стара сесія з файлу не використовується в режимі Mac "
                    "й не перевіряється. Підключіть акаунт через Connect."
                )
    except Exception as exc:  # noqa: BLE001
        logger.error("Vinted check failed: %s", type(exc).__name__)
        lines.append("❌ Перевірка не вдалась: внутрішня помилка.")
    if not lines:
        lines.append("❌ Немає Vinted-акаунтів для перевірки.")
    markup = reply_markup_factory(chat_id) if reply_markup_factory else None
    await _send(bot, chat_id, "Перевірка Vinted:\n" + "\n".join(html.escape(x) for x in lines), markup)


def forget_accounts(chat_id: int, db_path: str, short: str | None = None) -> int:
    """Стирає клієнтські акаунти (і тимчасовий пароль, і user_sessions) у БД.

    short=None: усі регіони. Профіль Chrome на Mac тут не чіпається, його видаляє
    remove_accounts.
    """
    removed = 0
    for acc in va.list_client_accounts(chat_id, db_path):
        try:
            acc_short = va.short_domain(acc.domain)
        except ValueError:
            continue
        if short is not None and acc_short != short:
            continue
        va.delete_account(chat_id, acc.domain, db_path=db_path)
        removed += 1
    return removed


# ---- видалення акаунта (B7) -----------------------------------------------------------

MAC_PROFILE_DIR_HINT = "~/Library/Application Support/marketplace-vinted/acct-{account_id}-{host}"


@dataclass(frozen=True)
class RemovalResult:
    accounts: tuple[tuple[str, str], ...]  # (short, "deleted" | "failed")
    mac_failed: tuple[tuple[str, str, str], ...]  # (account_id, host, code)
    legacy_rows_removed: int

    @property
    def mac_profiles_deleted(self) -> int:
        return sum(1 for _, st in self.accounts if st == "deleted")


def removal_prompt(
    chat_id: int, db_path: str, short: str | None = None, *, reset: bool = False
) -> tuple[str, InlineKeyboardMarkup]:
    """Підтвердження видалення. Явно називає профіль Chrome на Mac (згода на profile_delete)."""
    scope = f"Vinted ({html.escape(short)})" if short else "усі Vinted-акаунти"
    text = (
        f"🗑 <b>Видалити {scope}?</b>\n\n"
        "Буде стерто на сервері: збережений пароль для повтору входу, налаштування "
        "доставки, старі зашифровані сесії й записи акаунта.\n"
        "Також буде видалено <b>профіль Chrome на Mac</b>, у якому лежить ваша сесія Vinted.\n\n"
        "Дію не можна скасувати."
    )
    yes_data = "account:vinted:reset_do" if reset else f"account:unlink:do:{short or 'all'}"
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Так, видалити", callback_data=yes_data)],
            [InlineKeyboardButton("Ні, залишити", callback_data="account:vinted:consent_no")],
        ]
    )
    return text, keyboard


def removal_summary(result: RemovalResult) -> str:
    if not result.accounts:
        return "Профілів на Mac не було."
    if result.mac_failed:
        return (
            "Профіль на Mac видалити не вдалось (Mac недоступний або агент не підтримує "
            "видалення). Оператору надіслано повідомлення."
        )
    return "Профіль Chrome на Mac видалено."


def _clear_checkout_prefs(chat_id: int, shorts: list[str], config) -> None:
    try:
        import checkout_prefs
    except Exception:  # noqa: BLE001
        return
    db = getattr(config, "checkout_prefs_db_path", None)
    if not db:
        return
    for short in shorts:
        try:
            checkout_prefs.clear_prefs(chat_id, short, db)
        except Exception as exc:  # noqa: BLE001 - лише ім'я типу
            logger.warning("Could not clear checkout prefs: %s", type(exc).__name__)


async def remove_accounts(
    bot,
    chat_id: int,
    config,
    short: str | None = None,
    *,
    delete_mac_profile: bool = True,
) -> RemovalResult:
    """Повне видалення Vinted-даних користувача (один регіон або всі).

    Спершу профіль Chrome на Mac (за згодою, D5), потім БД. Недоступний Mac не блокує
    видалення на сервері: оператор отримує команду для ручного видалення профілю.
    """
    db = config.accounts_db_path
    targets = []
    for acc in va.list_client_accounts(chat_id, db):
        try:
            acc_short = va.short_domain(acc.domain)
        except ValueError:
            continue
        if short is None or acc_short == short:
            targets.append((acc_short, acc))

    outcome: list[tuple[str, str]] = []
    failed: list[tuple[str, str, str]] = []
    for acc_short, acc in targets:
        status = "deleted"
        if delete_mac_profile:
            res = await asyncio.to_thread(mac_client.profile_delete, acc.account_id, acc.domain)
            if res.get("ok") is not True:
                status = "failed"
                failed.append((acc.account_id, acc.domain, str(res.get("code") or "agent_error")))
        outcome.append((acc_short, status))

    legacy = 0
    for acc_short, acc in targets:
        va.delete_account(chat_id, acc.domain, db_path=db)
        va.delete_credentials(chat_id, acc.domain, db)
    if short is None:
        legacy += len(sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db))
        sessions_db.delete_platform(chat_id, sessions_db.PLATFORM_VINTED, db)
        legacy += sessions_db.delete_archive(chat_id, sessions_db.PLATFORM_VINTED, None, db)
        va.delete_all_credentials(chat_id, db)
        shorts = sorted(set(sessions_db.COOKIE_HOST_TO_DOMAIN.values()))
    else:
        existing = [
            s for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db)
            if s.domain == short
        ]
        legacy += len(existing)
        sessions_db.delete_domain(chat_id, sessions_db.PLATFORM_VINTED, short, db)
        legacy += sessions_db.delete_archive(chat_id, sessions_db.PLATFORM_VINTED, short, db)
        host = va.host_for_short(short)
        if host:
            va.delete_credentials(chat_id, host, db)
        shorts = [short]
    _clear_checkout_prefs(chat_id, shorts, config)

    result = RemovalResult(tuple(outcome), tuple(failed), legacy)
    owner = getattr(config, "owner_chat_id", None)
    if failed and owner and owner != chat_id:
        lines = "\n".join(
            f"• {html.escape(aid)} {html.escape(host)} ({html.escape(code)})\n"
            f"  <code>rm -rf \"{MAC_PROFILE_DIR_HINT.format(account_id=aid, host=host)}\"</code>"
            for aid, host, code in failed
        )
        await _send(
            bot, owner,
            "⚠️ Не вдалось видалити Chrome-профіль на Mac після видалення акаунта. "
            f"Видаліть вручну:\n{lines}",
        )
    return result
