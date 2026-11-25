"""Спільна логіка входу в Vinted через Mac-агента.

Використовують: форма Connect (oauth_server), кнопка «Повторити вхід на Mac» і CLI (B4),
тестовий акаунт (test_account_ui). Усе, що залежить від коду відповіді агента
(статус, текст для клієнта, наступний крок), живе тут в одному місці.

Пароль: приходить аргументом або з pending_credentials, іде лише в mac_client.login().
Ні в логи, ні в тексти винятків, ні в status_detail він не потрапляє.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

import mac_client
import vinted_accounts_db as va

logger = logging.getLogger(__name__)

DEFAULT_LOGIN_TIMEOUT_S = 300
STAGE_POLL_INTERVAL_S = 2.0

_CODE_RE = re.compile(r"[a-z_]{1,40}")

STAGE_TEXTS = {
    "idle": "Очікую відповіді Mac…",
    "opening": "Відкриваю Vinted на Mac…",
    "gates": "Закриваю банер cookies і вибираю країну…",
    "switching": "Перемикаю на форму входу…",
    "email_form": "Відкриваю вхід за email…",
    "typing": "Вводжу email і пароль…",
    "submitted": "Надіслано, чекаю відповіді Vinted…",
    "waiting_human": "Vinted не підтвердив вхід одразу: це може бути капча, код з пошти "
    "або невірні дані. Оператор перевіряє вікно на Mac…",
    "verifying": "Перевіряю, що вхід виконано…",
    "done": "Завершую…",
}

CODE_PROMPT_TEXT = "Vinted надіслав код на пошту. Введіть його в полі нижче."
CODE_TYPING_TEXT = "Вводжу код з пошти…"
CODE_FIELD_MISSING_TEXT = (
    "Код отримано, але поле для коду не знайдено. Оператор введе його у вікні Chrome на Mac…"
)


def stage_text(status: dict) -> str | None:
    """Text for an agent login status {'stage', 'detail'}; None when the stage is unknown."""
    stage = str(status.get("stage") or "")
    detail = str(status.get("detail") or "")
    if stage == "waiting_human" and detail == "email_code":
        return CODE_PROMPT_TEXT
    if stage == "waiting_human" and detail == "code_field_not_found":
        return CODE_FIELD_MISSING_TEXT
    if stage in ("typing", "submitted") and detail == "code":
        return CODE_TYPING_TEXT
    return STAGE_TEXTS.get(stage)


# код -> (заголовок, повідомлення, наступний крок)
CODE_INFO: dict[str, tuple[str, str, str]] = {
    "ok": (
        "✅ Готово",
        "Акаунт Vinted підключено.",
        "Закрийте вкладку й поверніться в Telegram.",
    ),
    "login_timeout": (
        "Потрібне підтвердження",
        "Vinted не підтвердив вхід. Це може бути капча, 2FA, код з пошти або невірні "
        "email чи пароль. Також перевірте, що акаунт створений саме у вибраному регіоні Vinted.",
        "Якщо дані та регіон вірні, оператор перевірить вікно Chrome на Mac. Потім натисніть "
        "«Повторити вхід на Mac» у меню «Мої акаунти» або відкрийте нове посилання Connect.",
    ),
    "datadome_challenge": (
        "Потрібне підтвердження",
        "Vinted показав перевірку на робота.",
        "Оператор пройде її на Mac. Після цього натисніть «Повторити вхід на Mac».",
    ),
    "blocked": (
        "Vinted обмежив доступ",
        "Vinted тимчасово обмежив доступ для цього акаунта.",
        "Повторні спроби протягом 3 годин не допоможуть і можуть погіршити ситуацію. "
        "Спробуйте пізніше.",
    ),
    "blocked_cooldown": (
        "Vinted обмежив доступ",
        "Після обмеження від Vinted ще триває пауза.",
        "Повторіть вхід після її завершення.",
    ),
    "profile_busy": (
        "Mac зайнятий",
        "Mac зараз виконує іншу операцію з цим акаунтом.",
        "Повторіть вхід за хвилину.",
    ),
    "login_busy": (
        "Вхід уже виконується",
        "Вхід для цього акаунта вже запущено.",
        "Зачекайте кілька хвилин і перевірте стан у «Мої акаунти».",
    ),
    "agent_unreachable": (
        "Mac недоступний",
        "Mac тимчасово недоступний.",
        "Спробуйте, коли він буде онлайн: кнопка «Повторити вхід на Mac».",
    ),
    "bad_credentials": (
        "Невірний email або пароль",
        "Vinted не прийняв email або пароль.",
        "Відкрийте нове посилання Connect і введіть дані ще раз.",
    ),
    "login_required": (
        "Сесія застаріла",
        "Сесія на Mac більше не діє.",
        "Повторіть вхід.",
    ),
    "login_error": (
        "Не вдалось",
        "Внутрішня помилка входу.",
        "Повторіть вхід або напишіть оператору.",
    ),
    "agent_auth": (
        "Помилка налаштування",
        "Mac відхилив секретний ключ сервера.",
        "Напишіть оператору: потрібно звірити MAC_AGENT_SECRET.",
    ),
    "agent_unconfigured": (
        "Помилка налаштування",
        "Не налаштовано зв'язок із Mac або ключ шифрування.",
        "Напишіть оператору.",
    ),
    "credentials_missing": (
        "Немає збереженого пароля",
        "Тимчасовий пароль уже видалено або минув термін зберігання.",
        "Відкрийте нове посилання Connect і введіть дані ще раз.",
    ),
}
_FALLBACK = (
    "Не вдалось",
    "Невідома відповідь Mac.",
    "Повторіть вхід або напишіть оператору.",
)


@dataclass(frozen=True)
class LoginOutcome:
    ok: bool
    code: str
    status: str
    title: str
    message: str
    next_step: str
    notify_operator: bool = False


def describe_code(code: str) -> tuple[str, str, str]:
    return CODE_INFO.get(code, _FALLBACK)


def _outcome(code: str, status: str, *, extra: str = "", operator: bool = False) -> LoginOutcome:
    title, message, next_step = describe_code(code)
    if extra:
        message = f"{message} {extra}"
    return LoginOutcome(
        ok=code == "ok",
        code=code,
        status=status,
        title=title,
        message=message,
        next_step=next_step,
        notify_operator=operator,
    )


async def _emit(on_stage: Callable[[str], Any] | None, text: str) -> None:
    if on_stage is None:
        return
    try:
        res = on_stage(text)
        if inspect.isawaitable(res):
            await res
    except Exception as exc:  # noqa: BLE001 - помилка показу стадії не має ламати вхід
        logger.warning("on_stage callback failed: %s", type(exc).__name__)


def _cooldown_note(blocked_until: float | None, now: float) -> str:
    if not blocked_until or blocked_until <= now:
        return ""
    minutes = int((blocked_until - now) // 60) + 1
    return f"Залишилось близько {minutes} хв."


async def run_login(
    chat_id: int,
    domain: str,
    *,
    encryption_key: str,
    db_path: str,
    account_id: str | None = None,
    credentials: dict | None = None,
    persist_credentials: bool = True,
    on_stage: Callable[[str], Any] | None = None,
    poll_interval_s: float | None = None,
    timeout_s: int = DEFAULT_LOGIN_TIMEOUT_S,
) -> LoginOutcome:
    """Один повний вхід: lock, пароль, виклик Mac, опитування стадій, статус акаунта.

    credentials: {'email','password'}. Якщо None, береться з pending_credentials
    (кнопка «Повторити вхід»). persist_credentials=True зберігає їх зашифрованими
    для повтору; для тестового акаунта (пароль лежить у test_account) вимикається.
    """
    if account_id is None:
        account_id = va.client_account_id(chat_id)
    acc = va.ensure_account(chat_id, domain, account_id, db_path)

    if credentials is None:
        if not encryption_key:
            return _outcome("agent_unconfigured", acc.status)
        credentials = va.get_credentials(chat_id, domain, encryption_key, db_path=db_path)
        if credentials is None:
            return _outcome("credentials_missing", acc.status)
    elif persist_credentials and not encryption_key:
        return _outcome("agent_unconfigured", acc.status)

    began = va.try_begin_login(account_id, domain, db_path=db_path)
    if began == "blocked":
        cur = va.get_account(account_id, domain, db_path)
        note = _cooldown_note(cur.blocked_until if cur else None, time.time())
        return _outcome("blocked_cooldown", va.BLOCKED, extra=note)
    if began == "busy":
        return _outcome("login_busy", va.LOGGING_IN)

    interval = STAGE_POLL_INTERVAL_S if poll_interval_s is None else poll_interval_s
    email = credentials["email"]
    password = credentials["password"]
    credentials = None
    result: dict = {}
    try:
        if persist_credentials:
            va.put_credentials(chat_id, domain, email, password, encryption_key, db_path=db_path)
        await _emit(on_stage, "Передаю вхід на Mac…")
        login_task = asyncio.ensure_future(
            asyncio.to_thread(mac_client.login, account_id, domain, email, password, timeout_s)
        )
        email = password = ""
        last_text = ""
        while True:
            done, _ = await asyncio.wait({login_task}, timeout=interval)
            if done:
                break
            if on_stage is not None:
                st = await asyncio.to_thread(mac_client.login_status, account_id)
                text = stage_text(st)
                if text and text != last_text:
                    last_text = text
                    await _emit(on_stage, text)
        result = login_task.result()
    except Exception as exc:  # noqa: BLE001 - лише ім'я типу, щоб не втратити пароль у логах
        logger.error("Vinted login flow failed: %s", type(exc).__name__)
        result = {"ok": False, "code": "login_error"}
    finally:
        email = password = ""

    code = _normalize_code(result)
    va.apply_agent_code(account_id, domain, code, detail=describe_code(code)[1], db_path=db_path)
    if code == "bad_credentials":
        va.delete_credentials(chat_id, domain, db_path)
    final = va.get_account(account_id, domain, db_path)
    status = final.status if final else va.ERROR
    return _outcome(code, status, operator=code == "blocked")


def _normalize_code(result: dict) -> str:
    if result.get("ok") is True:
        return "ok"
    code = str(result.get("code") or "")
    if code == "ok" or not _CODE_RE.fullmatch(code):
        return "login_error"
    return code


def run_login_blocking(*args, **kwargs) -> LoginOutcome:
    """Синхронна обгортка для потоків і CLI."""
    return asyncio.run(run_login(*args, **kwargs))


async def submit_login_code(chat_id: int, otp: str, *, account_id: str | None = None) -> dict:
    """Передає код з пошти у вхід, що вже виконується на Mac. Код не логується.

    Повертає лише {'ok', 'code'}: queued | no_login_running | bad_code | agent_* ...
    """
    if account_id is None:
        account_id = va.client_account_id(chat_id)
    result = await asyncio.to_thread(mac_client.login_code, account_id, otp)
    code = str(result.get("code") or "")
    if not _CODE_RE.fullmatch(code):
        code = "agent_error"
    return {"ok": result.get("ok") is True and code == "queued", "code": code}


# ---- перевірка сесії (без входу) -------------------------------------------------------

# Лише ці коди змінюють статус акаунта. profile_busy / agent_unreachable / agent_auth
# означають «не знаємо», тому робочий акаунт не переводимо в awaiting_login.
CHECK_CHANGES_STATUS = {"ok", "login_required", "blocked", "datadome_challenge"}

CHECK_TEXTS = {
    "ok": "сесія активна",
    "login_required": "сесія застаріла, потрібен новий вхід",
    "blocked": "Vinted тимчасово обмежив доступ",
    "datadome_challenge": "Vinted показує перевірку на робота, її має пройти оператор на Mac",
    "profile_busy": "Mac зайнятий, повторіть за хвилину",
    "agent_unreachable": "Mac недоступний",
    "agent_auth": "Mac відхилив секрет сервера, напишіть оператору",
    "agent_unconfigured": "зв'язок із Mac не налаштовано, напишіть оператору",
    "blocked_cooldown": "триває пауза після обмеження від Vinted",
    "login_busy": "вхід зараз виконується",
    "no_account": "акаунт не знайдено",
}


@dataclass(frozen=True)
class CheckOutcome:
    ok: bool
    code: str
    status: str
    message: str
    changed: bool


def _check_outcome(code: str, status: str, changed: bool = False) -> CheckOutcome:
    return CheckOutcome(
        ok=code == "ok",
        code=code,
        status=status,
        message=CHECK_TEXTS.get(code, f"помилка перевірки ({code})"),
        changed=changed,
    )


async def run_check(
    chat_id: int,
    domain: str,
    *,
    db_path: str,
    account_id: str | None = None,
) -> CheckOutcome:
    """session_check() на Mac для одного акаунта; оновлює статус лише за надійними кодами."""
    if account_id is None:
        account_id = va.client_account_id(chat_id)
    acc = va.get_account(account_id, domain, db_path)
    if acc is None:
        return _check_outcome("no_account", va.ERROR)
    now = time.time()
    if acc.blocked_until and acc.blocked_until > now:
        return _check_outcome("blocked_cooldown", va.BLOCKED)
    if acc.status == va.LOGGING_IN and now - acc.updated_at < va.LOGIN_STALE_S:
        return _check_outcome("login_busy", va.LOGGING_IN)

    result = await asyncio.to_thread(mac_client.session_check, account_id, domain)
    code = _normalize_code(result)
    if result.get("ok") is True and result.get("logged_in") is False:
        code = "login_required"
    if code in CHECK_CHANGES_STATUS:
        status = va.apply_agent_code(
            account_id, domain, code, detail=CHECK_TEXTS.get(code, ""),
            source=va.SOURCE_CHECK, db_path=db_path,
        )
        return _check_outcome(code, status, changed=status != acc.status)
    return _check_outcome(code, acc.status)


def run_check_blocking(*args, **kwargs) -> CheckOutcome:
    return asyncio.run(run_check(*args, **kwargs))
