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
                viewport={"width": 1440, "height": 1000},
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
            storage_state=storage_state, viewport={"width": 1440, "height": 1000}
        )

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
            return await page.locator("header").get_by_text(pattern).first.is_visible(timeout=1_500)
        except Exception:
            return False

    async def _click_buy(self, page, timeout_ms: int):
        try:
            from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        except ImportError:
            PlaywrightTimeoutError = TimeoutError
        for selector in BUY_BUTTON_SELECTORS:
            try:
                locator = page.locator(selector).first
                await locator.wait_for(state="visible", timeout=timeout_ms)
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
                if any(word in text for word in ("pay", "zahl", "payer", "оплат")):
                    continue
                await button.click(timeout=2_000)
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
            try:
                with trace.stage("browser_context"):
                    if request.storage_state:
                        ephemeral = await self._ephemeral_context(request.storage_state)
                        context = ephemeral
                        page = await context.new_page()
                    else:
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
                if html_looks_like_hard_challenge(html) or status == 403:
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
                with trace.stage("checkout_continue"):
                    await self._click_non_payment_continue(page)
                with trace.stage("checkout_challenge_check"):
                    html = await page.content()
                if html_looks_like_hard_challenge(html):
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
                    return self._response(
                        trace,
                        ok=False,
                        code="pay_screen_not_found",
                        message="Після Buy не знайдено екран Pay. Pay не натиснуто.",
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
