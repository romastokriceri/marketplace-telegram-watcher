"""Custodial Vinted-сесія (Playwright): check + prepare_checkout (+ опційно Pay).

Після Confirm / «Придбати» бот відкриває лот сесією клієнта через residential
проксі (Mac preferred), тисне Buy → екран Pay. За замовчуванням також тисне
Pay (VINTED_CHECKOUT_CLICK_PAY=1) — це не silent buy: людина вже підтвердила
в Telegram. Без кліку Pay лишається URL для ручної оплати.
"""

from __future__ import annotations

import json
import logging
import os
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
    "es": "vinted.es",
    "it": "vinted.it",
    "pl": "vinted.pl",
}

LOGGED_IN_SELECTOR = "[data-testid='header--user-menu']"
CHECK_TIMEOUT_MS = 15_000
NAV_TIMEOUT_MS = 45_000
STEP_TIMEOUT_MS = 25_000

_NO_SESSION_HINT = (
    "Немає активної Vinted-сесії покупця. Власниця: Мої акаунти → "
    "Підключити Vinted (Connect) під своїм Telegram. "
    "Перед логіном має бути живий residential Webshare-проксі з пулу."
)
_RELOGIN_HINT = (
    "Сесія невалідна або застаріла. Знову: Мої акаунти → Підключити Vinted "
    "(нове Connect через живий residential-проксі з пулу)."
)
_CAPTCHA_HINT = (
    "Datadome під час checkout. Потрібен живий residential-проксі з Webshare-пулу; "
    "Mac-тунель більше не є обов’язковим. Після зміни IP повторіть Connect і «Придбати»."
)
_NO_PROXY_HINT = (
    "Немає живого residential-проксі з Webshare-пулу — checkout з DC IP майже "
    "завжди падає на Datadome. Додайте/оновіть пул і повторіть «Придбати»."
)
_DOMAIN_HINT = (
    "Немає Vinted-сесії для регіону «{prefer}» (є: {have}). "
    "Мої акаунти → Додати ще регіон → Connect саме для цього домену."
)


def resolve_buyer_chat_id(
    requester_id: int,
    *,
    db_path: str,
    owner_chat_id: int | None = None,
    owner_client_chat_id: int | None = None,
    domain: str | None = None,
) -> tuple[int | None, str]:
    """Чия custodial-сесія для «Придбати».

    Порядок: VINTED_BUYER_CHAT_ID → OWNER_CHAT_ID → OWNER_CLIENT_CHAT_ID →
    requester. Так власниця купує з групового чату своєю сесією з .env.
    """
    candidates: list[int] = []
    env_buyer = (os.getenv("VINTED_BUYER_CHAT_ID") or "").strip()
    if env_buyer.isdigit():
        candidates.append(int(env_buyer))
    if owner_chat_id:
        candidates.append(int(owner_chat_id))
    if owner_client_chat_id:
        candidates.append(int(owner_client_chat_id))
    if requester_id:
        candidates.append(int(requester_id))

    seen: set[int] = set()
    ordered: list[int] = []
    for cid in candidates:
        if cid and cid not in seen:
            seen.add(cid)
            ordered.append(cid)

    prefer = (domain or "").strip().lower() or None
    for cid in ordered:
        sessions = [
            s
            for s in sessions_db.list_sessions(
                cid, sessions_db.PLATFORM_VINTED, db_path
            )
            if s.status == sessions_db.STATUS_ACTIVE
        ]
        if not sessions:
            continue
        if prefer and not any(s.domain == prefer for s in sessions):
            continue
        return cid, "ok"

    # Є сесії, але не той регіон — підкажемо в prepare_checkout
    for cid in ordered:
        if sessions_db.has_active_session(
            cid, sessions_db.PLATFORM_VINTED, db_path
        ):
            return cid, "ok"
    return None, _NO_SESSION_HINT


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
    paid: bool = False


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def checkout_click_pay_enabled() -> bool:
    """Після Buy натиснути Pay у Playwright (юзер уже тапнув Придбати/Confirm)."""
    return _env_truthy("VINTED_CHECKOUT_CLICK_PAY", "1")


def _domain_from_item_url(item_url: str) -> str | None:
    host = (urlparse(item_url).hostname or "").lower().removeprefix("www.")
    for code, known in DOMAIN_HOSTS.items():
        if host == known or host.endswith("." + known):
            return code
    if "vinted.co.uk" in host:
        return "uk"
    if "vinted." in host:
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


def _resolve_actor_proxy() -> str | None:
    from vinted_proxy_pool import resolve_browser_proxy

    return resolve_browser_proxy()


async def _page_looks_like_captcha(page) -> bool:
    """Hard challenge only — normal Vinted SSR embeds Datadome JS keys."""
    try:
        html = await page.content()
    except Exception:
        return False
    from vinted_antibot import html_looks_like_hard_challenge

    return html_looks_like_hard_challenge(html)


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
        return SessionCheckResult(False, "", _NO_SESSION_HINT)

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

    proxy_url = _resolve_actor_proxy()
    proxy_conf = None
    if proxy_url:
        from vinted_proxy_pool import playwright_proxy_config

        proxy_conf = playwright_proxy_config(proxy_url)
        logger.info("Vinted session check via proxy %s", proxy_url.split("@")[-1])

    tmp_path: Path | None = None
    try:
        tmp_path = _write_storage_state(storage_state)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(
                    storage_state=str(tmp_path),
                    proxy=proxy_conf,
                )
                page = await context.new_page()
                await page.goto(f"https://www.{host}/", wait_until="domcontentloaded")
                if await _page_looks_like_captcha(page):
                    if proxy_url:
                        try:
                            from vinted_proxy_pool import get_pool

                            get_pool().mark_bad(proxy_url, seconds=600.0)
                        except Exception:
                            pass
                    return SessionCheckResult(False, target.domain, _CAPTCHA_HINT)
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
        return SessionCheckResult(False, target.domain, _RELOGIN_HINT)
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
    per = max(2_000, timeout_ms // max(len(selectors), 1))
    for sel in selectors:
        try:
            await page.locator(sel).first.wait_for(state="visible", timeout=per)
            return sel
        except Exception:
            continue
    return None


def _is_checkout_url(url: str, item_url: str) -> bool:
    """True only when Buy produced a navigable checkout URL.

    Vinted can render a Pay button in a modal while the browser URL remains
    the listing's ``/items/...`` URL. That state cannot be resumed by a
    Telegram URL after the Playwright context closes, so it must not be
    reported as a ready checkout link.
    """
    if not url or not url.strip():
        return False
    try:
        current = urlparse(url)
        original = urlparse(item_url)
    except Exception:
        return False
    if current.netloc and original.netloc and current.netloc != original.netloc:
        return True
    path = (current.path or "").lower()
    if any(part in path for part in ("/checkout", "/transaction", "/purchase", "/order")):
        return True
    return bool(current.query and current.path != original.path)


async def prepare_checkout(
    chat_id: int,
    item_url: str,
    encryption_key: str,
    db_path: str,
    *,
    domain: str | None = None,
    headless: bool = True,
    click_pay: bool | None = None,
    prefs_db_path: str | None = None,
) -> PrepareCheckoutResult:
    """Лот → Buy → prefs autofill → екран Pay; опційно клік Pay."""
    if click_pay is None:
        click_pay = checkout_click_pay_enabled()

    prefer = domain or _domain_from_item_url(item_url)
    sessions = [
        s
        for s in sessions_db.list_sessions(chat_id, sessions_db.PLATFORM_VINTED, db_path)
        if s.status == sessions_db.STATUS_ACTIVE
    ]
    if not sessions:
        return PrepareCheckoutResult(False, prefer or "", "", _NO_SESSION_HINT)

    target = None
    if prefer:
        target = next((s for s in sessions if s.domain == prefer), None)
        if target is None:
            have = ", ".join(s.domain for s in sessions) or "—"
            return PrepareCheckoutResult(
                False,
                prefer,
                "",
                _DOMAIN_HINT.format(prefer=prefer, have=have),
            )
    else:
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

    proxy_url = _resolve_actor_proxy()
    if not proxy_url and not _env_truthy("VINTED_CHECKOUT_ALLOW_NO_PROXY", "0"):
        return PrepareCheckoutResult(False, target.domain, "", _NO_PROXY_HINT)

    proxy_conf = None
    if proxy_url:
        from vinted_proxy_pool import playwright_proxy_config

        proxy_conf = playwright_proxy_config(proxy_url)
        logger.info(
            "Vinted prepare_checkout via proxy %s click_pay=%s",
            proxy_url.split("@")[-1],
            click_pay,
        )
    else:
        logger.warning(
            "Vinted prepare_checkout WITHOUT proxy — високий ризик Datadome на DC"
        )

    tmp_path: Path | None = None
    try:
        tmp_path = _write_storage_state(storage_state)
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=headless)
            try:
                context = await browser.new_context(
                    storage_state=str(tmp_path),
                    proxy=proxy_conf,
                )
                page = await context.new_page()
                page.set_default_timeout(STEP_TIMEOUT_MS)

                await page.goto(
                    item_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
                )

                if await _page_looks_like_captcha(page):
                    if proxy_url:
                        try:
                            from vinted_proxy_pool import get_pool

                            get_pool().mark_bad(proxy_url, seconds=600.0)
                        except Exception:
                            pass
                    return PrepareCheckoutResult(
                        False, target.domain, page.url, _CAPTCHA_HINT
                    )

                # Ті самі оверлеї, що й Connect: cookies + «Wo lebst du?»
                try:
                    from vinted_session_capture import _dismiss_gate_modals

                    await _dismiss_gate_modals(page, target.domain)
                except Exception:
                    try:
                        from vinted_session_capture import _dismiss_cookies

                        await _dismiss_cookies(page)
                    except Exception:
                        for consent in (
                            "button:has-text('Alle zulassen')",
                            "button:has-text('Accept all')",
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
                    if await _page_looks_like_captcha(page):
                        return PrepareCheckoutResult(
                            False, target.domain, page.url, _CAPTCHA_HINT
                        )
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
                        " Селектори застаріли, лот недоступний, або сесія не залогінена."
                        + extra,
                    )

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
                        if click_pay:
                            return PrepareCheckoutResult(
                                False,
                                target.domain,
                                checkout_url,
                                "Checkout відкрито, але кнопка Pay не знайдена — "
                                "оплату не натиснуто. Оновіть селектори або "
                                "оплатіть вручну в акаунті Vinted."
                                + (
                                    f" Proposal: /approve_extractor {pending.id}"
                                    if pending
                                    else ""
                                ),
                            )
                        msg = (
                            "Відкрито checkout URL, але кнопка Pay не розпізнана. "
                            "Відкрийте лот у додатку Vinted (той самий акаунт) і оплатіть."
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

                # A Pay selector alone is insufficient: Vinted may show it in
                # an item-page modal. Once Playwright closes, an item URL
                # cannot restore that modal, so never expose it as checkout.
                if not _is_checkout_url(checkout_url, item_url):
                    return PrepareCheckoutResult(
                        False,
                        target.domain,
                        checkout_url,
                        "Buy натиснуто, але Vinted не відкрив окремий checkout URL. "
                        "Оплата залишилась у модальному вікні сторінки лоту; "
                        "посилання на лот не буде видане як «Оплатити». "
                        "Потрібна headed/persistent Playwright-сесія або оновлення checkout-селектора.",
                        pay_sel,
                    )

                # Prefs autofill (адреса / pickup / картка) перед Pay
                prefs_note = ""
                allow_pay = True
                try:
                    import checkout_prefs
                    from vinted_checkout_apply import apply_checkout_prefs

                    prefs_path = prefs_db_path or checkout_prefs.DEFAULT_DB_PATH
                    prefs = checkout_prefs.get_prefs(
                        chat_id, target.domain, encryption_key, prefs_path
                    )
                    if prefs is not None and not prefs.is_empty():
                        applied = await apply_checkout_prefs(page, prefs)
                        prefs_note = applied.message
                        if not applied.ok:
                            allow_pay = False
                            return PrepareCheckoutResult(
                                True,
                                target.domain,
                                page.url,
                                applied.message
                                + " Checkout відкрито — виправте prefs або оплатіть вручну.",
                                pay_sel,
                                paid=False,
                            )
                        # після заповнення форми Pay може з’явитись знову
                        pay_sel = (
                            await _wait_first_visible(
                                page,
                                checkout_sel.PAY_SCREEN_SELECTORS,
                                timeout_ms=STEP_TIMEOUT_MS,
                            )
                            or pay_sel
                        )
                        checkout_url = page.url
                except Exception as prefs_exc:
                    logger.warning(
                        "checkout prefs apply failed: %s", prefs_exc, exc_info=True
                    )
                    prefs_note = f"prefs skip: {prefs_exc}"

                paid = False
                if click_pay and allow_pay:
                    clicked = await _click_first(
                        page, [pay_sel], timeout_ms=STEP_TIMEOUT_MS
                    )
                    if not clicked:
                        clicked = await _click_first(
                            page,
                            checkout_sel.PAY_SCREEN_SELECTORS,
                            timeout_ms=STEP_TIMEOUT_MS,
                        )
                    if not clicked:
                        return PrepareCheckoutResult(
                            False,
                            target.domain,
                            checkout_url,
                            "Екран Pay є, але клік по кнопці не вдався."
                            + (f" ({prefs_note})" if prefs_note else ""),
                            pay_sel,
                        )
                    # Дати UI час підтвердити / 3DS / success
                    try:
                        await page.wait_for_timeout(3_000)
                    except Exception:
                        pass
                    checkout_url = page.url
                    paid = True
                    message = (
                        "Оплату ініційовано з вашого Vinted-акаунта (кнопка Pay натиснута). "
                        "Перевірте статус у додатку Vinted / email — якщо банк просить 3DS, "
                        "завершіть підтвердження там."
                    )
                else:
                    message = (
                        "Checkout підготовлено. Відкрийте лот у додатку Vinted "
                        "(той самий акаунт) і натисніть «Оплатити»."
                    )
                if prefs_note:
                    message = f"{message}\n({prefs_note})"

                sessions_db.set_session_status(
                    chat_id,
                    sessions_db.PLATFORM_VINTED,
                    target.domain,
                    sessions_db.STATUS_ACTIVE,
                    touch_validated=True,
                    db_path=db_path,
                )
                # Оновити cookies після checkout (на випадок нових токенів)
                try:
                    new_state = await context.storage_state()
                    sessions_db.import_storage_state_dict(
                        chat_id,
                        encryption_key,
                        new_state,
                        db_path=db_path,
                        preferred_domain=target.domain,
                    )
                except Exception:
                    logger.debug("Could not refresh storage_state after checkout", exc_info=True)

                return PrepareCheckoutResult(
                    True,
                    target.domain,
                    checkout_url,
                    message,
                    pay_sel,
                    paid=paid,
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
