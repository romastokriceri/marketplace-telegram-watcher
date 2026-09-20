"""Rewrite capture_with_credentials cleanly."""
from pathlib import Path

path = Path(r"C:\Users\Roma\Developer\marketplace-telegram-watcher\vinted_session_capture.py")
text = path.read_text(encoding="utf-8")

# Find start of function and end (next top-level or EOF after return CaptureResult browser)
start = text.index("async def capture_with_credentials(")
# Everything after the function - look for if __name__
if "\nif __name__" in text[start:]:
    end = start + text[start:].index("\nif __name__")
else:
    end = len(text)

new_fn = '''async def capture_with_credentials(
    *,
    domain: str,
    email: str,
    password: str,
    headless: bool | None = None,
    proxy_url: str | None = None,
    mode: str = "login",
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
                    f"https://www.{host}/member/signup/signin",
                )
            else:
                start_urls = (
                    f"https://www.{host}/member/signup/select_type?ref_url=%2F",
                    f"https://www.{host}/member/signup/signin",
                    f"https://www.{host}/",
                )
            for url in start_urls:
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                    break
                except Exception:
                    continue

            # Перевірка на людину (~5с)
            await page.wait_for_timeout(5500)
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

            if not await _email_field_visible(page):
                await _click_first(
                    page,
                    (
                        "[data-testid='header--login-button']",
                        "a[href*='/member/signup/select_type']",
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
                await _click_by_text_fuzzy(
                    page,
                    (r"Einloggen", r"Log in", r"Se connecter", r"Anmelden"),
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
                        "Не знайдено поле email після «Continue with email». "
                        "Часто: капча/Datadome, зміна UI, або акаунт лише "
                        "Google/Apple. Mac 🟢 → нове посилання; "
                        "за потреби VINTED_CONNECT_HEADED=1."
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

'''

# Rewrite entire capture_with_credentials via Python file to avoid corruption
from pathlib import Path

path = Path(r"C:\Users\Roma\Developer\marketplace-telegram-watcher\vinted_session_capture.py")
text = path.read_text(encoding="utf-8")

# Find where helpers end and capture starts - rewrite from capture_with_credentials to EOF or if __name__
start = text.index("async def capture_with_credentials(")
if "\nif __name__" in text[start:]:
    end = start + text[start:].index("\nif __name__")
else:
    end = len(text.rstrip()) + 1
    text = text.rstrip() + "\n"

# Build complete function - read current function start through launch to reuse preamble
# Actually replace entire function with clean version written below
new_fn = open(r"C:\Users\Roma\Developer\marketplace-telegram-watcher\scripts\_capture_fn.py", encoding="utf-8").read() if False else None
