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

import inspect
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

ProgressCb = Callable[[str], Awaitable[None] | None]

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
    "Connect має йти через residential-проксі з налаштованого пулу або Mac 🟢. "
    "Mac вимкнений → /vinted_proxies має показати ready ≥ 1 з твоїх 2 IP, "
    "потім нове посилання: Мої акаунти → Підключити Vinted → Увійти."
)


async def _emit_progress(on_progress: ProgressCb | None, message: str) -> None:
    """Повідомити клієнта Connect про етап (не валить логін при збої callback)."""
    if not on_progress or not message:
        return
    try:
        maybe = on_progress(message)
        if inspect.isawaitable(maybe):
            await maybe
    except Exception:
        logger.debug("Connect progress callback failed: %s", message, exc_info=True)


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
        "input[placeholder*='E-Mail' i]",
        "input[placeholder*='Email' i]",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


async def _page_is_session_refresh(page) -> bool:
    """Vinted interstitial /session-refresh (спінер) перед login — ще не auth UI."""
    try:
        url = (page.url or "").lower()
        if "session-refresh" in url:
            return True
        title = (await page.title() or "").lower()
        if "session refresh" in title:
            return True
    except Exception:
        pass
    return False


async def _auth_choice_visible(page) -> bool:
    """Модалка Google/Apple/E-Mail або Einloggen — можна клікати далі."""
    selectors = (
        "[data-testid='auth-select-type--login-email']",
        "[data-testid='auth-select-type--register-email']",
        "[data-testid*='login-email']",
        "[data-testid*='register-email']",
        "button:has-text('Mit E-Mail fortfahren')",
        "a:has-text('Mit E-Mail fortfahren')",
        "button:has-text('Mit E-Mail anmelden')",
        "button:has-text('Continue with email')",
        "button:has-text('Log in with email')",
        "button:has-text('Weiter mit Google')",
        "button:has-text('Continue with Google')",
        "a:has-text('Einloggen')",
        "button:has-text('Einloggen')",
        "a:has-text('registriere dich mit E-Mail')",
        "[data-testid='header--login-button']",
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
    "button:has-text('Mit E-Mail fortfahren')",
    "a:has-text('Mit E-Mail fortfahren')",
    "[role='button']:has-text('Mit E-Mail fortfahren')",
    "button:has-text('Mit E-Mail anmelden')",
    "a:has-text('Mit E-Mail anmelden')",
    "button:has-text('Mit E-Mail fortfahren')",
    "button:has-text('Log in with email')",
    "button:has-text('Continue with email')",
    "a:has-text('Continue with email')",
    "a:has-text('Log in with email')",
    "[role='button']:has-text('Continue with email')",
    "[role='button']:has-text('Log in with email')",
    "span:has-text('Continue with email')",
    "span:has-text('Mit E-Mail fortfahren')",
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
)


_REGISTER_EMAIL_CLICKS = (
    "[data-testid='auth-select-type--register-email']",
    "[data-testid*='register-email']",
    "button:has-text('Mit E-Mail fortfahren')",
    "a:has-text('Mit E-Mail fortfahren')",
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


import re as _re

_SOCIAL_TEXT_RE = _re.compile(r"facebook|google|apple", _re.I)
_SOCIAL_URL_RE = _re.compile(
    r"facebook\.com|accounts\.google|appleid\.apple|apple\.com/auth", _re.I
)


async def _close_social_popups(page) -> int:
    closed = 0
    try:
        for other in list(page.context.pages):
            if other is page:
                continue
            if _SOCIAL_URL_RE.search(getattr(other, "url", "") or ""):
                try:
                    await other.close()
                    closed += 1
                except Exception:
                    pass
    except Exception:
        pass
    return closed


async def _click_by_text_fuzzy_safe(page, patterns) -> bool:
    for pat in patterns:
        rx = _re.compile(pat, _re.I)
        loc = page.locator("button, a, [role='button']").filter(has_text=rx)
        try:
            n = await loc.count()
        except Exception:
            continue
        for i in range(min(n, 8)):
            el = loc.nth(i)
            try:
                txt = (await el.inner_text()) or ""
                if _SOCIAL_TEXT_RE.search(txt):
                    continue
                if not await el.is_visible():
                    continue
                await el.click(timeout=3000)
                print(f"[capture] clicked email button {txt.strip()[:60]!r}", flush=True)
                return True
            except Exception:
                continue
    return False


_SOCIAL_ROUTE_RE = _re.compile(
    r"https?://([^/]*\.)?(facebook\.com|accounts\.google\.com|appleid\.apple\.com)/", _re.I
)


async def _abort_social(route):
    try:
        await route.abort()
    except Exception:
        pass


async def _block_social_routes(page) -> None:
    ctx = page.context
    if getattr(ctx, "_social_blocked", False):
        return
    try:
        await ctx.route(_SOCIAL_ROUTE_RE, _abort_social)
        ctx._social_blocked = True
        print("[capture] social routes blocked", flush=True)
    except Exception as exc:
        print(f"[capture] block social failed: {exc}", flush=True)


async def _dump_buttons(page) -> None:
    try:
        items = await page.evaluate(
            """() => [...document.querySelectorAll("button, a, [role='button']")]
                .filter(e => e.offsetParent !== null)
                .map(e => (e.getAttribute('data-testid') || '-') + ' | ' + (e.innerText || '').trim().slice(0, 50))"""
        )
        print(f"[capture] visible buttons url={page.url}: {items}", flush=True)
        try:
            await page.screenshot(path="/tmp/vinted_modal.png")
        except Exception:
            pass
    except Exception as exc:
        print(f"[capture] dump buttons failed: {exc}", flush=True)


async def _reveal_email_form(page, *, mode: str, domain: str = "de") -> bool:
    """До 3 спроб відкрити крок з полем email (Continue with email / Mit E-Mail fortfahren)."""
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
            r"mit\s*e-?mail\s*fortfahren",
            r"mit\s*e-?mail\s*anmelden",
            r"log\s*in\s*with\s*e-?mail",
            r"continue\s*with\s*e-?mail",
            r"continuer\s*avec\s*(ton\s*|votre\s*|un\s*)?e-?mail",
            r"se\s*connecter\s*avec\s*(ton\s*|votre\s*|un\s*)?e-?mail",
            r"connecter.*e-?mail",
            r"continue\s*with\s*email",
            r"avec\s*(ton\s*|votre\s*)?(adresse\s*)?e-?mail",
        )
    )
    await _block_social_routes(page)
    for attempt in range(1, 4):
        await _dismiss_gate_modals(page, domain)
        await _dump_buttons(page)
        if mode != "register" and "/member/login" not in page.url:
            try:
                sw = page.locator("[data-testid='auth-select-type--register-switch']").first
                if await sw.count() and await sw.is_visible():
                    await sw.click(timeout=3000)
                    print("[capture] clicked register-switch (Se connecter)", flush=True)
                    try:
                        await page.wait_for_url("**/member/login/**", timeout=10000)
                    except Exception:
                        pass
                    await page.wait_for_timeout(1200)
                    await _dump_buttons(page)
            except Exception as exc:
                print(f"[capture] switch click failed: {exc}", flush=True)
        if await _page_is_session_refresh(page):
            await page.wait_for_timeout(1000)
            continue
        if await _email_field_visible(page):
            return True
        clicked = await _click_first(page, clicks, timeout=5000)
        if not clicked:
            clicked = await _click_by_text_fuzzy_safe(page, fuzzy)
        await page.wait_for_timeout(900 + attempt * 400)
        await _close_social_popups(page)
        if await _email_field_visible(page):
            return True
        logger.info(
            "Vinted connect: email form not visible after click attempt %s (url=%s)",
            attempt,
            getattr(page, "url", ""),
        )
    return await _email_field_visible(page)


# Країна в модалці «Wo lebst du?» — спочатку під domain, інакше будь-яка.
_DOMAIN_COUNTRY_LABELS: dict[str, tuple[str, ...]] = {
    "de": ("Deutschland", "Germany"),
    "fr": ("France", "Frankreich"),
    "uk": ("United Kingdom", "UK", "Great Britain", "Vereinigtes Königreich"),
    "us": ("United States", "USA", "United States of America"),
    "es": ("España", "Spain", "Spanien"),
    "it": ("Italia", "Italy", "Italien"),
    "pl": ("Polska", "Poland", "Polen"),
}

_ANY_COUNTRY_LABELS = (
    "Deutschland",
    "France",
    "Österreich",
    "España",
    "Italia",
    "Polska",
    "België",
    "Belgique",
    "Nederland",
    "Česká republika",
    "Danmark",
    "Eesti",
    "Suomi",
    "Ελλάδα",
    "Hrvatska",
    "Australia",
    "United Kingdom",
    "United States",
    "Portugal",
    "Ireland",
    "Sverige",
    "Luxembourg",
    "Schweiz",
    "Suisse",
)

_COUNTRY_MODAL_TITLE_RE = (
    r"Wo\s+lebst\s+du\s*\?",
    r"Where\s+do\s+you\s+live\s*\?",
    r"Où\s+habites[- ]tu\s*\?",
    r"¿?\s*Dónde\s+vives\s*\??",
    r"Dove\s+vivi\s*\?",
    r"Gdzie\s+mieszkasz\s*\?",
)

_COOKIE_ACCEPT_SELECTORS = (
    "#onetrust-accept-btn-handler",
    "#accept-recommended-btn-handler",
    "#didomi-notice-agree-button",
    "button#onetrust-accept-btn-handler",
    "[id*='onetrust-accept']",
    "[id*='accept-recommended']",
    "[class*='accept-all' i]",
    "[data-testid*='accept-all' i]",
    "[data-testid*='cookie-accept' i]",
    "[aria-label*='Accept all' i]",
    "[aria-label*='Alle zulassen' i]",
    "button:has-text('Alle zulassen')",
    "button:has-text('Alles zulassen')",
    "button:has-text('Alle akzeptieren')",
    "button:has-text('Alles akzeptieren')",
    "[role='button']:has-text('Alle zulassen')",
    "a:has-text('Alle zulassen')",
    "button:has-text('Accept all')",
    "button:has-text('Accept All')",
    "button:has-text('Allow all')",
    "button:has-text('Allow All')",
    "button:has-text('Tout accepter')",
    "button:has-text('Accepter tout')",
    "button:has-text('Tout autoriser')",
    "button:has-text('Aceptar todas')",
    "button:has-text('Aceptar todo')",
    "button:has-text('Permitir todas')",
    "button:has-text('Accetta tutti')",
    "button:has-text('Accetta tutto')",
    "button:has-text('Zaakceptuj wszystkie')",
    "button:has-text('Akceptuję wszystkie')",
    "button:has-text('Zezwól na wszystkie')",
)

_COOKIE_CONFIRM_SELECTORS = (
    "button:has-text('Bestätigen')",
    "button:has-text('Confirm')",
    "button:has-text('Save')",
    "button:has-text('Save preferences')",
    "button:has-text('Speichern')",
    "button:has-text('Einstellungen speichern')",
    "button:has-text('Auswahl bestätigen')",
    "button:has-text('Confirmer')",
    "button:has-text('Enregistrer')",
    "button:has-text('Guardar')",
    "button:has-text('Salva')",
    "button:has-text('Zapisz')",
    ".save-preference-btn-handler",
    "button.save-preference-btn-handler",
    "#onetrust-pc-sdk .save-preference-btn-handler",
)

_COOKIE_BANNER_HINTS = (
    "#onetrust-banner-sdk",
    "#onetrust-consent-sdk",
    "#didomi-host",
    "[id*='onetrust']",
    "[class*='cookie-banner' i]",
    "[class*='consent-banner' i]",
    "text=/Privatsphäre-Einstellungen/i",
    "text=/Privacy Settings/i",
    "text=/Paramètres de confidentialité/i",
    "text=/Configuración de privacidad/i",
    "text=/Impostazioni sulla privacy/i",
    "text=/Ustawienia prywatności/i",
    "text=/Wir speichern/i",
    "text=/store and\\/or access/i",
)


async def _cookie_banner_visible(page) -> bool:
    for sel in _COOKIE_BANNER_HINTS:
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


async def _dismiss_cookies(page) -> bool:
    """Підтвердження збору cookies: Alle zulassen / Accept all (+ Bestätigen)."""
    clicked_any = False

    if await _click_first(page, _COOKIE_ACCEPT_SELECTORS, timeout=2500):
        clicked_any = True
        await page.wait_for_timeout(400)
    elif await _click_by_text_fuzzy(
        page,
        (
            r"Alle\s+zulassen",
            r"Alles\s+zulassen",
            r"Alle\s+akzeptieren",
            r"Accept\s+all",
            r"Allow\s+all",
            r"Tout\s+accepter",
            r"Aceptar\s+todas",
            r"Accetta\s+tutt[io]",
            r"Zaakceptuj\s+wszystkie",
            r"Akceptuję\s+wszystkie",
        ),
    ):
        clicked_any = True
        await page.wait_for_timeout(400)

    if await _click_first(page, _COOKIE_CONFIRM_SELECTORS, timeout=2000):
        clicked_any = True
        await page.wait_for_timeout(400)
    elif await _click_by_text_fuzzy(
        page,
        (
            r"Auswahl\s+bestätigen",
            r"Einstellungen\s+speichern",
            r"^Bestätigen$",
            r"^Confirm$",
            r"Save\s+preferences",
            r"^Speichern$",
        ),
    ):
        clicked_any = True
        await page.wait_for_timeout(400)

    if not clicked_any and await _cookie_banner_visible(page):
        if await _click_first(
            page,
            (
                "button:has-text('Notwendige auswählen')",
                "button:has-text('Nur notwendige')",
                "button:has-text('Reject all')",
                "button:has-text('Essential only')",
                "#onetrust-reject-all-handler",
            ),
            timeout=2000,
        ):
            clicked_any = True
            await page.wait_for_timeout(400)

    if clicked_any:
        logger.info("Vinted connect: cookie consent dismissed")
    return clicked_any


async def _country_modal_visible(page) -> bool:
    import re

    for pat in _COUNTRY_MODAL_TITLE_RE:
        try:
            loc = page.get_by_text(re.compile(pat, re.I)).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    for sel in (
        "[data-testid*='country-selector']",
        "[data-testid*='locale-select']",
        "[data-testid*='region-select']",
        "[data-testid*='site-selector']",
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() and await loc.is_visible():
                return True
        except Exception:
            continue
    return False


async def _click_country_label(page, label: str) -> bool:
    """Клік по рядку країни — Playwright + JS fallback."""
    import re

    for sel in (
        f"a:has-text('{label}')",
        f"button:has-text('{label}')",
        f"[role='button']:has-text('{label}')",
        f"[role='option']:has-text('{label}')",
        f"[role='link']:has-text('{label}')",
        f"li:has-text('{label}')",
        f"div[role='button']:has-text('{label}')",
        f"span:has-text('{label}')",
    ):
        try:
            loc = page.locator(sel).first
            if await loc.count() == 0:
                continue
            try:
                await loc.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            await loc.click(timeout=4000, force=True)
            return True
        except Exception:
            continue
    try:
        loc = page.get_by_text(re.compile(rf"^{re.escape(label)}$", re.I)).first
        if await loc.count():
            try:
                await loc.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            await loc.click(timeout=4000, force=True)
            return True
    except Exception:
        pass
    try:
        return bool(
            await page.evaluate(
                """(label) => {
                  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
                  const want = norm(label).toLowerCase();
                  const nodes = Array.from(document.querySelectorAll(
                    'a, button, [role="button"], [role="option"], [role="link"], li, div, span'
                  ));
                  for (const el of nodes) {
                    const t = norm(el.textContent);
                    if (!t || t.length > 80) continue;
                    const low = t.toLowerCase();
                    if (low !== want && !low.startsWith(want + ' ') && !low.startsWith(want + '/')) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width < 2 || r.height < 2) continue;
                    el.click();
                    return true;
                  }
                  return false;
                }""",
                label,
            )
        )
    except Exception:
        return False


async def _dismiss_country_picker(page, domain: str) -> bool:
    """Модалка «Wo lebst du?» — domain-країна, інакше будь-яка видима."""
    preferred = list(
        _DOMAIN_COUNTRY_LABELS.get((domain or "de").strip().lower(), ("Deutschland",))
    )
    labels: list[str] = []
    for name in [*preferred, *_ANY_COUNTRY_LABELS]:
        if name not in labels:
            labels.append(name)

    for label in labels:
        if not await _click_country_label(page, label):
            continue
        logger.info("Vinted connect: picked country %r", label)
        await page.wait_for_timeout(1000)
        if await _country_modal_visible(page):
            logger.warning("Vinted connect: country modal still open after %r", label)
            continue
        return True

    # Будь-який перший рядок у модалці (не cookie/nav)
    try:
        clicked = await page.evaluate(
            """() => {
              const titleRe = /Wo lebst du|Where do you live|Où habites|Dónde vives|Dove vivi|Gdzie mieszkasz/i;
              const roots = Array.from(document.querySelectorAll(
                '[role="dialog"], [aria-modal="true"], div, section'
              ));
              let root = roots.find(el => titleRe.test(el.textContent || '')
                && (el.querySelectorAll('a').length >= 3));
              if (!root) root = document.body;
              const links = Array.from(root.querySelectorAll('a, button, [role="button"]'));
              for (const el of links) {
                const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                if (!t || t.length < 3 || t.length > 60) continue;
                if (/zulassen|akzeptieren|cookie|google|apple|einloggen|privatsphäre|notwendige|verwalten/i.test(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 20 || r.height < 10 || r.top < 40) continue;
                el.click();
                return t.slice(0, 40);
              }
              return null;
            }"""
        )
        if clicked:
            logger.info("Vinted connect: picked first country-like item %r", clicked)
            await page.wait_for_timeout(1000)
            return True
    except Exception:
        logger.debug("country picker JS fallback failed", exc_info=True)
    return False


async def _dismiss_gate_modals(page, domain: str) -> None:
    """Спочатку cookies (інакше перехоплюють клік), потім будь-яка країна."""
    for round_i in range(5):
        for _ in range(3):
            await _dismiss_cookies(page)
            await page.wait_for_timeout(350)
            if not await _cookie_banner_visible(page):
                break

        clicked_country = await _dismiss_country_picker(page, domain)
        still_country = await _country_modal_visible(page)
        still_cookie = await _cookie_banner_visible(page)

        if not still_country and not still_cookie:
            if clicked_country or round_i > 0:
                logger.info(
                    "Vinted connect: gate modals cleared (round %s)", round_i + 1
                )
            break
        if still_country:
            logger.warning(
                "Vinted connect: country modal still open (round %s)", round_i + 1
            )
        await page.wait_for_timeout(600)


async def _page_looks_like_captcha(page) -> bool:
    try:
        html = await page.content()
    except Exception:
        return False
    from vinted_antibot import html_looks_like_hard_challenge

    return html_looks_like_hard_challenge(html)


async def _wait_out_human_check(
    page, *, domain: str = "de", max_s: float = 35.0
) -> bool:
    """Чекаємо session-refresh / CF / Datadome / country+cookies, поки з’явиться auth UI.

    Не повертаємо True на порожньому спінері — інакше no_email.
    """
    deadline = time.monotonic() + max_s
    while time.monotonic() < deadline:
        if await _page_is_session_refresh(page):
            await page.wait_for_timeout(700)
            continue
        await _dismiss_gate_modals(page, domain)
        if await _email_field_visible(page) or await _auth_choice_visible(page):
            return True
        if await _page_looks_like_captcha(page):
            await page.wait_for_timeout(700)
            continue
        # Ще вантажиться (порожній документ без auth)
        await page.wait_for_timeout(500)
    if await _page_is_session_refresh(page):
        logger.warning("Vinted connect: still on session-refresh after %.0fs", max_s)
        return False
    return await _email_field_visible(page) or await _auth_choice_visible(page)


async def _dump_debug(page, domain: str, tag: str) -> str | None:
    dump_dir = Path(os.getenv("DEBUG_DUMP_DIR", "debug_dumps"))
    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = dump_dir / f"vinted_connect_{domain}_{tag}_{stamp}.png"
        await page.screenshot(path=str(path), full_page=True)
        try:
            html_path = path.with_suffix(".html")
            html_path.write_text(await page.content(), encoding="utf-8", errors="replace")
            meta = path.with_suffix(".txt")
            meta.write_text(
                f"url={page.url}\ntitle={await page.title()}\n",
                encoding="utf-8",
            )
        except Exception:
            logger.debug("Could not save connect HTML dump", exc_info=True)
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
    on_progress: ProgressCb | None = None,
    _proxy_attempt: int = 0,
) -> CaptureResult:
    """Логін або реєстрація email/password у Chromium → storage_state.

    mode=login — лише вхід (без кліків Sign up).
    mode=register — створення акаунта (окремий шлях).
    proxy_url: якщо None — береться з пулу/Mac (див. _resolve_connect_proxy).
    on_progress: текст етапу для UI клієнта Connect.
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

    await _emit_progress(on_progress, "Підготовка проксі…")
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
            "Перевір ручний Vinted proxy pool через /vinted_proxies test."
        )

    await _emit_progress(on_progress, "Запуск браузера…")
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
                # Актуальний login UI (2026): /member/login/select_type
                # + «Mit E-Mail fortfahren». Старі signup/* — fallback.
                start_urls = (
                    f"https://www.{host}/member/login/select_type?ref_url=%2F",
                    f"https://www.{host}/member/signup/signin",
                    f"https://www.{host}/member/signup/select_type?ref_url=%2F",
                    f"https://www.{host}/",
                )
            await _emit_progress(on_progress, f"Відкриття Vinted ({domain})…")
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
            await _emit_progress(on_progress, "Cookies і вибір країни…")
            await _dismiss_gate_modals(page, domain)

            # session-refresh / CF / Datadome — чекаємо саме auth UI
            await _emit_progress(on_progress, "Очікування перевірки безпеки…")
            if not await _wait_out_human_check(page, domain=domain, max_s=40.0):
                await _dump_debug(page, domain, "captcha_early")
                still_refresh = await _page_is_session_refresh(page)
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
                            "Vinted Connect captcha/refresh on %s — retry via %s "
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
                        await _emit_progress(
                            on_progress,
                            f"Інший проксі, повтор ({_proxy_attempt + 1})…",
                        )
                        return await capture_with_credentials(
                            domain=domain,
                            email=email,
                            password=password,
                            headless=headless,
                            proxy_url=next_proxy,
                            mode=mode_norm,
                            on_progress=on_progress,
                            _proxy_attempt=_proxy_attempt + 1,
                        )
                if still_refresh:
                    return CaptureResult(
                        False,
                        None,
                        domain,
                        "Vinted завис на session-refresh (спінер). "
                        "Проксі/IP не проходить перевірку — завантаж інший "
                        "residential IP або увімкни Mac 🟢, потім нове посилання Connect.",
                    )
                return CaptureResult(False, None, domain, _CAPTCHA_HINT)

            await _dismiss_gate_modals(page, domain)

            # DE модалка: реєстрація зверху, «Einloggen» знизу для існуючого акаунта
            await _emit_progress(on_progress, "Відкриття форми входу…")
            if not await _email_field_visible(page):
                if mode_norm == "login":
                    switched = await _click_by_text_fuzzy(
                        page,
                        (
                            r"Du hast bereits ein Konto\?\s*Einloggen",
                            r"Already have an account\??\s*Log in",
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
                                "a[href*='/member/login']",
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
                    await page.wait_for_timeout(1200)
                    await _dismiss_gate_modals(page, domain)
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

            if not await _reveal_email_form(page, mode=mode_norm, domain=domain):
                # Ще раз прямий login URL, якщо залишились на signup/home
                if mode_norm == "login":
                    try:
                        await page.goto(
                            f"https://www.{host}/member/login/select_type?ref_url=%2F",
                            wait_until="domcontentloaded",
                            timeout=45_000,
                        )
                        await _wait_out_human_check(page, domain=domain, max_s=25.0)
                        await _dismiss_gate_modals(page, domain)
                    except Exception:
                        logger.debug("login/select_type retry failed", exc_info=True)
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
                if not await _reveal_email_form(page, mode=mode_norm, domain=domain):
                    dump = await _dump_debug(page, domain, "no_email")
                    captcha = await _page_looks_like_captcha(page)
                    refresh = await _page_is_session_refresh(page)
                    await browser.close()
                    extra = f" Screenshot: {dump}." if dump else ""
                    if captcha or refresh:
                        return CaptureResult(
                            False,
                            None,
                            domain,
                            _CAPTCHA_HINT + extra,
                        )
                    return CaptureResult(
                        False,
                        None,
                        domain,
                        "Не знайдено поле email після «Mit E-Mail fortfahren» / "
                        "«Continue with email». Часто: зміна UI, або акаунт лише "
                        "Google/Apple. Нове посилання Connect; за потреби "
                        "VINTED_CONNECT_HEADED=1."
                        + extra,
                    )

            await _emit_progress(on_progress, "Введення email…")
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

            await _emit_progress(on_progress, "Введення пароля…")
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

            await _emit_progress(on_progress, "Натискання «Увійти»…")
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

            await _emit_progress(on_progress, "Очікування входу…")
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

            await _emit_progress(on_progress, "Збереження сесії…")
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
