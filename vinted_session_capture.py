"""Playwright: отримати storage_state після логіну клієнта (для Connect-порталу).

Пароль лише в RAM на час логіну — у БД не пишеться (лише cookies blob).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
}

LOGGED_IN_SELECTOR = "[data-testid='header--user-menu']"
LOGIN_TIMEOUT_MS = int(os.getenv("VINTED_CONNECT_LOGIN_TIMEOUT_MS", str(3 * 60 * 1000)))


@dataclass(frozen=True)
class CaptureResult:
    ok: bool
    storage_state: dict | None
    domain: str
    message: str


def _truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


async def capture_with_credentials(
    *,
    domain: str,
    email: str,
    password: str,
    headless: bool | None = None,
) -> CaptureResult:
    """Логін email/password у headless (або headed) Chromium → storage_state."""
    domain = (domain or "de").strip().lower()
    host = DOMAIN_HOSTS.get(domain)
    if host is None:
        return CaptureResult(False, None, domain, f"Невідомий domain={domain!r}")

    email = (email or "").strip()
    if not email or not password:
        return CaptureResult(False, None, domain, "Потрібні email і пароль.")

    if headless is None:
        headless = not _truthy("VINTED_CONNECT_HEADED", "0")

    try:
        from playwright.async_api import async_playwright, TimeoutError as PwTimeout
    except ImportError:
        return CaptureResult(
            False,
            None,
            domain,
            "playwright не встановлений на сервері oauth_server.",
        )

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(
            locale="de-DE" if domain == "de" else "en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = await context.new_page()
        try:
            # Прямий sign-in; UI Vinted міняється — кілька стратегій.
            await page.goto(
                f"https://www.{host}/",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            # Cookie banner (ігноруємо помилки)
            for sel in (
                "button:has-text('Accept')",
                "button:has-text('Akzeptieren')",
                "button:has-text('Tout accepter')",
                "[id*='onetrust-accept']",
            ):
                try:
                    btn = page.locator(sel).first
                    if await btn.count() and await btn.is_visible():
                        await btn.click(timeout=2000)
                        break
                except Exception:
                    pass

            # Відкрити форму логіну
            opened = False
            for sel in (
                "[data-testid='header--login-button']",
                "a[href*='signup']",
                "a[href*='signin']",
                "button:has-text('Log in')",
                "button:has-text('Anmelden')",
                "button:has-text('Se connecter')",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=5000)
                        opened = True
                        break
                except Exception:
                    continue
            if not opened:
                await page.goto(
                    f"https://www.{host}/member/signup/signin",
                    wait_until="domcontentloaded",
                    timeout=60_000,
                )

            # Email step (іноді окремий)
            email_filled = False
            for sel in (
                "input[name='username']",
                "input[name='email']",
                "input[type='email']",
                "input[autocomplete='username']",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.fill(email, timeout=5000)
                        email_filled = True
                        break
                except Exception:
                    continue
            if not email_filled:
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Не знайдено поле email (змінився UI Vinted або капча).",
                )

            # Continue / next
            for sel in (
                "button[type='submit']",
                "button:has-text('Continue')",
                "button:has-text('Weiter')",
                "button:has-text('Continuer')",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=3000)
                        break
                except Exception:
                    continue

            await page.wait_for_timeout(800)

            pwd_filled = False
            for sel in (
                "input[name='password']",
                "input[type='password']",
                "input[autocomplete='current-password']",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.fill(password, timeout=5000)
                        pwd_filled = True
                        break
                except Exception:
                    continue
            if not pwd_filled:
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Не знайдено поле пароля (2FA/капча/інший крок).",
                )

            for sel in (
                "button[type='submit']",
                "button:has-text('Log in')",
                "button:has-text('Anmelden')",
                "button:has-text('Se connecter')",
            ):
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=3000)
                        break
                except Exception:
                    continue

            try:
                await page.wait_for_selector(
                    LOGGED_IN_SELECTOR, timeout=LOGIN_TIMEOUT_MS
                )
            except PwTimeout:
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Логін не підтверджено (капча/2FA/невірний пароль). "
                    "Спробуйте ще раз або зверніться до оператора.",
                )

            state = await context.storage_state()
            await browser.close()
            return CaptureResult(True, state, domain, "ok")
        except Exception as exc:
            logger.exception("Vinted connect capture failed")
            try:
                await browser.close()
            except Exception:
                pass
            return CaptureResult(False, None, domain, f"Помилка браузера: {exc}")
