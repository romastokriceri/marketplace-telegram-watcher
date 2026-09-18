"""Playwright: отримати storage_state після логіну клієнта (для Connect-порталу).

Пароль лише в RAM на час логіну — у БД не пишеться (лише cookies blob).

UI Vinted (2025+): спочатку модалка Log in → «Continue with email» →
email → Continue → password. Без кліку по email-кнопці поле username
часто ще не в DOM → «Не знайдено поле email».

Datadome: Connect з «голого» DC IP сервера майже завжди капча.
Трафік іде через той самий residential/Mac проксі що й парсер
(VINTED_HTTP_PROXY / пул), інакше логін не пройде.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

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
    "потім нове посилання Connect. "
    "Або: залогінься в звичайному браузері → експорт cookies → імпорт сесії в боті."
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
    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    scheme = parsed.scheme or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    conf: dict = {"server": f"{scheme}://{host}:{port}"}
    if parsed.username:
        conf["username"] = parsed.username
        conf["password"] = parsed.password or ""
    return conf


def _resolve_connect_proxy() -> str | None:
    """Проксі для Connect: явный env → пул (Mac preferred) → VINTED_HTTP_PROXY."""
    explicit = os.getenv("VINTED_CONNECT_PROXY", "").strip()
    if explicit:
        return explicit
    # За замовчуванням ON — без проксі Datadome на DC майже гарантований.
    if not _truthy("VINTED_CONNECT_USE_PROXY", "1"):
        return None
    try:
        from vinted_proxy_pool import get_pool, preferred_proxy_url, probe_proxy

        pool = get_pool()
        pref = preferred_proxy_url()
        if pref and probe_proxy(pref, timeout=2.0):
            return pref
        url = pool.current()
        if url:
            return url
    except Exception:
        logger.debug("Connect proxy pool unavailable", exc_info=True)
    return os.getenv("VINTED_HTTP_PROXY", "").strip() or None


async def _click_first(page, selectors: tuple[str, ...] | list[str], *, timeout: int = 4000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            if not await loc.is_visible():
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
            await loc.fill(value, timeout=timeout)
            return True
        except Exception:
            continue
    return False


async def _dismiss_cookies(page) -> None:
    await _click_first(
        page,
        (
            "#onetrust-accept-btn-handler",
            "[id*='onetrust-accept']",
            "button:has-text('Accept all')",
            "button:has-text('Accept All')",
            "button:has-text('Accept')",
            "button:has-text('Akzeptieren')",
            "button:has-text('Alles akzeptieren')",
            "button:has-text('Tout accepter')",
            "button:has-text('Accepter')",
            "button:has-text('Allow all')",
            "button:has-text('Agree')",
        ),
        timeout=2500,
    )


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


async def capture_with_credentials(
    *,
    domain: str,
    email: str,
    password: str,
    headless: bool | None = None,
    proxy_url: str | None = None,
) -> CaptureResult:
    """Логін email/password у Chromium → storage_state.

    proxy_url: якщо None — береться з пулу/Mac (див. _resolve_connect_proxy).
    """
    domain = (domain or "de").strip().lower()
    host = DOMAIN_HOSTS.get(domain)
    if host is None:
        return CaptureResult(False, None, domain, f"Невідомий domain={domain!r}")

    email = (email or "").strip()
    if not email or not password:
        return CaptureResult(False, None, domain, "Потрібні email і пароль.")

    if headless is None:
        headless = not _truthy("VINTED_CONNECT_HEADED", "0")

    if proxy_url is None:
        proxy_url = _resolve_connect_proxy()

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return CaptureResult(
            False,
            None,
            domain,
            "playwright не встановлений на сервері oauth_server.",
        )

    launch_kwargs: dict = {
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    if proxy_url:
        launch_kwargs["proxy"] = _playwright_proxy(proxy_url)
        logger.info(
            "Vinted Connect via proxy %s (domain=%s)",
            proxy_url.split("@")[-1] if "@" in proxy_url else proxy_url,
            domain,
        )
    else:
        logger.warning(
            "Vinted Connect WITHOUT proxy — DC IP майже завжди Datadome. "
            "Підніми Mac-тунель або VINTED_PROXY_LIST_URL."
        )

    async with async_playwright() as p:
        browser = await p.chromium.launch(**launch_kwargs)
        context = await browser.new_context(
            locale=DOMAIN_LOCALES.get(domain, "en-US"),
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = await context.new_page()
        try:
            signin_urls = (
                f"https://www.{host}/member/signup/signin",
                f"https://www.{host}/member/signup/select_type?ref_url=%2F",
                f"https://www.{host}/",
            )
            for url in signin_urls:
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    break
                except Exception:
                    continue

            await page.wait_for_timeout(1200)
            await _dismiss_cookies(page)
            await page.wait_for_timeout(500)

            if await _page_looks_like_captcha(page):
                await _dump_debug(page, domain, "captcha_early")
                if proxy_url:
                    try:
                        from vinted_proxy_pool import get_pool

                        get_pool().mark_bad(proxy_url, seconds=600.0)
                    except Exception:
                        pass
                await browser.close()
                return CaptureResult(False, None, domain, _CAPTCHA_HINT)

            await _click_first(
                page,
                (
                    "[data-testid='header--login-button']",
                    "[data-testid='auth-select-type--login-email']",
                    "a[href*='/member/signup/signin']",
                    "a[href*='signin']",
                    "button:has-text('Log in')",
                    "button:has-text('Anmelden')",
                    "button:has-text('Se connecter')",
                    "a:has-text('Log in')",
                    "a:has-text('Anmelden')",
                ),
            )
            await page.wait_for_timeout(800)

            await _click_first(
                page,
                (
                    "[data-testid='auth-select-type--login-email']",
                    "[data-testid='auth-select-type--register-email']",
                    "button:has-text('Continue with email')",
                    "button:has-text('Log in with email')",
                    "button:has-text('Sign up with email')",
                    "a:has-text('Continue with email')",
                    "button:has-text('Mit E-Mail fortfahren')",
                    "button:has-text('Mit E-Mail anmelden')",
                    "button:has-text('E-Mail')",
                    "button:has-text('Continuer avec une adresse e-mail')",
                    "button:has-text('e-mail')",
                    "button:has-text('email')",
                    "[data-testid*='email']",
                ),
            )
            await page.wait_for_timeout(1000)

            email_filled = await _fill_first(
                page,
                (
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
                ),
                email,
                timeout=10_000,
            )
            if not email_filled:
                dump = await _dump_debug(page, domain, "no_email")
                captcha = await _page_looks_like_captcha(page)
                await browser.close()
                extra = f" Screenshot: {dump}." if dump else ""
                if captcha:
                    return CaptureResult(False, None, domain, _CAPTCHA_HINT + extra)
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Не знайдено поле email. Часто треба спочатку "
                    "«Continue with email», або Vinted змінив UI / показав капчу."
                    + extra,
                )

            await _click_first(
                page,
                (
                    "button[type='submit']",
                    "[data-testid='auth--submit-button']",
                    "button:has-text('Continue')",
                    "button:has-text('Weiter')",
                    "button:has-text('Continuer')",
                    "button:has-text('Next')",
                ),
            )
            await page.wait_for_timeout(1200)

            pwd_filled = await _fill_first(
                page,
                (
                    "input[name='password']",
                    "input[type='password']",
                    "input[autocomplete='current-password']",
                    "[data-testid='auth--password']",
                    "[data-testid='password']",
                ),
                password,
                timeout=12_000,
            )
            if not pwd_filled:
                dump = await _dump_debug(page, domain, "no_password")
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Не знайдено поле пароля (2FA/капча/інший крок)."
                    + (f" Screenshot: {dump}." if dump else ""),
                )

            await _click_first(
                page,
                (
                    "button[type='submit']",
                    "[data-testid='auth--submit-button']",
                    "button:has-text('Log in')",
                    "button:has-text('Anmelden')",
                    "button:has-text('Se connecter')",
                    "button:has-text('Continue')",
                ),
            )

            logged_in = False
            deadline = time.monotonic() + LOGIN_TIMEOUT_MS / 1000.0
            while time.monotonic() < deadline:
                for sel in LOGGED_IN_SELECTORS:
                    try:
                        loc = page.locator(sel).first
                        if await loc.count() and await loc.is_visible():
                            logged_in = True
                            break
                    except Exception:
                        continue
                if logged_in:
                    break
                cookies = await context.cookies()
                names = {c.get("name", "") for c in cookies}
                if "access_token_web" in names or "refresh_token_web" in names:
                    logged_in = True
                    break
                if await _page_looks_like_captcha(page):
                    await _dump_debug(page, domain, "captcha_after_login")
                    if proxy_url:
                        try:
                            from vinted_proxy_pool import get_pool

                            get_pool().mark_bad(proxy_url, seconds=600.0)
                        except Exception:
                            pass
                    await browser.close()
                    return CaptureResult(False, None, domain, _CAPTCHA_HINT)
                await page.wait_for_timeout(1000)

            if not logged_in:
                await _dump_debug(page, domain, "login_timeout")
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Логін не підтверджено (капча/2FA/невірний пароль/регіон). "
                    "Перевір email+пароль для обраного домену (uk/fr/us). "
                    "Якщо знову Datadome — Mac 🟢 у /vinted_proxies і нове Connect.",
                )

            state = await context.storage_state()
            await browser.close()
            return CaptureResult(True, state, domain, "ok")
        except Exception as exc:
            logger.exception("Vinted connect capture failed")
            try:
                await _dump_debug(page, domain, "exception")
            except Exception:
                pass
            try:
                await browser.close()
            except Exception:
                pass
            return CaptureResult(False, None, domain, f"Помилка браузера: {exc}")
