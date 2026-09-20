"""Playwright: отримати storage_state після логіну клієнта (для Connect-порталу).

Пароль лише в RAM на час логіну — у БД не пишеться (лише cookies blob).

UI Vinted (2025+): спочатку модалка → «Continue with email» →
email → Continue → password. Без кліку по email-кнопці поле username
часто ще не в DOM → «Не знайдено поле email».

Datadome: Connect з «голого» DC IP сервера майже завжди капча.
Трафік іде через той самий residential/Mac проксі що й парсер
(VINTED_HTTP_PROXY / пул), інакше логін не пройде.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
}

DOMAIN_LOCALES = {
    "de": "de-DE",
    "fr": "fr-FR",
    "uk": "en-GB",
    "us": "en-US",
}

LOGGED_IN_SELECTORS = (
    "[data-testid='header--user-menu']",
    "[data-testid='user-menu']",
    "a[href*='/member/'][data-testid]",
    "[data-testid='header-user-menu']",
)

LOGIN_TIMEOUT_MS = int(os.getenv("VINTED_CONNECT_LOGIN_TIMEOUT_MS", str(3 * 60 * 1000)))

_CAPTCHA_HINT = (
    "Vinted показав капчу/антибот (Datadome). "
    "Connect має йти через residential IP (Mac-тунель 🟢 або Webshare), "
    "не з голого DC сервера. Перевір /vinted_proxies → Mac/preferred 🟢, "
    "потім нове посилання Connect у Telegram (Мої акаунти → Підключити Vinted)."
)

_EMAIL_INPUT_SELECTORS = (
    "input[name='username']",
    "input[name='email']",
    "input[type='email']",
    "input[autocomplete='username']",
    "input[autocomplete='email']",
    "[data-testid='auth--email']",
    "[data-testid='email']",
    "input[id*='email' i]",
    "input[id*='username' i]",
    "input[placeholder*='mail' i]",
    "input[placeholder*='E-Mail' i]",
)

_LOGIN_EMAIL_CLICKS = (
    "[data-testid='auth-select-type--login-email']",
    "[data-testid*='login-email']",
    "[data-testid*='LoginEmail']",
    "button:has-text('Log in with email')",
    "button:has-text('Continue with email')",
    "a:has-text('Continue with email')",
    "a:has-text('Log in with email')",
    "[role='button']:has-text('Continue with email')",
    "[role='button']:has-text('Log in with email')",
    "span:has-text('Continue with email')",
    "button:has-text('Mit E-Mail anmelden')",
    "button:has-text('Mit E-Mail fortfahren')",
    "button:has-text('Continuer avec une adresse e-mail')",
    "button:has-text('Se connecter avec une adresse e-mail')",
    "button:has-text('Continue with Email')",
    "a:has-text('Einloggen')",
    "button:has-text('Einloggen')",
    "button:has-text('E-Mail')",
    "button:has-text('e-mail')",
    "button:has-text('email')",
)

_REGISTER_EMAIL_CLICKS = (
    "[data-testid='auth-select-type--register-email']",
    "[data-testid*='register-email']",
    "button:has-text('Sign up with email')",
    "button:has-text('Continue with email')",
    "a:has-text('Sign up with email')",
    "[role='button']:has-text('Sign up with email')",
    "a:has-text('registriere dich mit E-Mail')",
    "button:has-text('Mit E-Mail registrieren')",
    "button:has-text('E-Mail')",
    "button:has-text('email')",
)


@dataclass(frozen=True)
class CaptureResult:
    ok: bool
    storage_state: dict | None
    domain: str
    message: str


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _playwright_proxy(proxy_url: str) -> dict:
    from vinted_proxy_pool import playwright_proxy_config

    return playwright_proxy_config(proxy_url)


def _resolve_connect_proxy() -> str | None:
    """Проксі для Connect: явный env → пул (Mac preferred) → VINTED_HTTP_PROXY."""
    from vinted_proxy_pool import resolve_browser_proxy

    return resolve_browser_proxy()


async def _click_first(page, selectors: tuple[str, ...] | list[str], *, timeout: int = 4000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            try:
                await loc.scroll_into_view_if_needed(timeout=min(timeout, 2000))
            except Exception:
                pass
            if not await loc.is_visible():
                try:
                    await loc.click(timeout=timeout, force=True)
                    return True
                except Exception:
                    continue
            await loc.click(timeout=timeout)
            return True
        except Exception:
            continue
    return False


async def _fill_first(page, selectors: tuple[str, ...] | list[str], value: str, *, timeout: int = 8000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.click(timeout=min(timeout, 3000))
            await loc.fill(value, timeout=timeout)
            return True
        except Exception:
            continue
    return False


async def _email_field_visible(page) -> bool:
    for sel in (
        "input[name='username']",
        "input[name='email']",
        "input[type='email']",
        "input[autocomplete='username']",
        "input[autocomplete='email']",
        "[data-testid='auth--email']",
        "[data-testid='email']",
        "input[id*='email' i]",
        "input[placeholder*='mail' i]",
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


async def _click_by_text_fuzzy(page, patterns: tuple[str, ...]) -> bool:
    for pat in patterns:
        try:
            loc = page.get_by_text(re.compile(pat, re.I)).first
            if await loc.count() == 0:
                continue
            await loc.click(timeout=4000, force=True)
            return True
        except Exception:
            continue
    return False


async def _reveal_email_form(page, *, mode: str) -> bool:
    clicks = _REGISTER_EMAIL_CLICKS if mode == "register" else _LOGIN_EMAIL_CLICKS
    fuzzy = (
        (
            r"sign\s*up\s*with\s*e-?mail",
            r"continue\s*with\s*e-?mail",
            r"registriere dich mit E-Mail",
            r"mit\s*E-Mail",
        )
        if mode == "register"
        else (
            r"log\s*in\s*with\s*e-?mail",
            r"continue\s*with\s*e-?mail",
            r"Einloggen",
            r"mit\s*E-Mail",
        )
    )
    for attempt in range(1, 4):
        if await _email_field_visible(page):
            return True
        if not await _click_first(page, clicks, timeout=5000):
            await _click_by_text_fuzzy(page, fuzzy)
        await page.wait_for_timeout(900 + attempt * 400)
        if await _email_field_visible(page):
            return True
    return await _email_field_visible(page)


async def _page_looks_like_captcha(page) -> bool:
    try:
        html = (await page.content()).lower()
    except Exception:
        return False
    needles = (
        "datadome",
        "captcha",
        "cf-challenge",
        "challenge-platform",
        "geo.captcha",
        "please verify you are a human",
        "unusual traffic",
    )
    return any(n in html for n in needles)


async def _dump_debug(page, domain: str, tag: str) -> str | None:
    dump_dir = Path(os.getenv("DEBUG_DUMP_DIR", "debug_dumps"))
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = dump_dir / f"vinted_connect_{domain}_{tag}_{stamp}.png"
        await page.screenshot(path=str(path), full_page=True)
        logger.warning("Vinted connect debug screenshot: %s", path)
        return str(path)
    except Exception:
        logger.exception("Could not save connect screenshot")
        return None
