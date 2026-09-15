"""Custodial Vinted-сесія (Playwright): check + prepare_checkout до кнопки Pay.

Оплату (останній клік Pay) робить людина на сайті. Бот лише:
item → Buy → екран checkout з видимою кнопкою оплати → повертає URL.
"""

from __future__ import annotations

import json
import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import sessions_db
import vinted_checkout_selectors as checkout_sel

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
}

LOGGED_IN_SELECTOR = "[data-testid='header--user-menu']"
CHECK_TIMEOUT_MS = 15_000
NAV_TIMEOUT_MS = 45_000
STEP_TIMEOUT_MS = 25_000


@dataclass(frozen=True)
class SessionCheckResult:
    ok: bool
    domain: str
    message: str


@dataclass(frozen=True)
class PrepareCheckoutResult:
    ok: bool
    domain: str
    checkout_url: str
    message: str
    pay_selector_found: str = ""


def _domain_from_item_url(item_url: str) -> str | None:
    host = (urlparse(item_url).hostname or "").lower().removeprefix("www.")
    for code, known in DOMAIN_HOSTS.items():
        if host == known or host.endswith("." + known):
            return code
    if "vinted.co.uk" in host:
        return "uk"
    if "vinted." in host:
        # vinted.de / .fr / .com / …
        tld = host.rsplit(".", 1)[-1]
        if tld in DOMAIN_HOSTS:
            return tld
    return None


def _write_storage_state(storage_state: dict) -> Path:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", delete=False, encoding="utf-8"
    ) as tmp:
        json.dump(storage_state, tmp)
        return Path(tmp.name)


async def check_session(
    chat_id: int,
    encryption_key: str,
    db_path: str,
    *,
    domain: str | None = None,
    headless: bool = True,
) -> SessionCheckResult:
    """Завантажує blob з БД і перевіряє logged-in у браузері. Оновлює status."""
    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if s.status == sessions_db.STATUS_ACTIVE
    ]
    if not sessions:
        return SessionCheckResult(False, "", "Немає активної Vinted-сесії.")

    target = next((s for s in sessions if domain and s.domain == domain), None)
    if target is None:
        target = sessions[0]

    storage_state = sessions_db.load_blob(
        chat_id,
        sessions_db.PLATFORM_VINTED,
        target.domain,
        encryption_key,
        db_path,
    )
    if storage_state is None:
        return SessionCheckResult(False, target.domain, "Не вдалось розшифрувати сесію.")

    host = DOMAIN_HOSTS.get(target.domain, DOMAIN_HOSTS["de"])
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return SessionCheckResult(
            False,
            target.domain,
            "playwright не встановлений (pip install playwright && playwright install chromium).",
        )

    tmp_path: Path | None = None
    try:
        tmp_path = _write_storage_state(storage_state)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(storage_state=str(tmp_path))
                page = await context.new_page()
                await page.goto(f"https://www.{host}/", wait_until="domcontentloaded")
                await page.wait_for_selector(
                    LOGGED_IN_SELECTOR, timeout=CHECK_TIMEOUT_MS
                )
            finally:
                await browser.close()
    except Exception as exc:
        logger.warning(
            "Vinted session check failed chat_id=%s domain=%s: %s",
            chat_id,
            target.domain,
            exc,
        )
        sessions_db.set_session_status(
            chat_id,
            sessions_db.PLATFORM_VINTED,
            target.domain,
            sessions_db.STATUS_INVALID,
            db_path=db_path,
        )
        return SessionCheckResult(
            False,
            target.domain,
            "Сесія невалідна або селектор застарів. Зробіть re-login і імпорт знову.",
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    sessions_db.set_session_status(
        chat_id,
        sessions_db.PLATFORM_VINTED,
        target.domain,
        sessions_db.STATUS_ACTIVE,
        touch_validated=True,
        db_path=db_path,
    )
    return SessionCheckResult(
        True,
        target.domain,
        f"Сесія {target.domain} активна (logged-in без нового логіну).",
    )


async def _click_first(page, selectors: list[str], *, timeout_ms: int) -> str | None:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout_ms)
            await loc.click(timeout=timeout_ms)
            return sel
        except Exception:
            continue
    return None


async def _wait_first_visible(page, selectors: list[str], *, timeout_ms: int) -> str | None:
    # Короткий бюджет на кожен селектор, щоб пройти список швидко.
    per = max(2_000, timeout_ms // max(len(selectors), 1))
    for sel in selectors:
        try:
            await page.locator(sel).first.wait_for(state="visible", timeout=per)
            return sel
        except Exception:
            continue
    return None


async def prepare_checkout(
    chat_id: int,
    item_url: str,
    encryption_key: str,
    db_path: str,
    *,
    domain: str | None = None,
    headless: bool = True,
) -> PrepareCheckoutResult:
    """Відкриває лот custodial-сесією, тисне Buy, чекає екран Pay (без кліку Pay).

    Повертає checkout_url — його можна відкрити в браузері, де є логін того ж
    Vinted-акаунта (телефон/ПК), щоб людина натиснула «Оплатити».
    """
    prefer = domain or _domain_from_item_url(item_url)
    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if s.status == sessions_db.STATUS_ACTIVE
    ]
    if not sessions:
        return PrepareCheckoutResult(
            False, prefer or "", "", "Немає активної Vinted-сесії. Імпортуйте через /account."
        )

    target = next((s for s in sessions if prefer and s.domain == prefer), None)
    if target is None:
        target = sessions[0]

    storage_state = sessions_db.load_blob(
        chat_id,
        sessions_db.PLATFORM_VINTED,
        target.domain,
        encryption_key,
        db_path,
    )
    if storage_state is None:
        return PrepareCheckoutResult(
            False, target.domain, "", "Не вдалось розшифрувати сесію."
        )

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return PrepareCheckoutResult(
            False,
            target.domain,
            "",
            "playwright не встановлений (pip install playwright && playwright install chromium).",
        )

    tmp_path: Path | None = None
    try:
        tmp_path = _write_storage_state(storage_state)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(storage_state=str(tmp_path))
                page = await context.new_page()
                page.set_default_timeout(STEP_TIMEOUT_MS)

                await page.goto(
                    item_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
                )

                # Cookies / consent
                for consent in (
                    "button:has-text('Accept')",
                    "button:has-text('Akzeptieren')",
                    "button:has-text('Tout accepter')",
                    "[id*='onetrust-accept']",
                ):
                    try:
                        btn = page.locator(consent).first
                        if await btn.is_visible(timeout=1_500):
                            await btn.click(timeout=2_000)
                            break
                    except Exception:
                        pass

                bought = await _click_first(
                    page, checkout_sel.BUY_BUTTON_SELECTORS, timeout_ms=STEP_TIMEOUT_MS
                )
                if not bought:
                    html = ""
                    try:
                        html = await page.content()
                    except Exception:
                        pass
                    pending = checkout_sel.propose_from_failure(
                        "buy",
                        page.url,
                        html[:80_000],
                        list(checkout_sel.BUY_BUTTON_SELECTORS[:3]),
                    )
                    extra = (
                        f" Proposal checkout selectors: /approve_extractor {pending.id}"
                        if pending
                        else ""
                    )
                    return PrepareCheckoutResult(
                        False,
                        target.domain,
                        page.url,
                        "Не знайдено кнопку Buy на сторінці лота."
                        " Селектори застаріли або лот недоступний." + extra,
                    )

                # Іноді після Buy з’являється підтвердження / вибір доставки
                for mid in (
                    "button:has-text('Continue')",
                    "button:has-text('Weiter')",
                    "button:has-text('Continuer')",
                    "button:has-text('Confirm')",
                    "button:has-text('Bestätigen')",
                ):
                    try:
                        loc = page.locator(mid).first
                        if await loc.is_visible(timeout=2_000):
                            # Не клікаємо Pay — лише проміжні Continue
                            text = (await loc.inner_text()).strip().lower()
                            if any(p in text for p in ("pay", "zahl", "payer", "оплат")):
                                continue
                            await loc.click(timeout=3_000)
                    except Exception:
                        pass

                pay_sel = await _wait_first_visible(
                    page,
                    checkout_sel.PAY_SCREEN_SELECTORS,
                    timeout_ms=STEP_TIMEOUT_MS,
                )
                checkout_url = page.url
                if not pay_sel:
                    # URL checkout без видимої кнопки — все одно віддаємо URL
                    html = ""
                    try:
                        html = await page.content()
                    except Exception:
                        pass
                    pending = checkout_sel.propose_from_failure(
                        "pay_screen",
                        checkout_url,
                        html[:80_000],
                        list(checkout_sel.PAY_SCREEN_SELECTORS[:3]),
                    )
                    if "/checkout" in checkout_url or "transaction" in checkout_url:
                        msg = (
                            "Відкрито checkout URL, але кнопка Pay не розпізнана селекторами. "
                            "Відкрийте посилання будучи залогіненим у той самий акаунт."
                        )
                        if pending:
                            msg += f" Proposal: /approve_extractor {pending.id}"
                        return PrepareCheckoutResult(
                            True, target.domain, checkout_url, msg, ""
                        )
                    return PrepareCheckoutResult(
                        False,
                        target.domain,
                        checkout_url,
                        "Після Buy не з’явився екран оплати."
                        + (
                            f" Proposal: /approve_extractor {pending.id}"
                            if pending
                            else ""
                        ),
                    )

                sessions_db.set_session_status(
                    chat_id,
                    sessions_db.PLATFORM_VINTED,
                    target.domain,
                    sessions_db.STATUS_ACTIVE,
                    touch_validated=True,
                    db_path=db_path,
                )
                return PrepareCheckoutResult(
                    True,
                    target.domain,
                    checkout_url,
                    "Checkout підготовлено. Відкрийте посилання (той самий Vinted-акаунт) "
                    "і натисніть «Оплатити» самостійно.",
                    pay_sel,
                )
            finally:
                await browser.close()
    except Exception as exc:
        logger.exception(
            "prepare_checkout failed chat_id=%s domain=%s url=%s",
            chat_id,
            target.domain,
            item_url,
        )
        return PrepareCheckoutResult(
            False, target.domain, "", f"Помилка Playwright checkout: {exc}"
        )
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
