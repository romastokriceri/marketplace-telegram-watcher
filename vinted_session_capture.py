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

logger = logging.getLogger(__name__)

DOMAIN_HOSTS = {
    "de": "vinted.de",
    "fr": "vinted.fr",
    "uk": "vinted.co.uk",
    "us": "vinted.com",
    "es": "vinted.es",
    "it": "vinted.it",
    "pl": "vinted.pl",
}

DOMAIN_LOCALES = {
    "de": "de-DE",
    "fr": "fr-FR",
    "uk": "en-GB",
    "us": "en-US",
    "es": "es-ES",
    "it": "it-IT",
    "pl": "pl-PL",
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
    "Connect має йти через residential (Webshare пул або Mac 🟢). "
    "Mac вимкнений → /vinted_proxies має показати ready ≥ 1 з твоїх 2 IP, "
    "потім нове посилання: Мої акаунти → Підключити Vinted → Увійти."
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
    """Проксі для Connect: explicit → пул, Mac лише як backup якщо живий."""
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
                # інколи кнопка в DOM, але «невидима» через анімацію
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
    selectors = (
        "input[name='username']",
        "input[name='email']",
        "input[type='email']",
        "input[autocomplete='username']",
        "input[autocomplete='email']",
        "[data-testid='auth--email']",
        "[data-testid='email']",
        "input[id*='email' i]",
        "input[placeholder*='mail' i]",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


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
    "div:has-text('Continue with email')",
    "button:has-text('Mit E-Mail anmelden')",
    "button:has-text('Mit E-Mail fortfahren')",
    "a:has-text('Mit E-Mail anmelden')",
    "button:has-text('Continuer avec une adresse e-mail')",
    "button:has-text('Se connecter avec une adresse e-mail')",
    "button:has-text('Continuar con email')",
    "button:has-text('Continuar con el email')",
    "button:has-text('Inicia sesión con el email')",
    "button:has-text('Accedi con email')",
    "button:has-text('Continua con email')",
    "button:has-text('Zaloguj się przez e-mail')",
    "button:has-text('Kontynuuj przez e-mail')",
    "button:has-text('Continue with Email')",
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
    # DE модалка після Cloudflare: «registriere dich mit E-Mail»
    "a:has-text('registriere dich mit E-Mail')",
    "button:has-text('registriere dich mit E-Mail')",
    "span:has-text('registriere dich mit E-Mail')",
    "a:has-text('mit E-Mail')",
    "button:has-text('Mit E-Mail registrieren')",
    "button:has-text('S’inscrire avec une adresse e-mail')",
    "a:has-text('regístrate con tu email')",
    "button:has-text('Regístrate con email')",
    "a:has-text('registrati con email')",
    "button:has-text('Registrati con email')",
    "a:has-text('zarejestruj się przez e-mail')",
    "button:has-text('Zarejestruj się przez e-mail')",
    "button:has-text('Kontynuuj przez e-mail')",
    "button:has-text('E-Mail')",
    "button:has-text('email')",
)


async def _click_by_text_fuzzy(page, patterns: tuple[str, ...]) -> bool:
    """Клік по видимому тексту (Vinted часто кладе label у span всередині button)."""
    import re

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
    """До 3 спроб відкрити крок з полем email (Continue with email)."""
    clicks = _REGISTER_EMAIL_CLICKS if mode == "register" else _LOGIN_EMAIL_CLICKS
    fuzzy = (
        (
            r"sign\s*up\s*with\s*e-?mail",
            r"continue\s*with\s*e-?mail",
            r"registriere dich mit E-Mail",
            r"mit\s*E-Mail",
            r"adresse\s*e-?mail",
        )
        if mode == "register"
        else (
            r"log\s*in\s*with\s*e-?mail",
            r"continue\s*with\s*e-?mail",
            r"mit\s*e-?mail\s*anmelden",
            r"mit\s*e-?mail\s*fortfahren",
            r"connecter.*e-?mail",
            r"continue\s*with\s*email",
        )
    )
    for attempt in range(1, 4):
        if await _email_field_visible(page):
            return True
        clicked = await _click_first(page, clicks, timeout=5000)
        if not clicked:
            clicked = await _click_by_text_fuzzy(page, fuzzy)
        await page.wait_for_timeout(900 + attempt * 400)
        if await _email_field_visible(page):
            return True
        logger.info(
            "Vinted connect: email form not visible after click attempt %s",
            attempt,
        )
    return await _email_field_visible(page)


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
        html = await page.content()
    except Exception:
        return False
    from vinted_antibot import html_looks_like_hard_challenge

    return html_looks_like_hard_challenge(html)


async def _wait_out_human_check(page, *, max_s: float = 25.0) -> bool:
    """Cloudflare/Datadome interstitial (~5с) — чекаємо, поки зникне.

    Повертає False, якщо hard-challenge так і не пройшла.
    Звичайна сторінка з Datadome JS у HTML — НЕ challenge.
    """
    deadline = time.monotonic() + max_s
    saw_challenge = False
    while time.monotonic() < deadline:
        # Auth UI вже є — навіть якщо в HTML ще є dd-скрипти
        if await _email_field_visible(page):
            return True
        for sel in (
            "[data-testid='auth-select-type--login-email']",
            "[data-testid='auth-select-type--register-email']",
            "button:has-text('Weiter mit Google')",
            "button:has-text('Continue with Google')",
            "a:has-text('Einloggen')",
            "a:has-text('registriere dich mit E-Mail')",
            "[data-testid='header--login-button']",
            "input[placeholder*='Suche']",
            "input[placeholder*='Search']",
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() and await loc.is_visible():
                    return True
            except Exception:
                continue

        challenged = await _page_looks_like_captcha(page)
        if challenged:
            saw_challenge = True
            await page.wait_for_timeout(700)
            continue
        if saw_challenge:
            await page.wait_for_timeout(1200)
            if await _email_field_visible(page):
                return True
            return True
        await page.wait_for_timeout(500)
    return not await _page_looks_like_captcha(page)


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
    mode: str = "login",
    _proxy_attempt: int = 0,
) -> CaptureResult:
    """Логін або реєстрація email/password у Chromium → storage_state.

    mode=login — лише вхід (без кліків Sign up).
    mode=register — створення акаунта (окремий шлях).
    proxy_url: якщо None — береться з пулу/Mac (див. _resolve_connect_proxy).
    """
    domain = (domain or "de").strip().lower()
    mode_norm = (mode or "login").strip().lower()
    if mode_norm not in {"login", "register"}:
        mode_norm = "login"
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

    if not proxy_url and not _truthy("VINTED_CONNECT_ALLOW_NO_PROXY", "0"):
        return CaptureResult(
            False,
            None,
            domain,
            "Немає живого Mac/residential проксі — Connect з DC IP майже "
            "завжди Datadome. Підніміть тунель і відкрийте нове посилання.",
        )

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
            "Vinted Connect via proxy %s (domain=%s mode=%s)",
            proxy_url.split("@")[-1] if "@" in proxy_url else proxy_url,
            domain,
            mode_norm,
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
            if mode_norm == "register":
                start_urls = (
                    f"https://www.{host}/member/signup/select_type?ref_url=%2F",
                    f"https://www.{host}/member/signup/manual",
                    f"https://www.{host}/",
                )
            else:
                # select_type часто показує Google/Apple + «Einloggen» (як на скріні DE)
                start_urls = (
                    f"https://www.{host}/member/signup/select_type?ref_url=%2F",
                    f"https://www.{host}/member/signup/signin",
                    f"https://www.{host}/",
                )
            navigated = False
            for url in start_urls:
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    navigated = True
                    break
                except Exception as exc:
                    logger.warning("Vinted connect goto failed %s: %s", url, exc)
            if not navigated:
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Не вдалось відкрити сторінку Vinted (мережа/проксі).",
                )

            await page.wait_for_timeout(800)
            await _dismiss_cookies(page)

            # Перевірка на людину (~5с Cloudflare) — hard challenge лише
            if not await _wait_out_human_check(page, max_s=28.0):
                await _dump_debug(page, domain, "captcha_early")
                if proxy_url:
                    try:
                        from vinted_proxy_pool import get_pool

                        get_pool().mark_bad(proxy_url, seconds=600.0)
                    except Exception:
                        pass
                await browser.close()
                max_retries = int(
                    os.getenv("VINTED_CONNECT_PROXY_RETRIES", "2").strip() or "2"
                )
                if _proxy_attempt < max_retries:
                    next_proxy = None
                    try:
                        from vinted_proxy_pool import get_pool

                        next_proxy = get_pool().rotate()
                    except Exception:
                        pass
                    if next_proxy and next_proxy != proxy_url:
                        logger.warning(
                            "Vinted Connect captcha on %s — retry via %s "
                            "(attempt %d/%d)",
                            (
                                proxy_url.split("@")[-1]
                                if proxy_url and "@" in proxy_url
                                else proxy_url
                            ),
                            (
                                next_proxy.split("@")[-1]
                                if "@" in next_proxy
                                else next_proxy
                            ),
                            _proxy_attempt + 1,
                            max_retries,
                        )
                        return await capture_with_credentials(
                            domain=domain,
                            email=email,
                            password=password,
                            headless=headless,
                            proxy_url=next_proxy,
                            mode=mode_norm,
                            _proxy_attempt=_proxy_attempt + 1,
                        )
                return CaptureResult(False, None, domain, _CAPTCHA_HINT)

            await _dismiss_cookies(page)

            # DE модалка: реєстрація зверху, «Einloggen» знизу для існуючого акаунта
            if not await _email_field_visible(page):
                if mode_norm == "login":
                    switched = await _click_by_text_fuzzy(
                        page,
                        (
                            r"Du hast bereits ein Konto\?\s*Einloggen",
                            r"Einloggen",
                            r"Log in",
                            r"Se connecter",
                            r"Anmelden",
                            r"Already have an account",
                        ),
                    )
                    if not switched:
                        await _click_first(
                            page,
                            (
                                "[data-testid='header--login-button']",
                                "a[href*='/member/signup/signin']",
                                "button:has-text('Log in')",
                                "button:has-text('Anmelden')",
                                "button:has-text('Se connecter')",
                                "button:has-text('Einloggen')",
                                "a:has-text('Log in')",
                                "a:has-text('Anmelden')",
                                "a:has-text('Einloggen')",
                            ),
                        )
                    await page.wait_for_timeout(1000)
                    await _dismiss_cookies(page)
                else:
                    await _click_by_text_fuzzy(
                        page,
                        (
                            r"registriere dich mit E-Mail",
                            r"mit E-Mail",
                            r"Sign up with email",
                        ),
                    )
                    await page.wait_for_timeout(800)

            if not await _reveal_email_form(page, mode=mode_norm):
                if mode_norm == "register":
                    await _click_by_text_fuzzy(
                        page,
                        (
                            r"registriere dich mit E-Mail",
                            r"mit E-Mail",
                            r"Sign up with email",
                        ),
                    )
                    await page.wait_for_timeout(1000)
                if not await _reveal_email_form(page, mode=mode_norm):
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
                        "Не знайдено поле email після «Continue with email» / "
                        "«registriere dich mit E-Mail». Часто: капча після "
                        "5с-перевірки, зміна UI, або акаунт лише Google/Apple. "
                        "Mac 🟢 → нове посилання; за потреби VINTED_CONNECT_HEADED=1."
                        + extra,
                    )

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
                timeout=12_000,
            )
            if not email_filled:
                dump = await _dump_debug(page, domain, "no_email_fill")
                await browser.close()
                return CaptureResult(
                    False,
                    None,
                    domain,
                    "Поле email є, але не вдалось ввести адресу."
                    + (f" Screenshot: {dump}." if dump else ""),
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
                    "button:has-text('Sign up')",
                    "button:has-text('Register')",
                ),
            )
            await page.wait_for_timeout(1200)

            # Ім'я користувача інколи на окремому кроці реєстрації
            if mode_norm == "register":
                local = email.split("@")[0][:20] or "buyer"
                await _fill_first(
                    page,
                    (
                        "input[name='login']",
                        "input[name='username']",
                        "input[autocomplete='username']",
                        "[data-testid='auth--login']",
                        "input[id*='login' i]",
                        "input[placeholder*='Benutzer' i]",
                        "input[placeholder*='username' i]",
                    ),
                    local,
                    timeout=3_000,
                )

            pwd_filled = await _fill_first(
                page,
                (
                    "input[name='password']",
                    "input[type='password']",
                    "input[autocomplete='current-password']",
                    "input[autocomplete='new-password']",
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
                    (
                        "Не знайдено поле пароля (підтвердження email / 2FA / капча)."
                        if mode_norm == "register"
                        else "Не знайдено поле пароля (2FA/капча/інший крок)."
                    )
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
                    "button:has-text('Sign up')",
                    "button:has-text('Register')",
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
                # Реєстрація часто стопориться на «перевірте пошту»
                try:
                    body = (await page.content()).lower()
                except Exception:
                    body = ""
                if mode_norm == "register" and any(
                    n in body
                    for n in (
                        "verify your email",
                        "confirm your email",
                        "bestätigen sie ihre e-mail",
                        "confirmez votre adresse",
                        "check your inbox",
                        "письмо",
                    )
                ):
                    await _dump_debug(page, domain, "email_verify")
                    await browser.close()
                    return CaptureResult(
                        False,
                        None,
                        domain,
                        "Vinted просить підтвердити email. Відкрийте лист, "
                        "підтвердіть акаунт, потім у Telegram: Мої акаунти → "
                        "Підключити Vinted (увійти), не реєстрацію.",
                    )
                await page.wait_for_timeout(1000)

            if not logged_in:
                await _dump_debug(page, domain, "login_timeout")
                await browser.close()
                action = "Реєстрація" if mode_norm == "register" else "Логін"
                return CaptureResult(
                    False,
                    None,
                    domain,
                    f"{action} не підтверджено (капча/2FA/email-verify/невірний "
                    "пароль/регіон). Перевірте дані для обраного домену. "
                    "Якщо Datadome — живий Mac-тунель і нове посилання.",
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
