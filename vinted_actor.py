"""Custodial Vinted-сесія (Playwright): check + prepare_checkout.

Після «Придбати» бот відкриває лот сесією клієнта через residential-проксі,
тисне Buy і залишає checkout у постійному браузері. Окрема Telegram-кнопка
після перевірки суми запускає Pay; 3DS/банківське підтвердження лишається
на стороні людини.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import mac_client
import sessions_db
import vinted_accounts_db
import vinted_checkout_codes as checkout_codes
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
    "Перед логіном має бути живий residential-проксі з пулу."
)
_RELOGIN_HINT = (
    "Сесія невалідна або застаріла. Знову: Мої акаунти → Підключити Vinted "
    "(нове Connect через живий residential-проксі з пулу)."
)
_CAPTCHA_HINT = (
    "Vinted показав антибот-перевірку до checkout. Оплату не запускали. "
    "Повторні автоматичні спроби зупинено, щоб не ризикувати сесією покупця."
)
_NO_PROXY_HINT = (
    "Немає живого residential-проксі з налаштованого пулу — checkout з DC IP майже "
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
    if prefer and prefer not in DOMAIN_HOSTS:
        return None, f"Невідомий регіон Vinted «{prefer}». Checkout зупинено."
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

    # Never select a different region's account for a region-specific listing.
    if prefer:
        available: set[str] = set()
        for cid in ordered:
            available.update(
                s.domain
                for s in sessions_db.list_sessions(
                    cid, sessions_db.PLATFORM_VINTED, db_path
                )
                if s.status == sessions_db.STATUS_ACTIVE
            )
        have = ", ".join(sorted(available)) or "—"
        return None, _DOMAIN_HINT.format(prefer=prefer, have=have)

    for cid in ordered:
        if sessions_db.has_active_session(
            cid, sessions_db.PLATFORM_VINTED, db_path
        ):
            return cid, "ok"
    return None, _NO_SESSION_HINT


def resolve_local_buyer_chat_id(
    requester_id: int,
    *,
    owner_chat_id: int | None = None,
    owner_client_chat_id: int | None = None,
) -> tuple[int | None, str]:
    """Return the explicitly configured owner of the one attached Mac.

    A local Mac profile deliberately has no server-side Vinted session.  The
    explicit environment binding avoids silently using a different person's
    browser when a group contains several buyers.
    """
    configured = (os.getenv("VINTED_BUYER_CHAT_ID") or "").strip()
    if configured.isdigit() and int(configured) > 0:
        return int(configured), "ok"
    if owner_chat_id and owner_client_chat_id and owner_chat_id == owner_client_chat_id:
        return int(owner_chat_id), "ok"
    if owner_chat_id and not owner_client_chat_id:
        return int(owner_chat_id), "ok"
    return (
        None,
        "Для локального Mac checkout задайте VINTED_BUYER_CHAT_ID — Telegram ID "
        "людини, чий Vinted відкритий на цьому Mac. Checkout зупинено.",
    )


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
    persistent_browser: bool = False
    checkout_id: str = ""
    local_browser: bool = False
    code: str = ""
    trace_id: str = ""
    elapsed_ms: int = 0
    timings: tuple[dict[str, object], ...] = ()
    summary: dict | None = None
    pay_armed: bool = False


@dataclass(frozen=True)
class ConfirmPaymentResult:
    ok: bool
    message: str


class _RetryCheckout(Exception):
    """Restart checkout after the current browser/proxy has been closed."""


def _env_truthy(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def checkout_click_pay_enabled() -> bool:
    """Застарілий прапорець: фінальний Pay тепер завжди ручний."""
    return False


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


def _cooldown_proxy(proxy_url: str | None, *, seconds: float = 600.0) -> None:
    if not proxy_url:
        return
    try:
        from vinted_proxy_pool import get_pool

        get_pool().mark_bad(proxy_url, seconds=seconds)
    except Exception:
        logger.debug("Could not cooldown Vinted proxy", exc_info=True)


def _checkout_url_for_diagnostics(raw_url: str) -> str:
    """Keep the useful host/path but never put query data in local diagnostics."""
    parsed = urlparse(raw_url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"[:500]


def _proxy_label(proxy_url: str | None) -> str:
    if not proxy_url:
        return "none"
    parsed = urlparse(proxy_url)
    host = parsed.hostname or "unknown"
    return f"{host}:{parsed.port or 0}"


async def _diagnose_checkout_entry(page, response) -> tuple[str | None, dict[str, object]]:
    """Classify the first item-page navigation without persisting session data."""
    status = getattr(response, "status", None)
    html = ""
    try:
        html = await page.content()
    except Exception:
        pass

    headers = getattr(response, "headers", {}) or {}
    safe_headers = {
        key: headers[key]
        for key in ("server", "content-type", "cf-ray", "x-datadome", "x-request-id")
        if key in headers
    }
    from vinted_antibot import html_looks_like_hard_challenge

    hard_challenge = html_looks_like_hard_challenge(html)
    details: dict[str, object] = {
        "status": status,
        "url": _checkout_url_for_diagnostics(page.url),
        "html_length": len(html),
        "hard_challenge": hard_challenge,
        "headers": safe_headers,
    }
    if hard_challenge:
        return "captcha", details
    if status == 401:
        return "session_invalid", details
    if status == 403:
        return "access_denied", details
    return None, details


async def _dump_checkout_entry_failure(
    *,
    page,
    response,
    domain: str,
    proxy_url: str | None,
    kind: str,
    details: dict[str, object],
) -> None:
    """Write privacy-conscious checkout diagnostics; cookies and HTML are excluded."""
    try:
        from debug_dump import dump_dir, dump_event

        payload = {
            "domain": domain,
            "proxy": _proxy_label(proxy_url),
            "classification": kind,
            **details,
        }
        event_path = dump_event("vinted_checkout_entry_failure", payload)
        screenshot_path = ""
        if _env_truthy("VINTED_CHECKOUT_DEBUG_SCREENSHOT", "0"):
            screenshot = dump_dir() / f"vinted_checkout_{kind}_{uuid.uuid4().hex[:10]}.png"
            await page.screenshot(path=str(screenshot), full_page=False)
            screenshot_path = str(screenshot)
        logger.warning(
            "Vinted checkout entry %s domain=%s status=%s proxy=%s diag=%s screenshot=%s",
            kind,
            domain,
            details.get("status"),
            _proxy_label(proxy_url),
            event_path,
            screenshot_path or "disabled",
        )
    except Exception:
        logger.debug("Could not persist Vinted checkout entry diagnostics", exc_info=True)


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
                    # A challenge is not proof that a network-healthy proxy
                    # is dead, so session checks must not poison the pool.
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


async def _click_buy_and_follow_popup(
    page, selectors: list[str], *, timeout_ms: int
):
    """Click Buy and continue in a popup/new tab when Vinted opens one."""
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    except ImportError:
        PlaywrightTimeoutError = TimeoutError

    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout_ms)
            try:
                async with page.expect_popup(timeout=1_500) as popup_info:
                    await loc.click(timeout=timeout_ms)
                popup = await popup_info.value
                try:
                    await popup.wait_for_load_state("domcontentloaded", timeout=10_000)
                except Exception:
                    pass
                popup.set_default_timeout(STEP_TIMEOUT_MS)
                return popup, sel
            except PlaywrightTimeoutError:
                # Most Vinted builds navigate the current tab instead of a popup.
                return page, sel
        except Exception:
            continue
    return page, None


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


def local_checkout_mode_enabled() -> bool:
    """True only for the explicit buyer-Mac checkout mode."""
    return os.getenv("CHECKOUT_MODE", "").strip().lower() == "local_playwright"


def _mac_agent_settings() -> tuple[str | None, str | None]:
    url = os.getenv("MAC_CHECKOUT_URL", "").strip().rstrip("/")
    secret = os.getenv("MAC_AGENT_SECRET", "").strip()
    if not url.startswith("http://127.0.0.1:"):
        return None, None
    return url, secret or None


PROFILE_BUSY_RETRY_DELAY_S = 30.0


def _mac_gate(account_id: str, host: str, db_path: str) -> str | None:
    """Стан акаунта на сервері до виклику Mac. None означає, що можна готувати checkout."""
    acc = vinted_accounts_db.get_account(account_id, host, db_path)
    if acc is None:
        return "account_missing"
    if acc.blocked_until and acc.blocked_until > time.time():
        return "blocked_cooldown"
    if acc.status != vinted_accounts_db.LOGGED_IN:
        # This is a server-side gate.  No request reached the Mac, therefore
        # no Chrome window was opened and the reply must not claim otherwise.
        return "account_login_required"
    return None


def _mac_failure(
    domain: str,
    code: str,
    agent_message: str = "",
    *,
    summary: dict | None = None,
    trace_id: str = "",
    elapsed_ms: int = 0,
    timings: tuple = (),
) -> PrepareCheckoutResult:
    info = checkout_codes.describe_prepare(code, agent_message, summary)
    return PrepareCheckoutResult(
        False,
        domain,
        "",
        info.message,
        code=code,
        trace_id=trace_id,
        elapsed_ms=elapsed_ms,
        timings=timings,
        summary=summary,
    )


def _record_account_code(account_id: str, host: str, code: str, db_path: str | None) -> None:
    if not db_path or code not in checkout_codes.STATUS_CHANGING_CODES:
        return
    try:
        vinted_accounts_db.apply_agent_code(
            account_id, host, code,
            detail=checkout_codes.PREPARE_MESSAGES.get(code, ""),
            source=vinted_accounts_db.SOURCE_CHECK, db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001 - статус не має ламати відповідь клієнту
        logger.warning("Could not record Vinted account status: %s", type(exc).__name__)


async def _reconcile_mac_session(
    account_id: str, host: str, db_path: str
) -> str:
    """Ask the attached Mac whether a server-side stale status is still true.

    The server deliberately remembers a failed login/challenge so it does not
    repeatedly press Buy.  That status can outlive a successful human action in
    the persistent Mac Chrome profile, though.  A Buy request is a useful,
    explicit moment to reconcile it: this call only opens the profile home page
    and never reaches a listing, Buy, delivery, or Pay.
    """
    payload = await asyncio.to_thread(mac_client.session_check, account_id, host)
    code = str(payload.get("code") or "agent_error")
    if payload.get("ok") is True and payload.get("logged_in") is True:
        code = "ok"
    elif payload.get("ok") is True and payload.get("logged_in") is False:
        code = "login_required"

    if code in {"ok", "login_required", "blocked", "datadome_challenge"}:
        try:
            vinted_accounts_db.apply_agent_code(
                account_id,
                host,
                code,
                detail=checkout_codes.PREPARE_MESSAGES.get(code, ""),
                source=vinted_accounts_db.SOURCE_CHECK,
                db_path=db_path,
            )
        except Exception as exc:  # noqa: BLE001 - do not guess that a session is live
            logger.warning("Could not reconcile Mac Vinted session: %s", type(exc).__name__)
            return "agent_error"
    return code


async def _prepare_checkout_on_mac(
    *,
    item_url: str,
    domain: str,
    checkout_id: str,
    chat_id: int | None = None,
    account_id: str | None = None,
    db_path: str | None = None,
    storage_state: dict | None = None,
) -> PrepareCheckoutResult:
    """Ask the localhost-only Mac agent to stop at Pay in visible Chrome.

    The server sends only account_id and the region: the session lives in the Mac
    Chrome profile (storage_state is no longer accepted and is ignored here).
    With db_path, the account must be logged_in on the server, and the codes
    login_required / blocked / datadome_challenge update its status.
    """
    del storage_state  # deprecated: the Mac profile owns the session
    host = vinted_accounts_db.host_for_short(domain)
    if host is None:
        return _mac_failure(domain, "bad_request")
    if account_id is None:
        if chat_id is None:
            return _mac_failure(domain, "bad_request")
        account_id = vinted_accounts_db.client_account_id(chat_id)
    if db_path:
        gate = _mac_gate(account_id, host, db_path)
        if gate == "account_login_required":
            # Do not make the buyer manually run a separate "check session"
            # just because the server remembers an old result.  A live Mac
            # session immediately unlocks this very checkout; a genuinely
            # expired session returns a precise login/challenge error below.
            session_code = await _reconcile_mac_session(account_id, host, db_path)
            if session_code != "ok":
                return _mac_failure(domain, session_code, trace_id=checkout_id)
            gate = _mac_gate(account_id, host, db_path)
        if gate:
            return _mac_failure(domain, gate, trace_id=checkout_id)

    started = time.perf_counter()
    request_id = f"checkout-{checkout_id or uuid.uuid4().hex}"
    payload = await asyncio.to_thread(mac_client.prepare, request_id, item_url, account_id, host)
    if str(payload.get("code") or "") == "profile_busy":
        logger.info("Mac profile busy; one retry in %.0fs", PROFILE_BUSY_RETRY_DELAY_S)
        await asyncio.sleep(PROFILE_BUSY_RETRY_DELAY_S)
        payload = await asyncio.to_thread(mac_client.prepare, request_id, item_url, account_id, host)

    result_domain = str(payload.get("domain") or domain)
    agent_message = str(payload.get("message") or "")
    ok = payload.get("ok") is True
    code = str(payload.get("code") or "")
    if ok and not code:
        code = "checkout_ready"
    if not code:
        code = "browser_error"
    trace_id = str(payload.get("trace_id") or checkout_id)
    try:
        elapsed_ms = max(0, int(payload.get("elapsed_ms") or 0))
    except (TypeError, ValueError):
        elapsed_ms = 0
    raw_timings = payload.get("timings")
    timings = tuple(item for item in raw_timings if isinstance(item, dict)) if isinstance(raw_timings, list) else ()
    roundtrip_ms = round((time.perf_counter() - started) * 1_000)
    timings += ({"name": "server_to_mac_roundtrip", "duration_ms": roundtrip_ms, "outcome": "ok"},)
    elapsed_ms = max(elapsed_ms, roundtrip_ms)
    summary = checkout_codes.clean_summary(payload.get("summary"))
    pay_armed = payload.get("pay_armed") is True
    logger.info("Mac agent prepare: ok=%s code=%s trace=%s elapsed_ms=%s", ok, code, trace_id, elapsed_ms)

    if not ok:
        _record_account_code(account_id, host, code, db_path)
        return _mac_failure(
            result_domain, code, agent_message, summary=summary,
            trace_id=trace_id, elapsed_ms=elapsed_ms, timings=timings,
        )
    agent_checkout_id = str(payload.get("checkout_id") or "")
    if not agent_checkout_id:
        return _mac_failure(
            result_domain, "agent_error", "Mac-agent не повернув ID checkout.",
            trace_id=trace_id, elapsed_ms=elapsed_ms, timings=timings,
        )
    return PrepareCheckoutResult(
        True,
        result_domain,
        "",
        checkout_codes.describe_prepare("checkout_ready", agent_message).message,
        persistent_browser=True,
        checkout_id=agent_checkout_id,
        local_browser=True,
        code=code,
        trace_id=trace_id,
        elapsed_ms=elapsed_ms,
        timings=timings,
        summary=summary,
        pay_armed=pay_armed,
    )


async def probe_checkout_on_mac(
    *, item_url: str, request_id: str | None = None
) -> PrepareCheckoutResult:
    """Read-only local Chrome timing probe. It never presses Buy or Pay."""
    domain = _domain_from_item_url(item_url)
    if not domain:
        return PrepareCheckoutResult(False, "", "", "Потрібен HTTPS URL лота Vinted.")
    agent_url, secret = _mac_agent_settings()
    if not agent_url or not secret:
        return PrepareCheckoutResult(
            False,
            domain,
            "",
            "Локальний Mac checkout не налаштований: MAC_CHECKOUT_URL і MAC_AGENT_SECRET.",
        )
    trace_id = request_id or f"probe-{uuid.uuid4().hex}"
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(35.0, connect=5.0)) as client:
            response = await client.post(
                f"{agent_url}/v1/probe",
                headers={"X-Mac-Agent-Secret": secret},
                json={"request_id": trace_id, "item_url": item_url},
            )
        payload = response.json() if response.status_code == 200 else {}
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Mac checkout probe unavailable domain=%s: %s", domain, type(exc).__name__)
        return PrepareCheckoutResult(
            False, domain, "", "Mac-agent недоступний; probe не виконував Buy."
        )
    if not isinstance(payload, dict):
        return PrepareCheckoutResult(False, domain, "", "Mac-agent повернув некоректну probe-відповідь.")
    raw_timings = payload.get("timings")
    timings = tuple(item for item in raw_timings if isinstance(item, dict)) if isinstance(raw_timings, list) else ()
    roundtrip_ms = round((time.perf_counter() - started) * 1_000)
    timings += ({"name": "server_to_mac_roundtrip", "duration_ms": roundtrip_ms, "outcome": "ok"},)
    try:
        elapsed_ms = max(0, int(payload.get("elapsed_ms") or 0))
    except (TypeError, ValueError):
        elapsed_ms = 0
    return PrepareCheckoutResult(
        bool(payload.get("ok")),
        str(payload.get("domain") or domain),
        "",
        str(payload.get("message") or "Mac-agent не повернув деталі."),
        code=str(payload.get("code") or ""),
        trace_id=str(payload.get("trace_id") or trace_id),
        elapsed_ms=max(elapsed_ms, roundtrip_ms),
        timings=timings,
    )


async def _cancel_mac_checkout(checkout_id: str) -> None:
    if not checkout_id:
        return
    result = await asyncio.to_thread(mac_client.cancel, checkout_id)
    if result.get("cancelled") is not True:
        logger.warning("Could not cancel Mac checkout: code=%s", result.get("code"))


async def _prepare_checkout_persistent(
    *,
    chat_id: int,
    item_url: str,
    encryption_key: str,
    db_path: str,
    domain: str,
    storage_state: dict,
    prefs_db_path: str | None,
    checkout_id: str | None,
    proxy_attempt: int,
) -> PrepareCheckoutResult:
    """Prepare Buy/Pay and leave the page alive for Telegram confirmation."""
    from vinted_browser_manager import get_manager, profile_key

    manager = get_manager()
    browser_key = profile_key(chat_id, domain)
    if manager.has_pending_for_profile(browser_key):
        return PrepareCheckoutResult(
            False,
            domain,
            "",
            "Для цього Vinted-регіону вже відкритий checkout. "
            "Підтвердіть або дочекайтеся завершення попередньої покупки.",
        )

    proxy_url = _resolve_actor_proxy()
    if not proxy_url and not _env_truthy("VINTED_CHECKOUT_ALLOW_NO_PROXY", "0"):
        return PrepareCheckoutResult(False, domain, "", _NO_PROXY_HINT)

    proxy_conf = None
    if proxy_url:
        from vinted_proxy_pool import playwright_proxy_config

        proxy_conf = playwright_proxy_config(proxy_url)

    checkout_id = str(checkout_id or f"manual-{uuid.uuid4().hex}")
    tmp_path: Path | None = None
    profile = None
    try:
        tmp_path = _write_storage_state(storage_state)
        profile, page = await manager.open_page(
            chat_id=chat_id,
            domain=domain,
            storage_state_path=str(tmp_path),
            proxy_config=proxy_conf,
            proxy_url=proxy_url,
        )
        page.set_default_timeout(STEP_TIMEOUT_MS)
        response = await page.goto(
            item_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
        )
        entry_kind, entry_details = await _diagnose_checkout_entry(page, response)
        if entry_kind:
            failed_url = page.url
            await _dump_checkout_entry_failure(
                page=page,
                response=response,
                domain=domain,
                proxy_url=proxy_url,
                kind=entry_kind,
                details=entry_details,
            )
            await manager.discard_profile(browser_key)
            if entry_kind == "session_invalid":
                sessions_db.set_session_status(
                    chat_id,
                    sessions_db.PLATFORM_VINTED,
                    domain,
                    sessions_db.STATUS_INVALID,
                    db_path=db_path,
                )
                return PrepareCheckoutResult(False, domain, failed_url, _RELOGIN_HINT)
            if entry_kind == "captcha":
                # A hard challenge is not proof that this proxy is dead. Do
                # not burn the rest of the pool with automatic retries.
                return PrepareCheckoutResult(False, domain, failed_url, _CAPTCHA_HINT)

            # A bare 403 may be an IP/edge refusal. Quarantine this proxy for
            # longer, then make at most one existing retry through the pool.
            _cooldown_proxy(proxy_url, seconds=1800)
            if proxy_attempt < 1:
                return await _prepare_checkout_persistent(
                    chat_id=chat_id,
                    item_url=item_url,
                    encryption_key=encryption_key,
                    db_path=db_path,
                    domain=domain,
                    storage_state=storage_state,
                    prefs_db_path=prefs_db_path,
                    checkout_id=checkout_id,
                    proxy_attempt=proxy_attempt + 1,
                )
            return PrepareCheckoutResult(
                False,
                domain,
                failed_url,
                "Vinted відхилив доступ до checkout через поточний IP. "
                "Оплату не запускали; повторні автоматичні спроби зупинено.",
            )

        try:
            from vinted_session_capture import _dismiss_gate_modals

            await _dismiss_gate_modals(page, domain)
        except Exception:
            pass

        page, bought = await _click_buy_and_follow_popup(
            page, checkout_sel.BUY_BUTTON_SELECTORS, timeout_ms=STEP_TIMEOUT_MS
        )
        if not bought:
            html = ""
            try:
                html = await page.content()
            except Exception:
                pass
            pending = checkout_sel.propose_from_failure(
                "buy", page.url, html[:80_000], list(checkout_sel.BUY_BUTTON_SELECTORS[:3])
            )
            extra = (
                f" Proposal checkout selectors: /approve_extractor {pending.id}"
                if pending
                else ""
            )
            return PrepareCheckoutResult(
                False,
                domain,
                page.url,
                "Не знайдено кнопку Buy на сторінці лота. "
                "Селектори застаріли, лот недоступний або сесія не залогінена."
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
                    if not any(p in text for p in ("pay", "zahl", "payer", "оплат")):
                        await loc.click(timeout=3_000)
            except Exception:
                pass

        pay_sel = await _wait_first_visible(
            page, checkout_sel.PAY_SCREEN_SELECTORS, timeout_ms=STEP_TIMEOUT_MS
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
            extra = (
                f" Proposal: /approve_extractor {pending.id}" if pending else ""
            )
            return PrepareCheckoutResult(
                False,
                domain,
                checkout_url,
                "Після Buy не знайдено екран Pay." + extra,
            )

        prefs_note = ""
        prefs_need_manual_fix = False
        try:
            import checkout_prefs
            from vinted_checkout_apply import apply_checkout_prefs

            prefs_path = prefs_db_path or checkout_prefs.DEFAULT_DB_PATH
            prefs = checkout_prefs.get_prefs(
                chat_id, domain, encryption_key, prefs_path
            )
            applied = await apply_checkout_prefs(page, prefs)
            prefs_note = applied.message
            if not applied.ok:
                return PrepareCheckoutResult(
                    False,
                    domain,
                    page.url,
                    "Checkout заблоковано: " + applied.message,
                    pay_sel,
                    persistent_browser=True,
                    checkout_id=checkout_id,
                )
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
            logger.warning("persistent checkout prefs apply failed: %s", prefs_exc)
            return PrepareCheckoutResult(
                False,
                domain,
                page.url,
                f"Checkout заблоковано: не вдалося перевірити доставку ({prefs_exc}).",
                pay_sel,
                persistent_browser=True,
                checkout_id=checkout_id,
            )

        manager.add_pending(
            checkout_id=checkout_id,
            profile=profile,
            chat_id=chat_id,
            domain=domain,
            item_url=item_url,
            page=page,
            pay_selector=pay_sel,
        )
        sessions_db.set_session_status(
            chat_id,
            sessions_db.PLATFORM_VINTED,
            domain,
            sessions_db.STATUS_ACTIVE,
            touch_validated=True,
            db_path=db_path,
        )
        try:
            new_state = await profile.context.storage_state()
            sessions_db.import_storage_state_dict(
                chat_id,
                encryption_key,
                new_state,
                db_path=db_path,
                preferred_domain=domain,
            )
        except Exception:
            logger.debug("Could not refresh persistent storage_state", exc_info=True)

        message = (
            "Checkout відкритий у постійному Vinted-браузері. "
            "Перевірте суму та доставку, потім натисніть «Підтвердити оплату»."
        )
        if prefs_need_manual_fix:
            message = (
                "Checkout відкритий, але частину даних доставки/оплати не вдалося "
                "підставити автоматично. Виправте їх у браузері, перевірте суму "
                "і лише потім натисніть «Підтвердити оплату»."
            )
        if prefs_note:
            message += f"\n({prefs_note})"
        return PrepareCheckoutResult(
            True,
            domain,
            checkout_url,
            message,
            pay_sel,
            persistent_browser=True,
            checkout_id=checkout_id,
        )
    except Exception as exc:
        logger.exception(
            "persistent Vinted checkout failed chat_id=%s domain=%s url=%s",
            chat_id,
            domain,
            item_url,
        )
        if profile is not None and not manager.has_pending_for_profile(browser_key):
            await manager.discard_profile(browser_key)
        return PrepareCheckoutResult(False, domain, "", f"Помилка постійного браузера: {exc}")
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


async def confirm_checkout_payment(
    checkout_id: str,
    *,
    requester_chat_id: int,
    item_url: str,
) -> ConfirmPaymentResult:
    """Click Pay in a parked checkout after a second Telegram confirmation."""
    if local_checkout_mode_enabled():
        return ConfirmPaymentResult(
            False,
            "Mac checkout зупинено перед Pay. Перевірте суму, доставку й картку "
            "у Chrome на Mac та натисніть Pay/пройдіть 3DS там вручну.",
        )
    from vinted_browser_manager import get_manager

    pending = get_manager().get_pending(checkout_id)
    if pending is None:
        return ConfirmPaymentResult(
            False,
            "Checkout вже закритий або протермінований. Натисніть «Придбати» ще раз.",
        )
    if pending.chat_id != int(requester_chat_id) or pending.item_url != item_url:
        return ConfirmPaymentResult(False, "Checkout належить іншій сесії або іншому лоту.")

    async with pending.pay_lock:
        if pending.payment_clicked:
            return ConfirmPaymentResult(False, "Оплату для цього checkout вже запускали.")
        try:
            if pending.page.is_closed():
                return ConfirmPaymentResult(False, "Вікно checkout вже закрите.")
            if await _page_looks_like_captcha(pending.page):
                return ConfirmPaymentResult(False, _CAPTCHA_HINT)
            clicked = await _click_first(
                pending.page,
                [pending.pay_selector, *checkout_sel.PAY_SCREEN_SELECTORS],
                timeout_ms=STEP_TIMEOUT_MS,
            )
            if not clicked:
                return ConfirmPaymentResult(
                    False,
                    "Кнопку Pay не вдалося натиснути. Перевірте checkout у браузері.",
                )
            pending.payment_clicked = True
            return ConfirmPaymentResult(
                True,
                "Pay натиснуто у постійному браузері. Якщо Vinted показав 3DS або "
                "підтвердження банку, завершіть його у відкритому вікні.",
            )
        except Exception as exc:
            logger.exception("persistent Vinted Pay failed checkout_id=%s", checkout_id)
            return ConfirmPaymentResult(False, f"Помилка натискання Pay: {exc}")


async def cancel_checkout(checkout_id: str) -> None:
    if local_checkout_mode_enabled():
        await _cancel_mac_checkout(checkout_id)
        return
    from vinted_browser_manager import get_manager

    await get_manager().cancel_pending(checkout_id)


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
    checkout_id: str | None = None,
    _proxy_attempt: int = 0,
) -> PrepareCheckoutResult:
    """Лот → Buy → prefs autofill → екран Pay у постійному браузері.

    A hard Datadome response invalidates the current proxy for a short period
    and retries once through the next pool entry. The retry is raised out of
    the browser context so the failed browser is always closed first.
    """
    if click_pay:
        logger.warning(
            "Ignoring click_pay=True: Pay requires the separate Telegram confirmation"
        )
    click_pay = False

    parsed_url = urlparse(item_url)
    url_domain = _domain_from_item_url(item_url)
    if parsed_url.scheme != "https" or not url_domain:
        return PrepareCheckoutResult(
            False,
            "",
            "",
            "Невідоме або небезпечне посилання. Потрібен HTTPS URL оголошення з підтримуваного домену Vinted.",
        )
    requested_domain = (domain or "").strip().lower() or None
    if requested_domain and requested_domain not in DOMAIN_HOSTS:
        return PrepareCheckoutResult(
            False, requested_domain, "", "Невідомий регіон Vinted. Checkout зупинено."
        )
    if requested_domain and requested_domain != url_domain:
        return PrepareCheckoutResult(
            False,
            url_domain,
            "",
            f"Регіон не збігається: посилання веде на Vinted {url_domain}, а вибрано {requested_domain}. Checkout зупинено.",
        )
    prefer = url_domain
    # In local mode the Mac Chrome profile owns the Vinted session. The server sends
    # only account_id + region and requires a logged_in account in vinted_accounts.
    if local_checkout_mode_enabled():
        return await _prepare_checkout_on_mac(
            item_url=item_url,
            domain=prefer,
            checkout_id=str(checkout_id or f"mac-{uuid.uuid4().hex}"),
            chat_id=chat_id,
            db_path=db_path,
        )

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
        return PrepareCheckoutResult(
            False,
            prefer,
            "",
            "Не вдалося однозначно визначити регіон Vinted. Checkout зупинено.",
        )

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

    if _env_truthy("VINTED_PERSISTENT_BROWSER", "1"):
        return await _prepare_checkout_persistent(
            chat_id=chat_id,
            item_url=item_url,
            encryption_key=encryption_key,
            db_path=db_path,
            domain=target.domain,
            storage_state=storage_state,
            prefs_db_path=prefs_db_path,
            checkout_id=checkout_id,
            proxy_attempt=_proxy_attempt,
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

                response = await page.goto(
                    item_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS
                )

                # 401/403 from the origin is a proxy/session failure, not a
                # selector problem. Rotate before spending time on the UI.
                response_status = getattr(response, "status", None)
                if response_status in {401, 403}:
                    _cooldown_proxy(proxy_url)
                    if _proxy_attempt < 1:
                        raise _RetryCheckout()
                    return PrepareCheckoutResult(
                        False, target.domain, page.url, _CAPTCHA_HINT
                    )

                if await _page_looks_like_captcha(page):
                    _cooldown_proxy(proxy_url)
                    if _proxy_attempt < 1:
                        raise _RetryCheckout()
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

                page, bought = await _click_buy_and_follow_popup(
                    page, checkout_sel.BUY_BUTTON_SELECTORS, timeout_ms=STEP_TIMEOUT_MS
                )
                if not bought:
                    html = ""
                    try:
                        html = await page.content()
                    except Exception:
                        pass
                    if await _page_looks_like_captcha(page):
                        _cooldown_proxy(proxy_url)
                        if _proxy_attempt < 1:
                            raise _RetryCheckout()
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
                    if await _page_looks_like_captcha(page):
                        _cooldown_proxy(proxy_url)
                        if _proxy_attempt < 1:
                            raise _RetryCheckout()
                        return PrepareCheckoutResult(
                            False, target.domain, checkout_url, _CAPTCHA_HINT
                        )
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
                try:
                    import checkout_prefs
                    from vinted_checkout_apply import apply_checkout_prefs

                    prefs_path = prefs_db_path or checkout_prefs.DEFAULT_DB_PATH
                    prefs = checkout_prefs.get_prefs(
                        chat_id, target.domain, encryption_key, prefs_path
                    )
                    applied = await apply_checkout_prefs(page, prefs)
                    prefs_note = applied.message
                    if not applied.ok:
                        return PrepareCheckoutResult(
                            False,
                            target.domain,
                            page.url,
                            "Checkout заблоковано: " + applied.message,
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
                    return PrepareCheckoutResult(
                        False,
                        target.domain,
                        page.url,
                        f"Checkout заблоковано: не вдалося перевірити доставку ({prefs_exc}).",
                        pay_sel,
                        paid=False,
                    )

                # Never click Pay here. The URL is handed back only after the
                # checkout screen is real; payment/3DS stays with the buyer.
                paid = False
                message = (
                    "Checkout підготовлено. Відкрийте checkout у тому ж "
                    "Vinted-акаунті й натисніть «Оплатити»."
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
    except _RetryCheckout:
        if _proxy_attempt < 1:
            logger.warning(
                "Retrying Vinted checkout through the next proxy (attempt %s)",
                _proxy_attempt + 2,
            )
            return await prepare_checkout(
                chat_id,
                item_url,
                encryption_key,
                db_path,
                domain=domain,
                headless=headless,
                click_pay=False,
                prefs_db_path=prefs_db_path,
                checkout_id=checkout_id,
                _proxy_attempt=_proxy_attempt + 1,
            )
        return PrepareCheckoutResult(False, target.domain, "", _CAPTCHA_HINT)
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
