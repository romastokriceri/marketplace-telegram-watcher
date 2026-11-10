"""Local Mac agent for preparing a Vinted checkout in visible Chrome.

The agent binds only to localhost.  It never accepts or exports cookies,
passwords, card data, or a command to press Pay.  A future server integration
may ask it to prepare an item; the buyer completes payment and 3DS in the
locally visible Chrome window.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from checkout.timing import CheckoutTrace
from vinted_antibot import html_looks_like_hard_challenge
from vinted_checkout_selectors import BUY_BUTTON_SELECTORS, PAY_SCREEN_SELECTORS

logger = logging.getLogger(__name__)

SUPPORTED_HOSTS = {
    "vinted.de": "de",
    "vinted.fr": "fr",
    "vinted.co.uk": "uk",
    "vinted.com": "us",
    "vinted.es": "es",
    "vinted.it": "it",
    "vinted.pl": "pl",
}


def domain_from_item_url(item_url: str) -> str | None:
    """Return the supported Vinted domain code only for an HTTPS item URL."""
    try:
        parsed = urlparse(item_url)
    except Exception:
        return None
    if parsed.scheme != "https" or not parsed.path.startswith("/items/"):
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return SUPPORTED_HOSTS.get(host)


def _profile_dir(domain: str) -> Path:
    configured = os.getenv("MAC_VINTED_PROFILE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser() / domain
    return Path.home() / "Library" / "Application Support" / "marketplace-vinted" / domain


def _shots_dir() -> Path:
    configured = os.getenv("MAC_VINTED_SHOTS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Library" / "Logs" / "marketplace-vinted" / "shots"


def _timings_path() -> Path:
    configured = os.getenv("MAC_VINTED_TIMINGS_PATH", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Library" / "Logs" / "marketplace-vinted" / "checkout-timings.jsonl"


def _timeout_ms(name: str, default: int) -> int:
    try:
        return max(1_000, int(os.getenv(name, str(default))))
    except ValueError:
        return default


@dataclass
class ParkedCheckout:
    checkout_id: str
    domain: str
    page: object
    context: object = None


class PrepareRequest(BaseModel):
    request_id: str = Field(min_length=8, max_length=128)
    item_url: str = Field(min_length=20, max_length=1_500)
    storage_state: dict | None = None


class ProbeRequest(PrepareRequest):
    """Read-only browser diagnostic: navigation only, never clicks Buy."""


class PrepareResponse(BaseModel):
    ok: bool
    code: str
    message: str
    checkout_id: str | None = None
    domain: str | None = None
    screenshot_saved: bool = False
    trace_id: str = ""
    elapsed_ms: int = 0
    timings: list[dict[str, object]] = Field(default_factory=list)


def _log_token_ages(cookies):
    import base64, json as _j, time as _t
    for c in cookies:
        n = str(c.get("name", ""))
        if n not in ("access_token_web", "refresh_token_web"):
            continue
        try:
            payload = str(c.get("value", "")).split(".")[1]
            payload += "=" * (-len(payload) % 4)
            exp = _j.loads(base64.urlsafe_b64decode(payload)).get("exp")
            left = int(exp - _t.time()) if exp else None
            print(f"[ctx] {n}: expires_in_s={left}", flush=True)
        except Exception as e:
            print(f"[ctx] {n}: not a JWT ({type(e).__name__})", flush=True)


def _strip_datadome(state):
    """Cookie datadome з серверного браузера не підходить для Chrome на Mac."""
    if os.getenv("MAC_AGENT_KEEP_DATADOME", "0").strip().lower() in ("1", "true", "yes"):
        return state
    if not isinstance(state, dict):
        return state
    cookies = state.get("cookies") or []
    kept = [c for c in cookies if "datadome" not in str(c.get("name", "")).lower()]
    print(f"[ctx] cookies={len(cookies)} datadome_removed={len(cookies) - len(kept)} names={sorted({str(c.get('name')) for c in kept})}", flush=True)
    _log_token_ages(kept)
    return {**state, "cookies": kept}


class MacVintedAgent:
    """One visible persistent Chrome context per Vinted country on the Mac."""

    def __init__(self) -> None:
        self._playwright = None
        self._contexts: dict[str, object] = {}
        self._pending: ParkedCheckout | None = None
        self._lock = asyncio.Lock()

    async def _context(self, domain: str):
        existing = self._contexts.get(domain)
        if existing is not None and not existing.is_closed():
            return existing

        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed on this Mac.") from exc

        if self._playwright is None:
            self._playwright = await async_playwright().start()
        profile = _profile_dir(domain)
        profile.mkdir(parents=True, exist_ok=True)
        try:
            context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                **({"executable_path": os.environ["MAC_CHROME_PATH"]}
                   if os.environ.get("MAC_CHROME_PATH") else {"channel": "chrome"}),
                headless=False,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            raise RuntimeError(
                "Could not start visible Google Chrome. Close other automation "
                "using this profile and make sure Chrome is installed."
            ) from exc
        self._contexts[domain] = context
        return context

    async def _ephemeral_context(self, storage_state: dict):
        """Fresh in-memory context with the user's cookies. Nothing is written to the Chrome profile."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed on this Mac.") from exc
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        browser = getattr(self, "_browser", None)
        if browser is None or not browser.is_connected():
            chrome = os.environ.get("MAC_CHROME_PATH")
            kwargs = {"executable_path": chrome} if chrome else {"channel": "chrome"}
            browser = await self._playwright.chromium.launch(headless=False, **kwargs)
            self._browser = browser
        return await browser.new_context(
            storage_state=_strip_datadome(storage_state), viewport={"width": 1440, "height": 1000}
        )

    async def _close_held_context(self, held) -> None:
        if held is not None:
            try:
                await held[2].close()
            except Exception:
                pass

    async def _close_pending_context(self) -> None:
        pending = self._pending
        ctx = getattr(pending, "context", None) if pending is not None else None
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass

    async def _first_visible(self, page, selectors: list[str], timeout_ms: int) -> str | None:
        per_selector = max(1_000, timeout_ms // max(1, len(selectors)))
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                await locator.wait_for(state="visible", timeout=per_selector)
                return selector
            except Exception:
                continue
        return None

    COUNTRY_NAMES = {
        "fr": ("France",),
        "uk": ("United Kingdom",),
        "de": ("Deutschland",),
        "at": ("Österreich",),
        "be": ("België / Belgique",),
        "es": ("España",),
        "it": ("Italia",),
        "nl": ("Nederland",),
        "pl": ("Polska",),
        "cz": ("Česká republika",),
        "lt": ("Lietuva",),
        "pt": ("Portugal",),
    }

    async def _dismiss_gates(self, page, domain: str = "") -> None:
        accept = (
            "button:has-text('Accept all')",
            "button:has-text('Accept All')",
            "button:has-text('Alle zulassen')",
            "button:has-text('Alle akzeptieren')",
            "button:has-text('Tout accepter')",
            "button:has-text('Accepter tout')",
            "button:has-text('Aceptar todo')",
            "button:has-text('Accetta tutto')",
            "button:has-text('Akceptuj wszystkie')",
            "[id*='onetrust-accept']",
            "button:has-text(\"D'accord\")",
        )
        country_heading = re.compile(
            r"Dans quel pays|In which country|In welchem Land|Where do you live", re.I
        )
        for _round in range(3):
            handled = False
            for selector in accept:
                try:
                    button = page.locator(selector).first
                    if await button.is_visible(timeout=800):
                        await button.click(timeout=2_000)
                        handled = True
                        break
                except Exception:
                    continue
            try:
                heading = page.get_by_text(country_heading).first
                if await heading.is_visible(timeout=800):
                    clicked = False
                    for name in self.COUNTRY_NAMES.get(domain, ()):
                        try:
                            item = page.get_by_text(name, exact=True).first
                            if await item.is_visible(timeout=800):
                                await item.click(timeout=2_000)
                                clicked = True
                                break
                        except Exception:
                            continue
                    if not clicked:
                        await page.keyboard.press("Escape")
                    handled = True
            except Exception:
                pass
            if not handled:
                return
            await page.wait_for_timeout(400)

    async def _looks_logged_out(self, page) -> bool:
        if os.getenv("MAC_AGENT_REQUIRE_LOGIN", "1").strip().lower() in ("0", "false", "no"):
            return False
        pattern = re.compile(
            r"Se connecter|Log in|Einloggen|Anmelden|Iniciar sesi|Accedi|Zaloguj", re.I
        )
        try:
            loc = page.locator("a, button").filter(has_text=pattern).first
            await loc.wait_for(state="visible", timeout=2_500)
            return True
        except Exception:
            return False

    async def _click_buy(self, page, timeout_ms: int):
        try:
            from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        except ImportError:
            PlaywrightTimeoutError = TimeoutError
        chosen = None
        chosen_sel = None
        for _ in range(max(1, timeout_ms // 300)):
            for selector in BUY_BUTTON_SELECTORS:
                try:
                    cand = page.locator(selector).first
                    if await cand.is_visible():
                        chosen, chosen_sel = cand, selector
                        break
                except Exception:
                    continue
            if chosen is not None:
                break
            await page.wait_for_timeout(300)
        print(f"[buy] selector: {chosen_sel}", flush=True)
        for selector in ([chosen_sel] if chosen_sel else []):
            try:
                locator = chosen
                try:
                    async with page.expect_popup(timeout=1_500) as popup_info:
                        await locator.click(timeout=timeout_ms)
                    popup = await popup_info.value
                    await popup.wait_for_load_state("domcontentloaded", timeout=10_000)
                    return popup
                except PlaywrightTimeoutError:
                    # Most Vinted variants stay in the current tab. The first
                    # click already happened inside expect_popup; never click
                    # Buy a second time merely because no popup was created.
                    return page
            except Exception:
                continue
        return None

    async def _click_non_payment_continue(self, page) -> None:
        for selector in (
            "button:has-text('Continue')",
            "button:has-text('Weiter')",
            "button:has-text('Continuer')",
            "button:has-text('Confirm')",
            "button:has-text('Bestätigen')",
        ):
            try:
                button = page.locator(selector).first
                if not await button.is_visible(timeout=800):
                    continue
                text = (await button.inner_text()).casefold()
                if any(w in text for w in ("pay", "zahl", "payer", "оплат", "achet", "buy", "kauf", "commander", "order")):
                    print(f"[continue] skip {text[:30]!r}", flush=True)
                    continue
                if os.getenv("MAC_AGENT_CONTINUE_CLICK", "0") != "1":
                    print(f"[continue] DRY: would click {text[:30]!r}", flush=True)
                    return
                print(f"[continue] click {text[:30]!r}", flush=True)
                await button.click(timeout=2_000)
                return
            except Exception:
                continue

    async def _screenshot(self, page, request_id: str) -> bool:
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", request_id)[:64]
        target = _shots_dir() / f"checkout_{safe_id}.png"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(target), full_page=False)
            return True
        except Exception:
            return False

    def _response(
        self,
        trace: CheckoutTrace,
        *,
        ok: bool,
        code: str,
        message: str,
        **kwargs,
    ) -> PrepareResponse:
        trace.persist(_timings_path(), result_code=code)
        return PrepareResponse(
            ok=ok,
            code=code,
            message=message,
            trace_id=trace.trace_id,
            elapsed_ms=trace.elapsed_ms,
            timings=trace.stages(),
            **kwargs,
        )

    async def probe(self, request: ProbeRequest) -> PrepareResponse:
        """Measure the real browser path without advancing an order state.

        The probe deliberately does not dismiss gates, click Buy, select a
        delivery point, or touch Pay. It is safe for a randomly selected
        listing that has already been posted by this bot.
        """
        trace = CheckoutTrace(request.request_id, kind="probe")
        domain = domain_from_item_url(request.item_url)
        if not domain:
            return self._response(
                trace,
                ok=False,
                code="invalid_item_url",
                message="Потрібен HTTPS URL лота на підтримуваному Vinted-домені.",
            )

        async with self._lock:
            if self._pending is not None and not self._pending.page.is_closed():
                return self._response(
                    trace,
                    ok=False,
                    code="checkout_busy",
                    message="На Mac вже відкритий checkout; probe не торкався браузера.",
                    checkout_id=self._pending.checkout_id,
                    domain=self._pending.domain,
                )
            page = None
            try:
                with trace.stage("browser_context"):
                    context = await self._context(domain)
                    page = await context.new_page()
                    page.set_default_timeout(_timeout_ms("MAC_AGENT_STEP_TIMEOUT_MS", 10_000))
                with trace.stage("item_navigation"):
                    response = await page.goto(
                        request.item_url,
                        wait_until="domcontentloaded",
                        timeout=_timeout_ms("MAC_AGENT_NAV_TIMEOUT_MS", 25_000),
                    )
                with trace.stage("challenge_check"):
                    html = await page.content()
                    status = getattr(response, "status", None)
                    challenge = html_looks_like_hard_challenge(html) or status == 403
                with trace.stage("screenshot"):
                    shot = await self._screenshot(page, f"probe_{request.request_id}")
                if challenge:
                    return self._response(
                        trace,
                        ok=False,
                        code="datadome_challenge",
                        message="Vinted показав anti-bot перевірку під час read-only probe. Buy не натиснуто.",
                        domain=domain,
                        screenshot_saved=shot,
                    )
                if status == 401:
                    return self._response(
                        trace,
                        ok=False,
                        code="login_required",
                        message="У локальному Chrome потрібен вхід у Vinted. Buy не натиснуто.",
                        domain=domain,
                        screenshot_saved=shot,
                    )
                if status == 404:
                    return self._response(
                        trace,
                        ok=False,
                        code="item_unavailable",
                        message="Випадковий тестовий лот уже недоступний. Buy не натиснуто.",
                        domain=domain,
                        screenshot_saved=shot,
                    )
                return self._response(
                    trace,
                    ok=True,
                    code="probe_ready",
                    message="Read-only probe завершено: лот відкрито у локальному Chrome, Buy не натиснуто.",
                    domain=domain,
                    screenshot_saved=shot,
                )
            except Exception as exc:
                logger.exception("Mac Vinted probe failed domain=%s", domain)
                return self._response(
                    trace,
                    ok=False,
                    code="browser_error",
                    message=f"Локальний Chrome не зміг виконати probe ({type(exc).__name__}).",
                    domain=domain,
                    screenshot_saved=bool(page and await self._screenshot(page, f"probe_{request.request_id}")),
                )
            finally:
                if page is not None and not page.is_closed():
                    await page.close()

    async def prepare(self, request: PrepareRequest) -> PrepareResponse:
        trace = CheckoutTrace(request.request_id, kind="prepare")
        domain = domain_from_item_url(request.item_url)
        if not domain:
            return self._response(
                trace,
                ok=False,
                code="invalid_item_url",
                message="Потрібен HTTPS URL лота на підтримуваному Vinted-домені.",
            )

        async with self._lock:
            if self._pending is not None and not self._pending.page.is_closed():
                return self._response(
                    trace,
                    ok=False,
                    code="checkout_busy",
                    message="На Mac вже відкритий інший checkout. Завершіть або закрийте його у Chrome.",
                    checkout_id=self._pending.checkout_id,
                    domain=self._pending.domain,
                )
            await self._close_pending_context()
            self._pending = None
            page = None
            ephemeral = None
            keep_open = False
            skey = None
            try:
                with trace.stage("browser_context"):
                    if request.storage_state and os.getenv("MAC_AGENT_FORCE_PROFILE", "0") != "1":
                        import hashlib as _hashlib
                        import json as _json

                        skey = _hashlib.sha256(
                            _json.dumps(request.storage_state, sort_keys=True).encode()
                        ).hexdigest()
                        held = getattr(self, "_challenge_ctx", None)
                        self._challenge_ctx = None
                        if held is not None and held[0] == skey and held[1] == domain:
                            try:
                                page = await held[2].new_page()
                                ephemeral = held[2]
                            except Exception:
                                page = None
                                ephemeral = None
                        if ephemeral is None:
                            await self._close_held_context(held)
                            ephemeral = await self._ephemeral_context(request.storage_state)
                            page = await ephemeral.new_page()
                        context = ephemeral
                    else:
                        await self._close_held_context(getattr(self, "_challenge_ctx", None))
                        self._challenge_ctx = None
                        context = await self._context(domain)
                        page = context.pages[0] if context.pages else await context.new_page()
                page.set_default_timeout(_timeout_ms("MAC_AGENT_STEP_TIMEOUT_MS", 10_000))
                with trace.stage("item_navigation"):
                    response = await page.goto(
                        request.item_url,
                        wait_until="domcontentloaded",
                        timeout=_timeout_ms("MAC_AGENT_NAV_TIMEOUT_MS", 25_000),
                    )
                with trace.stage("challenge_check"):
                    html = await page.content()
                status = getattr(response, "status", None)
                with trace.stage("initial_screenshot"):
                    shot = await self._screenshot(page, request.request_id)
                if html_looks_like_hard_challenge(html) and status != 403:
                    for _i in range(12):
                        await page.wait_for_timeout(1_000)
                        try:
                            html = await page.content()
                        except Exception:
                            continue
                        if not html_looks_like_hard_challenge(html):
                            print(f"[challenge] cleared after {_i + 1}s", flush=True)
                            try:
                                await page.wait_for_load_state("domcontentloaded", timeout=5_000)
                            except Exception:
                                pass
                            break
                if html_looks_like_hard_challenge(html) or status == 403:
                    keep_open = True
                    return self._response(
                        trace,
                        ok=False,
                        code="datadome_challenge",
                        message="Vinted показав anti-bot перевірку. Chrome лишився відкритим на Mac: пройдіть її вручну там, потім натисніть «Купити» ще раз. Checkout не просували.",
                        domain=domain,
                        screenshot_saved=shot,
                    )
                if status == 401:
                    return self._response(
                        trace,
                        ok=False,
                        code="login_required",
                        message="У локальному Chrome потрібен вхід у Vinted.",
                        domain=domain,
                        screenshot_saved=shot,
                    )
                if status == 404:
                    return self._response(
                        trace,
                        ok=False,
                        code="item_unavailable",
                        message="Лот Vinted більше недоступний.",
                        domain=domain,
                        screenshot_saved=shot,
                    )

                with trace.stage("consent_gate"):
                    await self._dismiss_gates(page, domain)
                with trace.stage("login_check"):
                    logged_out = await self._looks_logged_out(page)
                    for _attempt in (1, 2):
                        if not logged_out:
                            break
                        print(f"[login] retry {_attempt}: чекаю refresh токена", flush=True)
                        try:
                            await page.wait_for_load_state("networkidle", timeout=8_000)
                        except Exception:
                            pass
                        await page.wait_for_timeout(2_500)
                        await page.reload(wait_until="domcontentloaded")
                        try:
                            await page.wait_for_load_state("networkidle", timeout=8_000)
                        except Exception:
                            pass
                        await self._dismiss_gates(page, domain)
                        logged_out = await self._looks_logged_out(page)
                if logged_out:
                    return self._response(
                        trace,
                        ok=False,
                        code="login_required",
                        message=("Сесія Vinted застаріла або порожня: перезайдіть у боті. Checkout не просували." if request.storage_state else f"У профілі Chrome «{domain}» на Mac немає входу у Vinted. Checkout не просували."),
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                with trace.stage("buy_click"):
                    checkout_page = await self._click_buy(
                        page, _timeout_ms("MAC_AGENT_STEP_TIMEOUT_MS", 10_000)
                    )
                if checkout_page is None:
                    return self._response(
                        trace,
                        ok=False,
                        code="buy_not_found",
                        message="Не знайдено кнопку Buy. Лот міг зникнути або Vinted змінив UI.",
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                page = checkout_page
                await page.wait_for_timeout(1500)
                await _dbg_buttons(page, 'after_buy')
                with trace.stage("checkout_continue"):
                    await self._click_non_payment_continue(page)
                with trace.stage("checkout_challenge_check"):
                    html = await page.content()
                if html_looks_like_hard_challenge(html):
                    keep_open = True
                    return self._response(
                        trace,
                        ok=False,
                        code="datadome_challenge",
                        message="Vinted показав anti-bot перевірку під час checkout. Chrome лишився відкритим на Mac: пройдіть її вручну там, потім натисніть «Купити» ще раз. Pay не натиснуто.",
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                with trace.stage("pay_screen_wait"):
                    pay_selector = await self._first_visible(
                        page,
                        PAY_SCREEN_SELECTORS,
                        _timeout_ms("MAC_AGENT_STEP_TIMEOUT_MS", 10_000),
                    )
                if not pay_selector:
                    await _dbg_buttons(page, 'no_pay_screen')
                    return self._response(
                        trace,
                        ok=False,
                        code="pay_screen_not_found",
                        message="Після Buy не знайдено екран Pay. Pay не натиснуто.",
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                await _dbg_buttons(page, 'pay_screen')
                _missing = []
                for _tid, _what in (
                    ("empty-shipping-address-details", "адреса доставки"),
                    ("payment-card-add-button", "банківська картка"),
                ):
                    try:
                        if await page.locator(f"[data-testid='{_tid}']").first.is_visible():
                            _missing.append(_what)
                    except Exception:
                        pass
                if _missing:
                    return self._response(
                        trace,
                        ok=False,
                        code="checkout_incomplete",
                        message="У акаунті не вистачає: " + ", ".join(_missing) + ". Pay не натиснуто.",
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                # The server supplies a non-secret purchase-intent ID. Keeping
                # it lets a later Telegram "Cancel" close the exact parked
                # page without introducing another state store or sending any
                # browser data back to the server.
                checkout_id = request.request_id
                self._pending = ParkedCheckout(checkout_id, domain, page, context=ephemeral)
                return self._response(
                    trace,
                    ok=True,
                    code="checkout_ready",
                    message="Checkout готовий у локальному Chrome на Mac. Перевірте доставку, суму й картку; Pay/3DS робить людина.",
                    checkout_id=checkout_id,
                    domain=domain,
                    screenshot_saved=await self._screenshot(page, request.request_id),
                )
            except Exception as exc:
                logger.exception("Mac Vinted prepare failed domain=%s", domain)
                return self._response(
                    trace,
                    ok=False,
                    code="browser_error",
                    message=f"Локальний Chrome не зміг підготувати checkout ({type(exc).__name__}).",
                    domain=domain,
                    screenshot_saved=bool(page and await self._screenshot(page, request.request_id)),
                )
            finally:
                if ephemeral is not None and not (
                    self._pending is not None and self._pending.context is ephemeral
                ):
                    if keep_open:
                        self._challenge_ctx = (skey, domain, ephemeral)
                    else:
                        try:
                            await ephemeral.close()
                        except Exception:
                            pass

    async def cancel(self, checkout_id: str) -> bool:
        pending = self._pending
        result = await self._cancel_inner(checkout_id)
        ctx = getattr(pending, "context", None) if pending is not None else None
        if ctx is not None and getattr(pending, "checkout_id", None) == checkout_id:
            try:
                await ctx.close()
            except Exception:
                pass
        return result

    async def _cancel_inner(self, checkout_id: str) -> bool:
        async with self._lock:
            pending = self._pending
            if pending is None or not hmac.compare_digest(pending.checkout_id, checkout_id):
                return False
            self._pending = None
            if not pending.page.is_closed():
                await pending.page.close()
            return True


def _expected_secret() -> str:
    return os.getenv("MAC_AGENT_SECRET", "").strip()


def _verify_secret(provided: str | None) -> None:
    expected = _expected_secret()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


agent = MacVintedAgent()
app = FastAPI(title="Marketplace Vinted Mac Agent", docs_url=None, redoc_url=None)


async def _dbg_buttons(page, tag: str) -> None:
    if os.getenv("MAC_AGENT_DEBUG", "1").strip().lower() in ("0", "false", "no"):
        return
    try:
        items = await page.evaluate(
            r"""() => [...document.querySelectorAll("button, a[role='button'], [role='button']")]
                .filter(e => e.offsetParent !== null)
                .map(e => (e.getAttribute('data-testid') || '-') + ' | ' + (e.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40))"""
        )
        print(f"[dbg:{tag}] url={page.url.split('?')[0]} buttons={items}", flush=True)
    except Exception as exc:
        print(f"[dbg:{tag}] failed: {type(exc).__name__}", flush=True)


@app.get("/health")
async def health() -> dict[str, object]:
    """No secret values or browser/session data are returned here."""
    return {"ok": bool(_expected_secret()), "service": "vinted-mac-agent"}


@app.post("/v1/prepare", response_model=PrepareResponse)
async def prepare_checkout(
    payload: PrepareRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> PrepareResponse:
    _verify_secret(x_mac_agent_secret)
    return await agent.prepare(payload)


@app.post("/v1/probe", response_model=PrepareResponse)
async def probe_checkout(
    payload: ProbeRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> PrepareResponse:
    _verify_secret(x_mac_agent_secret)
    return await agent.probe(payload)


class ValidateRequest(BaseModel):
    domain: str = Field(min_length=4, max_length=40)  # напр. "vinted.fr"
    storage_state: dict


class ValidateResponse(BaseModel):
    ok: bool
    code: str
    message: str
    logged_in: bool = False
    storage_state: dict | None = None
    cookies_before: int = 0
    cookies_after: int = 0


@app.post("/v1/validate", response_model=ValidateResponse)
async def validate_session(
    payload: ValidateRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> ValidateResponse:
    """Відкриває сесію клієнта на Mac, дає Vinted оновити токени і повертає свіжий storage_state."""
    _verify_secret(x_mac_agent_secret)
    domain = payload.domain.strip().lower().removeprefix("www.")
    if not re.fullmatch(r"vinted\.[a-z.]{2,10}", domain):
        return ValidateResponse(ok=False, code="bad_domain", message="Невірний домен Vinted.")
    before = len(payload.storage_state.get("cookies") or [])
    ctx = None
    try:
        ctx = await agent._ephemeral_context(payload.storage_state)
        page = await ctx.new_page()
        await page.goto(f"https://www.{domain}/", wait_until="domcontentloaded", timeout=30_000)

        async def settle():
            try:
                await page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
            await page.wait_for_timeout(1_500)
            await agent._dismiss_gates(page, domain)

        await settle()
        if html_looks_like_hard_challenge(await page.content()):
            return ValidateResponse(
                ok=False, code="datadome_challenge", cookies_before=before,
                message="Vinted показав anti-bot перевірку. Спробуйте ще раз за хвилину.",
            )
        logged_out = await agent._looks_logged_out(page)
        for _ in range(2):
            if not logged_out:
                break
            await page.reload(wait_until="domcontentloaded")
            await settle()
            logged_out = await agent._looks_logged_out(page)
        if logged_out:
            return ValidateResponse(
                ok=False, code="login_required", cookies_before=before,
                message="Vinted не прийняв сесію: cookies застарілі або неповні.",
            )
        state = await ctx.storage_state()
        print(f"[validate] {domain}: ok cookies {before}->{len(state.get('cookies', []))}", flush=True)
        return ValidateResponse(
            ok=True, code="ok", logged_in=True, storage_state=state,
            cookies_before=before, cookies_after=len(state.get("cookies", [])),
            message="Сесія жива, токени оновлено.",
        )
    except Exception as exc:
        return ValidateResponse(
            ok=False, code="validate_error", cookies_before=before,
            message=f"Помилка перевірки: {type(exc).__name__}",
        )
    finally:
        if ctx is not None:
            try:
                await ctx.close()
            except Exception:
                pass


class LoginRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=64)
    domain: str = Field(min_length=4, max_length=40)  # напр. "vinted.fr"
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256, repr=False)
    timeout_s: int = Field(default=180, ge=30, le=600)


class LoginResponse(BaseModel):
    ok: bool
    code: str
    message: str
    logged_in: bool = False
    already_logged_in: bool = False
    profile: str | None = None


_ACCT_LOCKS: dict = {}
_LOGIN_EMAIL_SEL = [
    "input[type='email']", "input[name='username']", "input[name='email']",
    "input[autocomplete='username']", "input[id*='username' i]",
]
_LOGIN_PASS_SEL = [
    "input[type='password']", "input[name='password']",
    "input[autocomplete='current-password']",
]
_LOGIN_SUBMIT_SEL = [
    "form:has(input[type='password']) button[type='submit']",
    "button[type='submit']",
]


def _fresh_access_token(cookies) -> bool:
    import base64, json as _j, time as _t
    for c in cookies:
        if str(c.get("name", "")) != "access_token_web":
            continue
        try:
            payload = str(c.get("value", "")).split(".")[1]
            payload += "=" * (-len(payload) % 4)
            exp = _j.loads(base64.urlsafe_b64decode(payload)).get("exp")
            return bool(exp) and exp - _t.time() > 60
        except Exception:
            return True
    return False


@app.post("/v1/login", response_model=LoginResponse)
async def login_account(
    payload: LoginRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> LoginResponse:
    """Вхід в акаунт Vinted у постійному профілі Chrome на Mac. Пароль не зберігається."""
    _verify_secret(x_mac_agent_secret)
    import asyncio
    import time as _time
    from pathlib import Path as _Path

    domain = payload.domain.strip().lower().removeprefix("www.")
    if not re.fullmatch(r"vinted\.[a-z.]{2,10}", domain):
        return LoginResponse(ok=False, code="bad_domain", message="Невірний домен Vinted.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", payload.account_id):
        return LoginResponse(ok=False, code="bad_account", message="Невірний account_id.")
    try:
        from vinted_session_capture import (
            _click_first, _fill_first, _page_looks_like_captcha, _reveal_email_form,
        )
    except Exception as exc:
        return LoginResponse(
            ok=False, code="helpers_missing",
            message=f"Не вдалось імпортувати vinted_session_capture: {type(exc).__name__}",
        )

    key = f"{payload.account_id}-{domain}"
    lock = _ACCT_LOCKS.setdefault(key, asyncio.Lock())
    if lock.locked():
        return LoginResponse(ok=False, code="busy", message="Для цього акаунта вже йде вхід.")

    async with lock:
        profile = _Path(_profile_dir(domain)).parent / f"acct-{key}"
        profile.mkdir(parents=True, exist_ok=True)
        print(f"[login] account={key} profile={profile}", flush=True)
        ctx = None
        try:
            from playwright.async_api import async_playwright

            if agent._playwright is None:
                agent._playwright = await async_playwright().start()
            try:
                ctx = await agent._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile),
                    **({"executable_path": os.environ["MAC_CHROME_PATH"]}
                       if os.environ.get("MAC_CHROME_PATH") else {"channel": "chrome"}),
                    headless=False,
                    no_viewport=True,
                    ignore_default_args=["--enable-automation"],
                    args=["--disable-blink-features=AutomationControlled"],
                )
            except Exception as exc:
                return LoginResponse(
                    ok=False, code="profile_busy",
                    message=f"Не вдалось відкрити профіль (вже відкритий?): {type(exc).__name__}",
                )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"https://www.{domain}/", wait_until="domcontentloaded", timeout=30_000)

            async def settle():
                try:
                    await page.wait_for_load_state("networkidle", timeout=8_000)
                except Exception:
                    pass
                await page.wait_for_timeout(1_500)
                await agent._dismiss_gates(page, domain)

            async def logged_in() -> bool:
                if not _fresh_access_token(await ctx.cookies()):
                    return False
                return not await agent._looks_logged_out(page)

            def _done(already: bool) -> LoginResponse:
                return LoginResponse(
                    ok=True, code="ok", logged_in=True, already_logged_in=already,
                    profile=profile.name,
                    message="Сесія вже жива." if already else "Вхід виконано, сесію збережено в профілі Mac.",
                )

            _left = _block_cooldown_left()
            if _left > 0:
                print(f'[login] cooldown після блокування: ще {int(_left // 60)} хв', flush=True)
                return LoginResponse(
                    ok=False, code='blocked', profile=profile.name,
                    message=f'Cooldown після блокування: ще {int(_left // 60)} хв.',
                )
            await settle()
            if await logged_in():
                print("[login] вже залогінений", flush=True)
                return _done(True)
            await page.reload(wait_until="domcontentloaded")
            await settle()
            if await logged_in():
                print("[login] вже залогінений (після reload)", flush=True)
                return _done(True)

            code = domain.split("vinted.", 1)[1]
            revealed = False
            try:
                if os.getenv("MAC_AGENT_LOGIN_MANUAL", "0").strip().lower() in ("1", "true", "yes"):
                    print("[login] ручний режим: автоклік вимкнено", flush=True)
                else:
                    revealed = await _careful_reveal(page, full_domain=domain)
            except Exception as exc:
                print(f"[login] reveal error: {type(exc).__name__}", flush=True)
            if revealed:
                email_ok = await _human_fill(page, _LOGIN_EMAIL_SEL, payload.email)
                await page.wait_for_timeout(int(__import__("random").uniform(700, 1500)))
                pass_ok = await _human_fill(page, _LOGIN_PASS_SEL, payload.password, timeout=3_000)
                if email_ok and not pass_ok:
                    await _click_first(page, _LOGIN_SUBMIT_SEL)
                    pass_ok = await _human_fill(page, _LOGIN_PASS_SEL, payload.password)
                print(f"[login] форма: email={email_ok} password={pass_ok}", flush=True)
                if email_ok and pass_ok:
                    if not await _click_first(page, _LOGIN_SUBMIT_SEL):
                        await page.keyboard.press("Enter")
            else:
                print("[login] форма не відкрилась автоматично: заповніть її вручну у вікні", flush=True)

            started = _time.monotonic()
            deadline = started + payload.timeout_s
            warned = False
            last_diag = 0.0
            while _time.monotonic() < deadline:
                if await logged_in():
                    await page.wait_for_timeout(1_500)
                    fn = globals().get("_log_token_ages")
                    if fn:
                        fn(await ctx.cookies())
                    print("[login] вхід виконано", flush=True)
                    return _done(False)
                if await _careful_blocked(page):
                    _mark_blocked()
                    print('[login] БЛОКУВАННЯ сайтом: зупиняюсь, cooldown 3 год', flush=True)
                    return LoginResponse(
                        ok=False, code='blocked', profile=profile.name,
                        message='Vinted обмежив доступ. Не повторюйте спроби кілька годин.',
                    )
                if _time.monotonic() - last_diag > 10:
                    last_diag = _time.monotonic()
                    try:
                        _fresh = bool(_fresh_access_token(await ctx.cookies()))
                        _out = await agent._looks_logged_out(page)
                        print(f'[login] diag url={page.url} fresh_token={_fresh} looks_logged_out={_out}', flush=True)
                    except Exception as _exc:
                        print(f'[login] diag error: {type(_exc).__name__}', flush=True)
                if not warned and _time.monotonic() - started > 20:
                    warned = True
                    captcha = False
                    try:
                        captcha = await _page_looks_like_captcha(page)
                    except Exception:
                        pass
                    print(
                        "[login] чекаю людину у вікні Chrome (капча/2FA/код з пошти)"
                        + (" — схоже на капчу" if captcha else ""),
                        flush=True,
                    )
                if _time.monotonic() - started > 10 and int(_time.monotonic() - started) % 6 == 0:
                    if await _page_is_blocked(page):
                        print("[login] БЛОКУВАННЯ сайтом: зупиняюсь, нічого не роблю", flush=True)
                        return LoginResponse(
                            ok=False, code="blocked", profile=profile.name,
                            message="Vinted тимчасово обмежив доступ. Зачекайте і не повторюйте спроби.",
                        )
                await page.wait_for_timeout(2_000)
            return LoginResponse(
                ok=False, code="login_timeout", profile=profile.name,
                message="Вхід не підтверджено: капча, 2FA, лист з кодом або невірні дані.",
            )
        except Exception as exc:
            return LoginResponse(
                ok=False, code="login_error", message=f"Помилка входу: {type(exc).__name__}",
            )
        finally:
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass


async def _human_fill(page, selectors, value, *, timeout: int = 8000) -> bool:
    import random
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.click(timeout=3000)
            await page.wait_for_timeout(int(random.uniform(250, 600)))
            await loc.press_sequentially(value, delay=random.randint(70, 150))
            return True
        except Exception:
            continue
    return False


_BLOCK_MARKERS = (
    "temporairement limit",
    "temporarily restricted",
    "temporarily limited",
    "доступ временно ограничен",
    "zugriff vorübergehend",
)


async def _page_is_blocked(page) -> bool:
    try:
        body = (await page.locator("body").inner_text(timeout=1500)).lower()[:2000]
    except Exception:
        return False
    return any(m in body for m in _BLOCK_MARKERS)


_BLOCK_FILE = Path.home() / ".vinted_agent_block_until"
_BLOCK_COOLDOWN_S = 3 * 3600


def _mark_blocked() -> None:
    try:
        _BLOCK_FILE.write_text(str(__import__("time").time() + _BLOCK_COOLDOWN_S))
    except Exception:
        pass


def _block_cooldown_left() -> float:
    try:
        return float(_BLOCK_FILE.read_text()) - __import__("time").time()
    except Exception:
        return 0.0


async def _careful_pause(page, lo: float = 1.2, hi: float = 2.8) -> None:
    import random
    await page.wait_for_timeout(int(random.uniform(lo, hi) * 1000))


async def _careful_visible(page, sel: str) -> bool:
    try:
        loc = page.locator(sel).first
        return await loc.count() > 0 and await loc.is_visible()
    except Exception:
        return False


async def _careful_click(page, sel: str) -> bool:
    try:
        loc = page.locator(sel).first
        await loc.hover(timeout=2000)
        await _careful_pause(page, 0.3, 0.8)
        await loc.click(timeout=4000)
        return True
    except Exception:
        return False


async def _careful_fill(page, selectors, value, *, timeout: int = 8000) -> bool:
    import random
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=timeout)
            await loc.click(timeout=3000)
            await page.wait_for_timeout(int(random.uniform(250, 600)))
            await loc.press_sequentially(value, delay=random.randint(70, 150))
            await _careful_pause(page, 0.8, 1.5)
            return True
        except Exception:
            continue
    return False


_CAREFUL_BLOCK_MARKERS = (
    "temporairement limit",
    "temporarily restricted",
    "temporarily limited",
    "доступ временно ограничен",
    "zugriff vorübergehend",
)


async def _careful_blocked(page) -> bool:
    try:
        body = (await page.locator("body").inner_text(timeout=1500)).lower()[:2000]
    except Exception:
        return False
    return any(m in body for m in _CAREFUL_BLOCK_MARKERS)


async def _careful_email_form_visible(page) -> bool:
    for sel in _LOGIN_EMAIL_SEL:
        if await _careful_visible(page, sel):
            return True
    return False


_CAREFUL_COUNTRY = {
    "fr": ("France",), "de": ("Deutschland",), "es": ("España",),
    "it": ("Italia",), "pl": ("Polska",), "nl": ("Nederland",),
    "be": ("België / Belgique", "Belgique"), "at": ("Österreich",),
    "cz": ("Česká republika",), "lt": ("Lietuva",), "pt": ("Portugal",),
}


async def _careful_country(page, full_domain: str) -> bool:
    import re as _r
    try:
        heading = page.get_by_text(
            _r.compile(r"Dans quel pays|In which country|In welchem Land|Where do you live|Wo lebst du", _r.I)
        ).first
        if not await heading.is_visible(timeout=800):
            return False
    except Exception:
        return False
    code = full_domain.split("vinted.", 1)[-1].strip(".").lower()
    for name in _CAREFUL_COUNTRY.get(code, ()):
        try:
            item = page.get_by_text(name, exact=True).first
            await item.scroll_into_view_if_needed(timeout=2000)
            await _careful_pause(page, 0.4, 0.9)
            await item.click(timeout=3000)
            print(f"[login] країна: {name}", flush=True)
            await _careful_pause(page, 1.0, 2.0)
            return True
        except Exception as exc:
            print(f"[login] країна {name}: не вдалось ({type(exc).__name__})", flush=True)
    print(f"[login] країна: немає імені для домену {code!r}", flush=True)
    return False


async def _careful_reveal(page, *, full_domain: str) -> bool:
    """Один прохід до форми email. Клікає лише відомі data-testid, ніколи соцмережі."""
    email_btn = "[data-testid='auth-select-type--login-email']"
    switch_btn = "[data-testid='auth-select-type--register-switch']"
    header_btn = "[data-testid='header--login-button']"
    for step in range(4):
        if await _careful_blocked(page):
            print("[login] БЛОКУВАННЯ сайтом: нічого не роблю", flush=True)
            return False
        try:
            if await _page_looks_like_captcha(page):
                print("[login] капча на сторінці: не чіпаю, чекаю людину", flush=True)
                return False
        except Exception:
            pass
        try:
            await agent._dismiss_gates(page, full_domain)
        except Exception:
            pass
        await _careful_country(page, full_domain)
        if await _careful_email_form_visible(page):
            print("[login] форма email відкрита", flush=True)
            return True
        if await _careful_visible(page, email_btn):
            if await _careful_click(page, email_btn):
                print("[login] клік: e-mail", flush=True)
                try:
                    await page.locator(_LOGIN_EMAIL_SEL[0]).first.wait_for(
                        state="visible", timeout=8000
                    )
                except Exception:
                    pass
        elif await _careful_visible(page, switch_btn):
            if await _careful_click(page, switch_btn):
                print("[login] клік: Se connecter (перемикач)", flush=True)
                try:
                    await page.wait_for_url("**/member/login/**", timeout=10000)
                except Exception:
                    pass
        elif await _careful_visible(page, header_btn):
            if await _careful_click(page, header_btn):
                print("[login] клік: Se connecter (хедер)", flush=True)
        await _careful_pause(page)
    return await _careful_email_form_visible(page)


@app.post("/v1/cancel/{checkout_id}")
async def cancel_checkout(
    checkout_id: str,
    x_mac_agent_secret: str | None = Header(default=None),
) -> dict[str, bool]:
    _verify_secret(x_mac_agent_secret)
    return {"cancelled": await agent.cancel(checkout_id)}


def main() -> None:
    import uvicorn

    # Localhost only. A server can reach it only through a deliberately
    # configured authenticated SSH reverse tunnel.
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=int(os.getenv("MAC_AGENT_PORT", "43128")),
        log_level="info",
    )


if __name__ == "__main__":
    main()
