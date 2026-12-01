"""Local Mac agent for preparing a Vinted checkout in visible Chrome.

The agent binds only to localhost.  It never accepts or exports cookies,
passwords or card data.  A server may ask it to prepare an item.  Pressing Pay
through POST /v1/pay is OFF unless MAC_AGENT_ALLOW_PAY=1, and even then it only
reports "would_click" unless MAC_AGENT_PAY_DRY=0 is set explicitly.  3DS and the
first real payment stay with a human in the visible Chrome window.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import random
import re
import shutil
import time
from contextlib import asynccontextmanager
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


def _supported_host(item_url: str) -> str | None:
    """Canonical Vinted host (e.g. ``vinted.fr``) for an HTTPS item URL, else None."""
    try:
        parsed = urlparse(item_url)
    except Exception:
        return None
    if parsed.scheme != "https" or not parsed.path.startswith("/items/"):
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return host if host in SUPPORTED_HOSTS else None


def domain_from_item_url(item_url: str) -> str | None:
    """Return the supported Vinted domain code only for an HTTPS item URL."""
    host = _supported_host(item_url)
    return SUPPORTED_HOSTS[host] if host else None


def host_from_item_url(item_url: str) -> str | None:
    """Return ``vinted.<tld>`` (the contract's ``domain``) for an HTTPS item URL."""
    return _supported_host(item_url)


_ACCOUNT_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,40}")
_VINTED_DOMAIN_RE = re.compile(r"vinted\.[a-z.]{2,10}")


def valid_account_id(value: object) -> bool:
    return isinstance(value, str) and _ACCOUNT_ID_RE.fullmatch(value) is not None


def normalize_domain(value: object) -> str | None:
    """``www.Vinted.fr`` -> ``vinted.fr``; None if it is not a ``vinted.<tld>`` host."""
    if not isinstance(value, str):
        return None
    host = value.strip().lower().removeprefix("www.")
    return host if _VINTED_DOMAIN_RE.fullmatch(host) else None


def normalize_any_domain(value: object) -> str | None:
    from checkout.ebay_selectors import normalize_ebay_host

    return normalize_domain(value) or normalize_ebay_host(value)


def profile_key(account_id: str, domain: str) -> str:
    """Stable in-memory key / profile suffix: ``<account_id>-<domain>``."""
    if not valid_account_id(account_id):
        raise ValueError("invalid account_id")
    if normalize_any_domain(domain) != domain:
        raise ValueError("invalid domain")
    return f"{account_id}-{domain}"


def profile_name(account_id: str, domain: str) -> str:
    return f"acct-{profile_key(account_id, domain)}"


def _profiles_root() -> Path:
    configured = os.getenv("MAC_VINTED_PROFILE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        return Path.cwd() / "data" / "vinted_agent_profiles"
    return Path.home() / "Library" / "Application Support" / "marketplace-vinted"


def _profile_for(account_id: str, domain: str) -> Path:
    """The one place that maps (account_id, domain) to a Chrome profile directory."""
    return _profiles_root() / profile_name(account_id, domain)


def _check_target(account_id: object, domain: object, host: str) -> tuple[str, str] | None:
    """Validate account_id and the optional request domain against the item host."""
    if not valid_account_id(account_id):
        return "bad_account", "Невірний account_id."
    if domain:
        normalized = normalize_domain(domain)
        if normalized is None:
            return "bad_domain", "Невірний домен Vinted."
        if normalized != host:
            return "invalid_item_url", "Домен акаунта не збігається з посиланням на лот."
    return None


def _gate_code(domain: str) -> str:
    """``vinted.fr`` / ``fr`` / ``www.vinted.co.uk`` -> the key used by COUNTRY_NAMES."""
    host = (domain or "").strip().lower().removeprefix("www.")
    return SUPPORTED_HOSTS.get(host) or host.removeprefix("vinted.")


def _human_pause_ms(lo: int = 150, hi: int = 350) -> int:
    return random.randint(lo, hi)


def _chrome_launch_kwargs() -> dict:
    chrome = os.environ.get("MAC_CHROME_PATH", "").strip()
    if chrome:
        return {"executable_path": chrome}
    channel = os.environ.get("MAC_AGENT_BROWSER_CHANNEL", "").strip()
    if channel:
        return {"channel": channel}
    if os.name == "nt":
        return {}
    return {"channel": "chrome"}


def _resolve_agent_proxy_url() -> str | None:
    """Resolve proxy for the local browser agent.

    Priority:
      1. ``MAC_AGENT_PROXY`` env (``none`` / ``direct`` disables proxy).
      2. ``MAC_AGENT_PROXY_INDEX`` (default ``1``, i.e. 2nd proxy) in ``vinted_proxy_pool``.
    """
    from vinted_proxy_pool import load_proxy_urls, parse_proxy_line

    raw = os.getenv("MAC_AGENT_PROXY", "").strip()
    if raw:
        if raw.lower() in {"none", "direct", "off", "0"}:
            return None
        return parse_proxy_line(raw) or raw

    proxies = load_proxy_urls()
    if not proxies:
        return None
    try:
        idx = int(os.getenv("MAC_AGENT_PROXY_INDEX", "1").strip() or "1")
    except ValueError:
        idx = 1
    if 0 <= idx < len(proxies):
        return proxies[idx]
    return proxies[-1]


def _playwright_proxy_kwargs() -> dict:
    proxy_url = _resolve_agent_proxy_url()
    if not proxy_url:
        return {}
    parsed = urlparse(proxy_url)
    if not parsed.hostname or not parsed.port:
        return {"proxy": {"server": proxy_url}}
    scheme = parsed.scheme or "http"
    cfg: dict[str, str] = {"server": f"{scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return {"proxy": cfg}


def _safe_proxy_label(proxy_url: str | None) -> str:
    if not proxy_url:
        return "direct (no proxy)"
    parsed = urlparse(proxy_url)
    if parsed.hostname and parsed.port:
        return f"{parsed.scheme or 'http'}://{parsed.hostname}:{parsed.port}"
    return "<configured>"


def _shots_dir() -> Path:
    configured = os.getenv("MAC_VINTED_SHOTS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        return Path.cwd() / "logs" / "vinted_agent_shots"
    return Path.home() / "Library" / "Logs" / "marketplace-vinted" / "shots"


def _timings_path() -> Path:
    configured = os.getenv("MAC_VINTED_TIMINGS_PATH", "").strip()
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        return Path.cwd() / "logs" / "checkout-timings.jsonl"
    return Path.home() / "Library" / "Logs" / "marketplace-vinted" / "checkout-timings.jsonl"


def _timeout_ms(name: str, default: int) -> int:
    try:
        return max(1_000, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default))))
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _park_ttl_s() -> float:
    return _env_float("MAC_AGENT_PARK_TTL_S", 600.0, 0.05)


def _lock_wait_s() -> float:
    return _env_float("MAC_AGENT_LOCK_WAIT_S", 60.0, 0.0)


def _storage_state_allowed() -> bool:
    return os.getenv("MAC_AGENT_ALLOW_STORAGE_STATE", "0").strip().lower() in ("1", "true", "yes")


@dataclass
class ParkedCheckout:
    checkout_id: str
    domain: str
    page: object
    context: object = None
    account_id: str = ""


class PrepareRequest(BaseModel):
    request_id: str = Field(min_length=8, max_length=128)
    item_url: str = Field(min_length=20, max_length=1_500)
    account_id: str = Field(min_length=1, max_length=40)
    domain: str | None = Field(default=None, max_length=40)  # напр. "vinted.fr"
    # Empty leaves Vinted's current choice intact. ``home`` requires a
    # positively verified home-delivery selection; it never falls back to a
    # nearby pickup point.
    delivery: str | None = Field(default=None, max_length=16)
    # Ignored unless MAC_AGENT_ALLOW_STORAGE_STATE=1: sessions live in the Mac profiles.
    storage_state: dict | None = None


class ProbeRequest(BaseModel):
    """Read-only browser diagnostic: navigation only, never clicks Buy."""

    request_id: str = Field(min_length=8, max_length=128)
    item_url: str = Field(min_length=20, max_length=1_500)
    # Optional so the existing server probe call keeps working; defaults to
    # MAC_AGENT_PROBE_ACCOUNT (test1).
    account_id: str | None = Field(default=None, max_length=40)
    domain: str | None = Field(default=None, max_length=40)


class CheckoutSummary(BaseModel):
    """What /checkout shows. None means "not read", never a guess."""

    total_cents: int | None = None
    currency: str | None = None
    shipping_cents: int | None = None
    address_present: bool | None = None
    card_present: bool | None = None
    card_last4: str | None = None
    # The selected delivery option only (e.g. home / pickup point). Never an
    # address or recipient name: checkout results can be posted in a channel.
    delivery_label: str | None = None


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
    summary: CheckoutSummary | None = None
    # Only a capability bit: no card, checkout or session data leaves the Mac.
    # The server still requires a separate owner confirmation before /v1/pay.
    pay_armed: bool = False


class ProfileDeleteRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)
    domain: str = Field(min_length=4, max_length=40)


class ProfileDeleteResponse(BaseModel):
    ok: bool
    code: str
    message: str
    deleted: bool = False


class PayRequest(BaseModel):
    expected_total_cents: int = Field(gt=0, le=10_000_000)
    currency: str = Field(min_length=3, max_length=3)


class PayResponse(BaseModel):
    ok: bool
    code: str
    message: str
    checkout_id: str | None = None
    total_cents: int | None = None
    currency: str | None = None
    url_path: str | None = None  # path only, never the query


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


class ProfileLaunchError(RuntimeError):
    """Persistent Chrome profile could not be opened (e.g. already open elsewhere)."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass
class _Slot:
    """A Chrome context deliberately left open for a human.

    ``parked``: a checkout that reached the pay screen.
    ``held``: a DataDome challenge or expired-session window the human is
    resolving.  It is always the same persistent account profile.
    """

    key: str
    context: object
    kind: str
    checkout: ParkedCheckout | None = None
    closed: bool = False


class ProfileLease:
    """Per-account lock + one "active Chrome" permit, released together."""

    def __init__(self, agent: "MacVintedAgent", key: str, lock: asyncio.Lock) -> None:
        self._agent = agent
        self.key = key
        self._lock = lock
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._agent._active.release()
        self._lock.release()

    async def __aenter__(self) -> "ProfileLease":
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.release()


class MacVintedAgent:
    """One visible persistent Chrome profile per (account_id, Vinted domain).

    Concurrency model:
      * one request at a time per profile; a second one waits up to
        MAC_AGENT_LOCK_WAIT_S (60 s) and then gets ``profile_busy``;
      * at most MAC_AGENT_MAX_ACTIVE (1) automated operations run at once, so
        the Mac never drives several Chrome windows simultaneously;
      * a checkout parked for the human keeps its own window open (up to
        MAC_AGENT_MAX_PARKED, 5) and is closed after MAC_AGENT_PARK_TTL_S.
    """

    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self._challenge_ctx = None
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._active = asyncio.Semaphore(_env_int("MAC_AGENT_MAX_ACTIVE", 1, 1))
        self._slots: dict[str, _Slot] = {}
        self._ttl_tasks: dict[str, asyncio.Task] = {}
        self._paid: dict[str, float] = {}  # checkout_id -> time of the one Pay click

    # ---- leases -------------------------------------------------------

    async def acquire_profile(self, account_id: str, domain: str) -> ProfileLease | None:
        """Lock one profile and take an active-Chrome permit; None if busy for too long."""
        key = profile_key(account_id, domain)
        wait = _lock_wait_s()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        lock = self._account_locks.setdefault(key, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=wait)
        except TimeoutError:
            return None
        try:
            await asyncio.wait_for(self._active.acquire(), timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            lock.release()
            return None
        except BaseException:
            lock.release()
            raise
        return ProfileLease(self, key, lock)

    # ---- Chrome profiles ----------------------------------------------

    async def _pw(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed on this Mac.") from exc
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        return self._playwright

    async def _launch_profile(self, account_id: str, domain: str):
        profile = _profile_for(account_id, domain)
        profile.mkdir(parents=True, exist_ok=True)
        key = profile_key(account_id, domain)
        pw = await self._pw()
        try:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                **_chrome_launch_kwargs(),
                **_playwright_proxy_kwargs(),
                headless=False,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception as exc:
            raise ProfileLaunchError(type(exc).__name__) from exc
        context.on("close", lambda *_: self._mark_closed(key, context))
        return context

    def _mark_closed(self, key: str, context: object) -> None:
        slot = self._slots.get(key)
        if slot is not None and slot.context is context:
            slot.closed = True

    async def _profile_context(self, key: str, account_id: str, domain: str):
        """Persistent context for the profile.

        Reuses a window left open for a DataDome challenge or a manual session
        repair; anything else that still holds the profile (an old parked
        checkout) is closed first, so a new request for the same account
        replaces it.
        """
        slot = self._slots.pop(key, None)
        self._cancel_ttl(key)
        if slot is not None:
            if slot.kind == "held" and self._slot_alive(slot):
                return slot.context
            await self._close_ctx(slot.context)
        return await self._launch_profile(account_id, domain)

    async def _close_ctx(self, context) -> None:
        if context is None:
            return
        try:
            await context.close()
        except Exception:
            pass

    # ---- parked / held windows ----------------------------------------

    def _slot_alive(self, slot: _Slot) -> bool:
        if slot.closed:
            return False
        if slot.checkout is not None:
            try:
                return not slot.checkout.page.is_closed()
            except Exception:
                return False
        return True

    def has_parked(self, key: str) -> bool:
        slot = self._slots.get(key)
        return bool(slot is not None and slot.kind == "parked" and self._slot_alive(slot))

    def _slot_available(self, key: str) -> bool:
        if key in self._slots:
            return True  # it will be reused or replaced, not added
        alive = sum(1 for slot in self._slots.values() if self._slot_alive(slot))
        return alive < _env_int("MAC_AGENT_MAX_PARKED", 5, 1)

    def _park(self, key: str, parked: ParkedCheckout) -> None:
        self._slots[key] = _Slot(key, parked.context, "parked", parked)
        self._arm_ttl(key)

    def _hold(self, key: str, context: object) -> None:
        self._slots[key] = _Slot(key, context, "held")
        self._arm_ttl(key)

    async def _drop_slot(self, key: str) -> bool:
        """Close whatever a profile keeps open. True if a parked checkout was closed."""
        slot = self._slots.pop(key, None)
        self._cancel_ttl(key)
        if slot is None:
            return False
        if slot.checkout is not None:
            try:
                if not slot.checkout.page.is_closed():
                    await slot.checkout.page.close()
            except Exception:
                pass
        await self._close_ctx(slot.context)
        return slot.kind == "parked"

    def _arm_ttl(self, key: str) -> None:
        self._cancel_ttl(key)
        self._ttl_tasks[key] = asyncio.get_running_loop().create_task(
            self._expire_after(key, _park_ttl_s())
        )

    def _cancel_ttl(self, key: str) -> None:
        task = self._ttl_tasks.pop(key, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _expire_after(self, key: str, ttl: float) -> None:
        try:
            await asyncio.sleep(ttl)
            lock = self._account_locks.setdefault(key, asyncio.Lock())
            async with lock:
                # A newer request may have replaced or closed the slot meanwhile.
                if self._ttl_tasks.get(key) is not asyncio.current_task():
                    return
                await self._drop_slot(key)
            print("[park] TTL минув: вікно Chrome закрито", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[park] TTL cleanup error: {type(exc).__name__}", flush=True)

    def _busy_response(self, trace: CheckoutTrace, domain: str | None = None, message: str = "") -> "PrepareResponse":
        return self._response(
            trace,
            ok=False,
            code="profile_busy",
            message=message
            or "Профіль цього акаунта на Mac зайнятий іншою операцією. Повторіть за хвилину.",
            domain=domain,
        )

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

    async def _wait_for_pay_screen(self, page, timeout_ms: int) -> str | None:
        """Wait for checkout hydration without splitting the timeout per selector.

        Vinted can render the order-summary button just after the route changes.
        Giving every selector only a fraction of a 10 s budget produced a false
        ``pay_screen_not_found`` even though the later debug dump saw the button.
        """
        deadline = time.monotonic() + max(1_000, timeout_ms) / 1_000
        while time.monotonic() < deadline:
            for selector in PAY_SCREEN_SELECTORS:
                try:
                    if await page.locator(selector).first.is_visible(timeout=350):
                        return selector
                except Exception:
                    continue
            await page.wait_for_timeout(300)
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
                        await page.wait_for_timeout(_human_pause_ms())
                        await button.click(timeout=2_000)
                        handled = True
                        break
                except Exception:
                    continue
            try:
                heading = page.get_by_text(country_heading).first
                if await heading.is_visible(timeout=800):
                    clicked = False
                    for name in self.COUNTRY_NAMES.get(_gate_code(domain), ()):
                        try:
                            item = page.get_by_text(name, exact=True).first
                            if await item.is_visible(timeout=800):
                                await page.wait_for_timeout(_human_pause_ms())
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
        kwargs.setdefault("pay_armed", _pay_allowed() and not _pay_dry())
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
        host = host_from_item_url(request.item_url)
        if not domain or not host:
            return self._response(
                trace,
                ok=False,
                code="invalid_item_url",
                message="Потрібен HTTPS URL лота на підтримуваному Vinted-домені.",
            )
        account_id = (request.account_id or os.getenv("MAC_AGENT_PROBE_ACCOUNT", "test1")).strip()
        bad = _check_target(account_id, request.domain, host)
        if bad is not None:
            return self._response(trace, ok=False, code=bad[0], message=bad[1], domain=domain)

        lease = await self.acquire_profile(account_id, host)
        if lease is None:
            return self._busy_response(trace, domain)
        key = profile_key(account_id, host)
        async with lease:
            if self.has_parked(key):
                return self._response(
                    trace,
                    ok=False,
                    code="checkout_busy",
                    message="На Mac вже відкритий checkout; probe не торкався браузера.",
                    checkout_id=self._slots[key].checkout.checkout_id,
                    domain=domain,
                )
            page = None
            context = None
            try:
                with trace.stage("browser_context"):
                    context = await self._profile_context(key, account_id, host)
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
                await self._close_ctx(context)

    async def prepare(self, request: PrepareRequest) -> PrepareResponse:
        trace = CheckoutTrace(request.request_id, kind="prepare")
        domain = domain_from_item_url(request.item_url)
        host = host_from_item_url(request.item_url)
        if not domain or not host:
            return self._response(
                trace,
                ok=False,
                code="invalid_item_url",
                message="Потрібен HTTPS URL лота на підтримуваному Vinted-домені.",
            )
        bad = _check_target(request.account_id, request.domain, host)
        if bad is not None:
            return self._response(trace, ok=False, code=bad[0], message=bad[1], domain=domain)
        use_state = bool(request.storage_state) and _storage_state_allowed()
        if request.storage_state and not use_state:
            print("[prepare] storage_state проігноровано: сесія береться з профілю Mac", flush=True)

        lease = await self.acquire_profile(request.account_id, host)
        if lease is None:
            return self._busy_response(trace, domain)
        key = profile_key(request.account_id, host)
        async with lease:
            if not self._slot_available(key):
                return self._busy_response(
                    trace,
                    domain,
                    "На Mac уже відкрито максимум checkout-вікон. Завершіть або скасуйте один із них.",
                )
            page = None
            ctx = None
            ephemeral = None
            keep_open = False
            parked = False
            skey = None
            try:
                with trace.stage("browser_context"):
                    if use_state and os.getenv("MAC_AGENT_FORCE_PROFILE", "0") != "1":
                        await self._drop_slot(key)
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
                        ctx = await self._profile_context(key, request.account_id, host)
                        context = ctx
                        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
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
                blocked = await self._blocked_response(trace, page, request, domain)
                if blocked is not None:
                    return blocked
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
                    # Keep the exact persistent profile open.  An operator can
                    # sign in there (for example via a browser password
                    # manager) and then run a session check, without creating
                    # a new profile or asking the client to re-send cookies.
                    keep_open = True
                    return self._response(
                        trace,
                        ok=False,
                        code="login_required",
                        message=(
                            "У локальному Chrome потрібен вхід у Vinted. "
                            "Вікно лишено відкритим для ручного входу у той самий профіль."
                        ),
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
                    # Do not throw away a persistent profile merely because
                    # Vinted invalidated its web session.  It may still have a
                    # browser password manager or a human can repair it on the
                    # Mac; a later /session/check will reconcile server state.
                    keep_open = True
                    return self._response(
                        trace,
                        ok=False,
                        code="login_required",
                        message=(
                            "Сесія Vinted застаріла або порожня. Chrome лишено відкритим "
                            "у профілі цього акаунта для ручного входу; checkout не просували."
                        ),
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                await _step_pause(page)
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
                after_buy_ms = _env_int("MAC_AGENT_AFTER_BUY_MS", 300, 0)
                if after_buy_ms:
                    await page.wait_for_timeout(after_buy_ms)
                await _dbg_buttons(page, 'after_buy')
                blocked = await self._blocked_response(trace, page, request, domain)
                if blocked is not None:
                    return blocked
                await _step_pause(page)
                with trace.stage("checkout_continue"):
                    await self._click_non_payment_continue(page)
                await _step_pause(page)
                with trace.stage("checkout_challenge_check"):
                    html = await page.content()
                # DataDome's iframe/script can remain in checkout HTML after a
                # successful challenge.  A visible Vinted Pay control on the
                # real /checkout page is stronger evidence than that broad
                # HTML marker.  We still stop for a challenge when no usable
                # checkout is visible, and Pay performs its own checks later.
                pay_selector = None
                if html_looks_like_hard_challenge(html):
                    pay_selector = await self._wait_for_pay_screen(page, 2_000)
                    if pay_selector:
                        print(
                            "[challenge] hard marker present but visible checkout Pay; continuing safely",
                            flush=True,
                        )
                if html_looks_like_hard_challenge(html) and not pay_selector:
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
                    pay_selector = pay_selector or await self._wait_for_pay_screen(
                        page, _timeout_ms("MAC_AGENT_PAY_SCREEN_TIMEOUT_MS", 30_000)
                    )
                if not pay_selector:
                    await _dbg_buttons(page, 'no_pay_screen')
                    blocked = await self._blocked_response(trace, page, request, domain)
                    if blocked is not None:
                        return blocked
                    return self._response(
                        trace,
                        ok=False,
                        code="pay_screen_not_found",
                        message="Після Buy не знайдено екран Pay. Pay не натиснуто.",
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                await _dbg_buttons(page, 'pay_screen')
                await _dbg_summary_candidates(page)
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
                        summary=CheckoutSummary(
                            address_present="адреса доставки" not in _missing,
                            card_present="банківська картка" not in _missing,
                        ),
                        domain=domain,
                        screenshot_saved=await self._screenshot(page, request.request_id),
                    )
                delivery_wish = (request.delivery or os.getenv("MAC_AGENT_DELIVERY", "")).strip().lower()
                if delivery_wish == "home":
                    with trace.stage("delivery_home"):
                        home_ok, home_note, observed = await _select_home_delivery(page)
                    print(f"[delivery] home: {home_note}", flush=True)
                    if not home_ok:
                        keep_open = True
                        return self._response(
                            trace,
                            ok=False,
                            code="delivery_not_set",
                            message=(
                                "Не вдалося підтвердити доставку додому "
                                f"({home_note}). Вікно Chrome лишилось відкритим. Pay не натиснуто."
                            ),
                            summary=observed,
                            domain=domain,
                            screenshot_saved=await self._screenshot(page, request.request_id),
                        )
                elif delivery_wish:
                    print(
                        f"[delivery] unsupported value {delivery_wish!r}; leaving Vinted selection unchanged",
                        flush=True,
                    )
                # The server supplies a non-secret purchase-intent ID. Keeping
                # it lets a later Telegram "Cancel" close the exact parked
                # page without introducing another state store or sending any
                # browser data back to the server.
                checkout_id = request.request_id
                self._park(
                    key,
                    ParkedCheckout(
                        checkout_id, domain, page, context=context, account_id=request.account_id
                    ),
                )
                parked = True
                summary = await _read_summary(page, address_present=True, card_present=True)
                return self._response(
                    trace,
                    ok=True,
                    code="checkout_ready",
                    summary=summary,
                    message="Checkout готовий у локальному Chrome на Mac. Перевірте доставку, суму й картку; Pay/3DS робить людина.",
                    checkout_id=checkout_id,
                    domain=domain,
                    screenshot_saved=await self._screenshot(page, request.request_id),
                )
            except ProfileLaunchError as exc:
                logger.error("Mac Vinted profile launch failed domain=%s cause=%s", domain, exc.cause)
                return self._response(
                    trace,
                    ok=False,
                    code="browser_error",
                    message=f"Не вдалось відкрити профіль Chrome ({exc.cause}). Закрийте інший Chrome з цим профілем і повторіть.",
                    domain=domain,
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
                if parked:
                    pass  # the window now belongs to the parked slot (closed by cancel/TTL)
                elif ephemeral is not None:
                    if keep_open:
                        self._challenge_ctx = (skey, domain, ephemeral)
                    else:
                        await self._close_ctx(ephemeral)
                elif ctx is not None:
                    if keep_open:
                        self._hold(key, ctx)  # human solves the challenge in this window
                    else:
                        await self._close_ctx(ctx)

    async def _blocked_response(self, trace, page, request, domain) -> "PrepareResponse | None":
        """Stop at once if Vinted shows its "temporarily restricted" page: start the cooldown, click nothing."""
        if not await _careful_blocked(page):
            return None
        _mark_blocked(request.account_id)
        print("[prepare] БЛОКУВАННЯ сайтом: зупиняюсь, cooldown", flush=True)
        return self._response(
            trace,
            ok=False,
            code="blocked",
            message="Vinted тимчасово обмежив доступ. Не повторюйте спроби кілька годин. Checkout не просували.",
            domain=domain,
        )

    async def delete_profile(self, payload: "ProfileDeleteRequest") -> "ProfileDeleteResponse":
        """Delete one Chrome profile directory. Refused while the profile is locked, open or parked."""

        def reply(code: str, message: str, *, ok: bool = False, deleted: bool = False) -> ProfileDeleteResponse:
            return ProfileDeleteResponse(ok=ok, code=code, message=message, deleted=deleted)

        if normalize_domain(payload.domain) is None:
            return reply("bad_domain", "Невірний домен Vinted.")
        if not valid_account_id(payload.account_id):
            return reply("bad_account", "Невірний account_id.")
        key = profile_key(payload.account_id, payload.domain)
        lease = await self.acquire_profile(payload.account_id, payload.domain)
        if lease is None:
            return reply("profile_busy", "Профіль зайнятий іншою операцією. Видалення не виконано.")
        async with lease:
            slot = self._slots.get(key)
            if self.has_parked(key) or (slot is not None and self._slot_alive(slot)):
                return reply(
                    "profile_busy",
                    "Профіль відкритий у Chrome або має припаркований checkout. Видалення не виконано.",
                )
            target = _profile_for(payload.account_id, payload.domain)
            if not (target.exists() or target.is_symlink()):
                return reply("ok", "Профілю немає: нічого видаляти.", ok=True)
            try:
                if target.is_symlink() or not target.is_dir():
                    target.unlink()
                else:
                    shutil.rmtree(target)
            except Exception as exc:
                return reply("delete_error", f"Не вдалось видалити профіль ({type(exc).__name__}).")
            print(f"[profile] deleted {profile_name(payload.account_id, payload.domain)}", flush=True)
            return reply("ok", "Профіль видалено.", ok=True, deleted=True)

    async def pay(self, checkout_id: str, request: "PayRequest") -> "PayResponse":
        """Press Pay on the parked checkout: once, and only when every flag and check allows it."""

        def reply(code: str, message: str, *, ok: bool = False, **extra) -> PayResponse:
            return PayResponse(ok=ok, code=code, message=message, checkout_id=checkout_id, **extra)

        def money(cents: int) -> str:
            return f"{cents / 100:.2f}"

        if not _pay_allowed():
            return reply("pay_disabled", "Оплата вимкнена: MAC_AGENT_ALLOW_PAY не дорівнює 1. Pay не натиснуто.")
        already = "Pay для цього checkout уже натискали. Другого кліку не буде."
        if checkout_id in self._paid:
            return reply("already_paid", already)

        wanted = checkout_id.encode("utf-8", "replace")

        def _matches(slot: _Slot | None) -> bool:
            return (
                slot is not None
                and slot.checkout is not None
                and hmac.compare_digest(slot.checkout.checkout_id.encode("utf-8", "replace"), wanted)
            )

        key = next((k for k, slot in list(self._slots.items()) if _matches(slot)), None)
        if key is None:
            return reply("not_ready", "Checkout не знайдено: вікно закрите або минув час очікування. Pay не натиснуто.")
        lock = self._account_locks.setdefault(key, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=min(_lock_wait_s(), 5.0))
        except TimeoutError:
            return reply("not_ready", "Профіль цього акаунта зайнятий. Pay не натиснуто.")
        try:
            if checkout_id in self._paid:
                return reply("already_paid", already)
            slot = self._slots.get(key)
            if not _matches(slot):
                return reply("not_ready", "Checkout більше не припаркований. Pay не натиснуто.")
            parked = slot.checkout
            page = parked.page
            try:
                if page.is_closed():
                    return reply("not_ready", "Вікно checkout закрите. Pay не натиснуто.")
                parsed = urlparse(page.url)
            except Exception:
                return reply("not_ready", "Не вдалося перевірити сторінку. Pay не натиснуто.")
            hosts = {h for h, code in SUPPORTED_HOSTS.items() if code == parked.domain}
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if host not in hosts or not parsed.path.startswith("/checkout"):
                return reply("not_ready", "Сторінка вже не /checkout. Pay не натиснуто.", url_path=parsed.path or None)
            if await _careful_blocked(page):
                _mark_blocked(parked.account_id or None)
                return reply("pay_error", "Vinted тимчасово обмежив доступ. Pay не натиснуто.")
            for testid, what in (
                ("empty-shipping-address-details", "адреси доставки"),
                ("payment-card-add-button", "картки"),
            ):
                try:
                    if await page.locator(f"[data-testid='{testid}']").first.is_visible():
                        return reply("not_ready", f"У checkout немає {what}. Pay не натиснуто.")
                except Exception:
                    pass
            button = await _find_pay_button(page)
            if button is None:
                return reply("not_ready", "Кнопки Pay на сторінці немає. Pay не натиснуто.")
            try:
                if not await button.is_enabled(timeout=1_500):
                    return reply("not_ready", "Кнопка Pay неактивна. Pay не натиснуто.")
            except Exception:
                return reply("not_ready", "Не вдалося перевірити кнопку Pay. Pay не натиснуто.")
            seen = await _read_summary(page, address_present=None, card_present=None)
            if seen.total_cents is None:
                return reply("not_ready", "Не вдалося прочитати суму на сторінці. Pay не натиснуто.")
            if seen.total_cents != request.expected_total_cents or (
                seen.currency and seen.currency != request.currency.upper()
            ):
                return reply(
                    "amount_mismatch",
                    f"На сторінці {money(seen.total_cents)} {seen.currency or ''}, очікувалось "
                    f"{money(request.expected_total_cents)} {request.currency.upper()}. Pay не натиснуто.".replace("  ", " "),
                    total_cents=seen.total_cents,
                    currency=seen.currency,
                )
            known = {"total_cents": seen.total_cents, "currency": seen.currency}
            if _pay_dry():
                print(f"[pay] DRY: would click Pay, checkout={checkout_id} total_cents={seen.total_cents}", flush=True)
                return reply(
                    "would_click",
                    "DRY: усі перевірки пройдені, Pay не натиснуто (MAC_AGENT_PAY_DRY не дорівнює 0).",
                    url_path=parsed.path or None,
                    **known,
                )
            # Mark BEFORE the click: whatever happens next, a second click is never possible.
            now = time.time()
            self._paid = {k: t for k, t in self._paid.items() if now - t < 24 * 3600}
            self._paid[checkout_id] = now
            print(f"[pay] CLICK Pay, checkout={checkout_id} total_cents={seen.total_cents}", flush=True)
            try:
                await button.click(timeout=5_000)
            except Exception as exc:
                self._arm_ttl(key)
                return reply(
                    "pay_error",
                    f"Клік Pay не вдався ({type(exc).__name__}). Перевірте вікно Chrome вручну; повторного кліку не буде.",
                    url_path=parsed.path or None,
                    **known,
                )
            self._arm_ttl(key)  # keep the window open for 3DS
            verdict, path = await _watch_after_pay(page)
            await self._log_after_pay(page, checkout_id, verdict, path)
            if verdict == "confirmed":
                return reply("order_confirmed", "Замовлення підтверджено.", ok=True, url_path=path, **known)
            if verdict == "three_ds":
                return reply(
                    "three_ds_required",
                    "Потрібне підтвердження 3DS: завершіть його у вікні Chrome на Mac.",
                    url_path=path,
                    **known,
                )
            return reply(
                "pay_clicked_unverified",
                "Pay натиснуто, але підтвердження замовлення не розпізнано. Перевірте замовлення у Vinted.",
                url_path=path,
                **known,
            )
        finally:
            lock.release()

    async def _log_after_pay(self, page, checkout_id: str, verdict: str | None, path: str | None) -> None:
        """Evidence for the operator after the one Pay click: did the page change at all?

        Without URL rules the verdict stays ``None`` (pay_clicked_unverified) even when Vinted
        accepted the order, so this line and the screenshot are what tells the two cases apart:
        ``pay_button_still_visible=True`` on /checkout means the click did not go through.
        Path only: no query, cookies, address or card data are printed.
        """
        still_visible = None
        try:
            if not page.is_closed():
                still_visible = bool(await page.locator(_PAY_BUTTON_SEL).first.is_visible(timeout=500))
        except Exception:
            pass
        shot = await self._screenshot(page, f"after-pay-{checkout_id}")
        print(
            f"[pay] after-click checkout={checkout_id} verdict={verdict} path={path} "
            f"pay_button_still_visible={still_visible} screenshot={shot}",
            flush=True,
        )

    async def cancel(self, checkout_id: str) -> bool:
        """Close the parked checkout with this id. False if unknown or its profile is busy."""
        wanted = checkout_id.encode("utf-8", "replace")

        def _matches(slot: _Slot | None) -> bool:
            return (
                slot is not None
                and slot.checkout is not None
                and hmac.compare_digest(slot.checkout.checkout_id.encode("utf-8", "replace"), wanted)
            )

        key = next((k for k, slot in list(self._slots.items()) if _matches(slot)), None)
        if key is None:
            return False
        lock = self._account_locks.setdefault(key, asyncio.Lock())
        try:
            await asyncio.wait_for(lock.acquire(), timeout=min(_lock_wait_s(), 5.0))
        except TimeoutError:
            return False
        try:
            if not _matches(self._slots.get(key)):
                return False
            return await self._drop_slot(key)
        finally:
            lock.release()


def _expected_secret() -> str:
    return os.getenv("MAC_AGENT_SECRET", "").strip()


def _verify_secret(provided: str | None) -> None:
    expected = _expected_secret()
    if not expected or not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


agent = MacVintedAgent()
@asynccontextmanager
async def _lifespan(_app):
    """Starts the keepalive scheduler and makes sure nothing is left running on shutdown."""
    scheduler = asyncio.get_running_loop().create_task(_keepalive_scheduler())
    try:
        yield
    finally:
        scheduler.cancel()
        for task in list(_KEEPALIVE_TASKS):
            task.cancel()
        await asyncio.gather(scheduler, *list(_KEEPALIVE_TASKS), return_exceptions=True)


app = FastAPI(title="Marketplace Vinted Mac Agent", docs_url=None, redoc_url=None, lifespan=_lifespan)


# --- Pay (A5) --------------------------------------------------------------------------------

_PAY_BUTTON_SEL = "[data-testid='single-checkout-order-summary-purchase-button']"
# Vinted variants expose the final actionable button under different test ids.
# Fallbacks are buttons only, never checkout containers; each still has the
# enabled and amount checks below before it can be clicked.
_PAY_BUTTON_SELECTORS = (
    _PAY_BUTTON_SEL,
    "button[data-testid='checkout-submit']",
    "button[data-testid='pay-button']",
    "button[data-testid='checkout-pay-button']",
)


async def _find_pay_button(page):
    for selector in _PAY_BUTTON_SELECTORS:
        try:
            button = page.locator(selector).first
            if await button.is_visible(timeout=1_500):
                return button
        except Exception:
            continue
    return None


def _pay_allowed() -> bool:
    return os.getenv("MAC_AGENT_ALLOW_PAY", "0").strip().lower() in ("1", "true", "yes")


def _pay_dry() -> bool:
    """Dry run unless MAC_AGENT_PAY_DRY is explicitly switched off. Unset means dry."""
    return os.getenv("MAC_AGENT_PAY_DRY", "1").strip().lower() not in ("0", "false", "no")


# TODO(A5): the 3DS and order-confirmation URLs of Vinted are unknown until the owner makes the
# first real payment by hand with MAC_AGENT_DEBUG=1 ([dbg:pay] prints the URL path and the hosts of
# the frames, never the query). While both lists are empty (and no env rule is set) a click ends as
# pay_clicked_unverified. Patterns are regular expressions tested against "<host><path>".
# MAC_AGENT_PAY_3DS_RE / MAC_AGENT_PAY_CONFIRM_RE add one pattern each.
_PAY_3DS_RE: list[str] = []
_PAY_CONFIRM_RE: list[str] = []


def _pay_rules() -> tuple[list, list]:
    def compile_all(patterns: list[str], env_name: str) -> list:
        extra = os.getenv(env_name, "").strip()
        out = []
        for pattern in list(patterns) + ([extra] if extra else []):
            try:
                out.append(re.compile(pattern, re.I))
            except re.error:
                pass
        return out

    return compile_all(_PAY_3DS_RE, "MAC_AGENT_PAY_3DS_RE"), compile_all(_PAY_CONFIRM_RE, "MAC_AGENT_PAY_CONFIRM_RE")


def _url_key(url: str) -> str:
    parsed = urlparse(url or "")
    return f"{(parsed.hostname or '').lower()}{parsed.path}"


async def _watch_after_pay(page) -> tuple[str | None, str | None]:
    """After the click: "confirmed", "three_ds" or None, plus the URL path (no query).
    Only configured rules can say more than None. With no rules there is nothing to wait for,
    so it just observes for MAC_AGENT_PAY_OBSERVE_S (5 s) and reports what it saw."""
    three_ds, confirm = _pay_rules()
    if three_ds or confirm:
        wait_s = _env_float("MAC_AGENT_PAY_WAIT_S", 90.0, 0.0)
    else:
        wait_s = _env_float("MAC_AGENT_PAY_OBSERVE_S", 2.0, 0.0)
    deadline = time.monotonic() + wait_s
    path: str | None = None
    frame_hosts: list[str] = []
    verdict: str | None = None
    while True:
        try:
            if page.is_closed():
                break
            path = urlparse(page.url).path or None
            key = _url_key(page.url)
            frames = [str(getattr(f, "url", "")) for f in getattr(page, "frames", [])]
            frame_hosts = sorted({urlparse(u).hostname or "" for u in frames} - {""})
            if any(rule.search(key) for rule in confirm):
                verdict = "confirmed"
                break
            if any(rule.search(k) for rule in three_ds for k in [key, *[_url_key(u) for u in frames]]):
                verdict = "three_ds"
                break
        except Exception:
            pass
        if time.monotonic() >= deadline:
            break
        await page.wait_for_timeout(1_000)
    if _debug_enabled():
        print(f"[dbg:pay] path={path} frame_hosts={frame_hosts} verdict={verdict}", flush=True)
    return verdict, path


# --- /checkout summary and step pauses (A4) -------------------------------------------------

_CURRENCY_SYMBOLS = {"€": "EUR", "£": "GBP", "$": "USD", "zł": "PLN"}
_CURRENCY_CODES = ("EUR", "GBP", "USD", "PLN", "CZK", "SEK", "RON", "HUF", "DKK", "CHF")
_AMOUNT_RE = re.compile(r"\d[\d\s\u00a0\u202f.,]*\d|\d")
_MASKED_LAST4_RE = re.compile(r"[•*·●xX…]{2,}\s*(\d{4})\b")


def parse_money(text: str) -> tuple[int, str | None] | None:
    """First amount in ``text`` as (cents, currency): "12,50 €" -> (1250, "EUR"). None if no number."""
    from decimal import Decimal, InvalidOperation

    match = _AMOUNT_RE.search(text or "")
    if not match:
        return None
    raw = re.sub(r"[\s\u00a0\u202f]", "", match.group(0))
    comma, dot = raw.rfind(","), raw.rfind(".")
    if comma >= 0 and dot >= 0:
        decimal_pos = max(comma, dot)
    elif comma >= 0 or dot >= 0:
        pos = max(comma, dot)
        tail = len(raw) - pos - 1
        decimal_pos = pos if (raw.count(raw[pos]) == 1 and tail in (1, 2)) else -1
    else:
        decimal_pos = -1
    whole, frac = (raw[:decimal_pos], raw[decimal_pos + 1:]) if decimal_pos >= 0 else (raw, "")
    whole = re.sub(r"[.,]", "", whole)
    try:
        value = Decimal(f"{whole or '0'}.{frac or '0'}")
    except InvalidOperation:
        return None
    cents = int((value * 100).to_integral_value())
    low = text.casefold()
    currency = next((code for sym, code in _CURRENCY_SYMBOLS.items() if sym in low), None) or next(
        (code for code in _CURRENCY_CODES if code.casefold() in low), None
    )
    return cents, currency


_CARD_WORDS_RE = re.compile(
    r"(?:termine par|ending in|ends in|endet auf|terminada en|termina en|termina con|finisce con|kończy się na)\D{0,3}(\d{4})(?!\d)",
    re.I,
)


def parse_card_last4(text: str, *, card_text: bool = False) -> str | None:
    """Last four digits of the card shown in ``text``. "•••• 4242" and "... termine par 4242" always count.
    With ``card_text=True`` (the text comes from the card element itself) a lone 4-digit number counts too."""
    text = text or ""
    match = _MASKED_LAST4_RE.search(text) or _CARD_WORDS_RE.search(text)
    if match:
        return match.group(1)
    if card_text:
        runs = re.findall(r"(?<!\d)\d+(?!\d)", text)
        if len(runs) == 1 and len(runs[0]) == 4:
            return runs[0]
    return None


# Selectors found on vinted.fr (account test1, MAC_AGENT_DEBUG=1, November 2026). Other Vinted
# domains probably share them, but that is not verified. If Vinted renames a testid the field
# stays None until a new [dbg:summary] run finds the new one. MAC_AGENT_SUMMARY_SEL_TOTAL /
# _SHIPPING / _CARD add one extra selector each (tried after these).
_SUMMARY_SEL: dict[str, list[str]] = {
    "total": ["[data-testid='single-checkout-order-summary-total-to-pay-price']"],
    "shipping": ["[data-testid='checkout-order-summary-v2-price-shipping-price']"],
    "card": ["[data-testid='payment-details']"],
    "delivery": [
        "[data-testid='pickup-option-point'][aria-checked='true']",
        "[data-testid='pickup-option-home'][aria-checked='true']",
        "[data-testid='pickup-option-point']:has(input[type='radio']:checked)",
        "[data-testid='pickup-option-home']:has(input[type='radio']:checked)",
    ],
}


def _summary_selectors(field: str) -> list[str]:
    extra = os.getenv(f"MAC_AGENT_SUMMARY_SEL_{field.upper()}", "").strip()
    return list(_SUMMARY_SEL.get(field, [])) + ([extra] if extra else [])


async def _read_text(page, selectors: list[str]) -> str | None:
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            if await loc.is_visible(timeout=800):
                text = await loc.inner_text(timeout=1_500)
                if text:
                    return text
        except Exception:
            continue
    return None


async def _read_summary(page, *, address_present: bool | None, card_present: bool | None) -> CheckoutSummary:
    """Never raises: a field we cannot read stays None."""
    summary = CheckoutSummary(address_present=address_present, card_present=card_present)
    try:
        total = parse_money(await _read_text(page, _summary_selectors("total")) or "")
        if total:
            summary.total_cents, summary.currency = total
        shipping = parse_money(await _read_text(page, _summary_selectors("shipping")) or "")
        if shipping:
            summary.shipping_cents = shipping[0]
            summary.currency = summary.currency or shipping[1]
        summary.card_last4 = parse_card_last4(await _read_text(page, _summary_selectors("card")) or "", card_text=True)
        delivery = await _read_text(page, _summary_selectors("delivery"))
        if delivery:
            summary.delivery_label = " ".join(delivery.split())[:160]
    except Exception:
        pass
    return summary


_HOME_DELIVERY_TEXT_RE = re.compile(
    r"ship to home|home delivery|livraison à domicile|nach hause|lieferung nach hause"
    r"|env[ií]o a domicilio|spedizione a domicilio|wysy[łl]ka do domu",
    re.I,
)


async def _radio_state(locator) -> str:
    """Return yes/no/unknown for a delivery card without reading a neighbour."""
    try:
        return await locator.evaluate(
            """el => {
                const direct = el.matches('input[type=radio],[role=radio]') ? el :
                  el.querySelector('input[type=radio],[role=radio]');
                if (!direct) return 'unknown';
                if (direct.tagName === 'INPUT') return direct.checked ? 'yes' : 'no';
                const value = direct.getAttribute('aria-checked');
                return value === 'true' ? 'yes' : value === 'false' ? 'no' : 'unknown';
            }"""
        )
    except Exception:
        return "unknown"


async def _home_delivery_card(page):
    """Return the actual home-option card, preferring Vinted's stable test id.

    ``get_by_text`` returns a nested label on some Vinted builds; clicking that
    label is a no-op.  The card or its radio is the semantic control.
    """
    for selector in (
        "[data-testid='pickup-option-home']",
        "[data-testid*='delivery-option-home']",
        "[data-testid*='shipping-option-home']",
    ):
        try:
            card = page.locator(selector).first
            if await card.is_visible(timeout=800):
                return card
        except Exception:
            continue
    try:
        labels = page.get_by_text(_HOME_DELIVERY_TEXT_RE)
        for index in range(min(await labels.count(), 6)):
            label = labels.nth(index)
            if not await label.is_visible(timeout=400):
                continue
            # First ask its nearest real delivery-option container.  If the
            # markup has no such test id, the label remains a conservative
            # last fallback and verification below still fails closed.
            card = label.locator(
                "xpath=ancestor-or-self::*[@data-testid='pickup-option-home' "
                "or contains(@data-testid, 'delivery-option-home') "
                "or contains(@data-testid, 'shipping-option-home')][1]"
            )
            if await card.count() and await card.is_visible(timeout=400):
                return card
            return label
    except Exception:
        pass
    return None


async def _click_home_delivery_card(page, card) -> None:
    """Try the real control first, then the card. Never force-click or touch Pay."""
    controls = (
        "input[type='radio']",
        "[role='radio']",
        "label",
    )
    for selector in controls:
        try:
            control = card.locator(selector).first
            if await control.is_visible(timeout=400):
                await control.click(timeout=3_000)
                return
        except Exception:
            continue
    await card.click(timeout=3_000)


async def _select_home_delivery(page) -> tuple[bool, str, CheckoutSummary]:
    """Set home delivery and prove the change before Pay can become available.

    Positive proof is either the option's own checked radio or a checkout
    shipping/total value matching the price printed by the home card.  The
    latter handles Vinted versions that use visually styled, hidden radios.
    """
    before = await _read_summary(page, address_present=None, card_present=None)
    card = await _home_delivery_card(page)
    if card is None:
        return False, "опцію Home delivery не знайдено", before
    try:
        text = await card.inner_text(timeout=1_500)
    except Exception:
        text = ""
    expected = parse_money(text or "")
    state = await _radio_state(card)
    if state == "yes":
        return True, "вже вибрано", before
    try:
        await page.wait_for_timeout(_human_pause_ms())
        await _click_home_delivery_card(page, card)
    except Exception as exc:
        return False, f"не вдалося натиснути опцію ({type(exc).__name__})", before

    # The UI can update asynchronously after an XHR; do not race the total.
    deadline = time.monotonic() + _timeout_ms("MAC_AGENT_DELIVERY_WAIT_MS", 10_000) / 1_000
    last = before
    while time.monotonic() < deadline:
        state = await _radio_state(card)
        last = await _read_summary(page, address_present=None, card_present=None)
        if state == "yes":
            return True, "вибрано (radio підтверджено)", last
        if expected and last.shipping_cents == expected[0]:
            return True, "вибрано (вартість доставки підтверджено)", last
        await page.wait_for_timeout(350)
    if expected and last.shipping_cents is not None:
        return False, f"клік не змінив вибір (очікували доставку {expected[0] / 100:.2f}, бачимо {last.shipping_cents / 100:.2f})", last
    return False, "клік не змінив вибір", last


def _step_pause_ms() -> int:
    """Pause between prepare steps, 0.15-0.35 s. MAC_AGENT_STEP_PAUSE_MAX_MS=0 turns it off."""
    hi = _env_int("MAC_AGENT_STEP_PAUSE_MAX_MS", 350, 0)
    return 0 if hi <= 0 else random.randint(min(150, hi), hi)


async def _step_pause(page) -> None:
    pause = _step_pause_ms()
    if pause:
        await page.wait_for_timeout(pause)


async def _dbg_summary_candidates(page) -> None:
    """MAC_AGENT_DEBUG=1 only: testids that show a money amount or a masked card number.
    Prints no names or addresses: only testid, tag and the amounts themselves."""
    if not _debug_enabled():
        return
    try:
        rows = await page.evaluate(
            r"""() => {
  const money = /(?:€|£|\$|zł)\s?\d[\d\s.,]*|\d[\d\s.,]*\s?(?:€|£|\$|zł|EUR|GBP|USD|PLN)/g;
  const masked = /[•*·●xX…]{2,}\s*\d{4}/;
  const out = [];
  document.querySelectorAll('[data-testid]').forEach(e => {
    if (out.length >= 60) return;
    const text = (e.innerText || '').slice(0, 400);
    const amounts = (text.match(money) || []).slice(0, 3).map(x => x.trim().slice(0, 20));
    const card = masked.test(text);
    if (!amounts.length && !card) return;
    out.push({testid: e.getAttribute('data-testid') || '', tag: e.tagName.toLowerCase(),
              children: e.children.length, amounts: amounts, masked_card: card});
  });
  return out;
}"""
        )
    except Exception as exc:
        print(f"[dbg:summary] failed: {type(exc).__name__}", flush=True)
        return
    try:
        path = urlparse(page.url).path
    except Exception:
        path = "?"
    rows = rows or []
    print(f"[dbg:summary] candidates={len(rows)} path={path}", flush=True)
    for row in rows:
        print(
            f"[dbg:summary] testid={row.get('testid')!r} tag={row.get('tag')} "
            f"children={row.get('children')} amounts={row.get('amounts')} masked_card={row.get('masked_card')}",
            flush=True,
        )


_DBG_HIDE_RE = re.compile(r"address|payment|card|phone|email|name|pickup(?!.*empty)", re.I)


def _redact_button_dump(items) -> list[str]:
    """Button dump lines "testid | text", with the text hidden for address, payment and contact buttons."""
    out: list[str] = []
    for item in items or []:
        testid, sep, text = str(item).partition(" | ")
        out.append(f"{testid} | <hidden>" if sep and text.strip() and _DBG_HIDE_RE.search(testid) else str(item))
    return out


async def _dbg_buttons(page, tag: str) -> None:
    if not _debug_enabled():
        return
    try:
        items = await page.evaluate(
            r"""() => [...document.querySelectorAll("button, a[role='button'], [role='button']")]
                .filter(e => e.offsetParent !== null)
                .map(e => (e.getAttribute('data-testid') || '-') + ' | ' + (e.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 40))"""
        )
        print(f"[dbg:{tag}] url={page.url.split('?')[0]} buttons={_redact_button_dump(items)}", flush=True)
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
    left = _block_cooldown_left(payload.account_id)
    if left > 0:
        return PrepareResponse(
            ok=False,
            code="blocked",
            message=f"Cooldown після блокування: ще {int(left // 60)} хв. Chrome не відкривався.",
            domain=domain_from_item_url(payload.item_url),
        )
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
    if not _storage_state_allowed():
        return ValidateResponse(
            ok=False,
            code="disabled",
            message="Передача storage_state вимкнена (MAC_AGENT_ALLOW_STORAGE_STATE=0). Використовуйте /v1/login.",
        )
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
    account_id: str = Field(min_length=1, max_length=40)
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


# ---------------------------------------------------------------------------
# Login stages (in memory) and shared page helpers
# ---------------------------------------------------------------------------

LOGIN_STAGES = (
    "idle", "opening", "gates", "switching", "email_form",
    "typing", "submitted", "waiting_human", "verifying", "done",
)
_STAGES: dict[str, dict[str, object]] = {}
_STAGE_KEEP_S = 6 * 3600


def _now() -> int:
    return int(time.time())


def set_stage(account_id: str, stage: str, detail: str = "") -> None:
    """Record the current login stage. ``detail`` must be a fixed, non-sensitive string."""
    if stage not in LOGIN_STAGES:
        raise ValueError(f"unknown login stage: {stage}")
    if not valid_account_id(account_id):
        return
    now = _now()
    current = _STAGES.get(account_id)
    since = current["since"] if current and current["stage"] == stage else now
    _STAGES[account_id] = {"stage": stage, "since": since, "detail": detail[:120]}
    for stale in [k for k, v in _STAGES.items() if now - int(v["since"]) > _STAGE_KEEP_S]:
        _STAGES.pop(stale, None)


def get_stage(account_id: str) -> dict[str, object]:
    current = _STAGES.get(account_id) if valid_account_id(account_id) else None
    if current is None:
        return {"stage": "idle", "since": 0, "detail": ""}
    return dict(current)


def _emit(on_stage, stage: str, detail: str = "") -> None:
    if on_stage is None:
        return
    try:
        on_stage(stage, detail)
    except Exception:
        pass


class _LoginRun:
    """Set by _login_impl once it owns the profile (so busy replies never touch stages)."""

    owns = False


class LoginStatusResponse(BaseModel):
    stage: str
    since: int  # unix seconds when this stage began; 0 = never
    detail: str = ""


@app.get("/v1/login/status/{account_id}", response_model=LoginStatusResponse)
async def login_status(
    account_id: str,
    x_mac_agent_secret: str | None = Header(default=None),
) -> LoginStatusResponse:
    """Current login stage. Takes no lock, so it answers while a login is running."""
    _verify_secret(x_mac_agent_secret)
    if not valid_account_id(account_id):
        return LoginStatusResponse(stage="idle", since=0, detail="bad_account")
    return LoginStatusResponse(**get_stage(account_id))


# ---------------------------------------------------------------------------
# Live login code (email / 2FA code typed into the already running login)
# ---------------------------------------------------------------------------
#
# The login keeps running while Vinted asks for a code from the mailbox. The server relays the
# code the client typed on the Connect page to POST /v1/login/code; the running login picks it
# up, types it into the code field and submits. The code is held in memory only, for a short
# time, is used once and is never printed or logged.
#
# TODO(A3): the selectors below are the usual ones for a one-time-code input. They have NOT been
# checked against Vinted's real code step. If the field is not recognised the login reports
# waiting_human/code_field_not_found and the person types the code in the Chrome window.
# MAC_AGENT_LOGIN_CODE_SEL adds one more selector without a code change.

_LOGIN_CODE_SEL = [
    "input[autocomplete='one-time-code']",
    "input[name*='code' i]",
    "input[id*='code' i]",
    "input[data-testid*='code' i]",
]
_LOGIN_OTP_RE = re.compile(r"[0-9A-Za-z]{4,10}")
_LOGIN_OTP_TTL_S = 180.0
_LOGIN_OTPS: dict[str, tuple[str, float]] = {}


def _login_code_selectors() -> list[str]:
    extra = os.getenv("MAC_AGENT_LOGIN_CODE_SEL", "").strip()
    return ([extra] if extra else []) + list(_LOGIN_CODE_SEL)


def queue_login_code(account_id: str, otp: str) -> str:
    """Hand a code to the running login: queued | bad_account | bad_code | no_login_running."""
    if not valid_account_id(account_id):
        return "bad_account"
    if not isinstance(otp, str) or _LOGIN_OTP_RE.fullmatch(otp) is None:
        return "bad_code"
    if get_stage(account_id)["stage"] != "waiting_human":
        return "no_login_running"
    _LOGIN_OTPS[account_id] = (otp, time.monotonic() + _LOGIN_OTP_TTL_S)
    return "queued"


def _take_login_code(account_id: str) -> str | None:
    """The queued code, once. An expired code is dropped."""
    item = _LOGIN_OTPS.pop(account_id, None)
    if item is None:
        return None
    otp, until = item
    return otp if time.monotonic() <= until else None


async def _login_code_field(page) -> str | None:
    """The first visible code-input selector, or None. Never raises."""
    for selector in _login_code_selectors():
        try:
            if await _careful_visible(page, selector):
                return selector
        except Exception:
            continue
    return None


class LoginCodeRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)
    otp: str = Field(min_length=4, max_length=10, repr=False)


class LoginCodeResponse(BaseModel):
    ok: bool
    code: str  # queued | bad_account | bad_code | no_login_running
    message: str = ""


_LOGIN_CODE_MESSAGES = {
    "queued": "Код передано у вікно входу.",
    "bad_account": "Невірний account_id.",
    "bad_code": "Код має містити 4-10 літер або цифр.",
    "no_login_running": "Вхід для цього акаунта зараз не чекає на код.",
}


@app.post("/v1/login/code", response_model=LoginCodeResponse)
async def login_code(
    payload: LoginCodeRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> LoginCodeResponse:
    """Pass the email/2FA code to a login that is waiting for a person. Takes no lock."""
    _verify_secret(x_mac_agent_secret)
    status = queue_login_code(payload.account_id, payload.otp)
    return LoginCodeResponse(ok=status == "queued", code=status, message=_LOGIN_CODE_MESSAGES[status])


_LOGGED_IN_MARKER = "[data-testid='user-menu-button']"
_GUEST_MARKER = "[data-testid='header--login-button']"


async def _marker_logged_in(page) -> bool:
    """Logged in means the account menu is visible and the guest login button is not.
    Guests get a refresh_token_web too, so cookies alone do not show a login (checked on vinted.fr, Nov 2026)."""
    try:
        if not await _careful_visible(page, _LOGGED_IN_MARKER):
            return False
        return not await _careful_visible(page, _GUEST_MARKER)
    except Exception:
        return False


def _keepalive_targets() -> list[tuple[str, str]]:
    """Only accounts named in MAC_AGENT_KEEPALIVE_ACCOUNTS (comma separated). Unset means keepalive does nothing."""
    wanted = {x.strip() for x in os.getenv("MAC_AGENT_KEEPALIVE_ACCOUNTS", "").split(",") if x.strip()}
    return [(a, d) for a, d in _list_profiles() if a in wanted]


_LOGGED_OUT_RE = re.compile(r"Se connecter|Log in|Einloggen|Anmelden|Iniciar sesi|Accedi|Zaloguj", re.I)


async def _dbg_logged_out_matches(page) -> None:
    """MAC_AGENT_DEBUG=1 only: which elements made the page look logged out.
    Prints tag, testid, link path without query and visibility. No page text is printed."""
    if not _debug_enabled():
        return
    try:
        candidates = page.locator("a, button").filter(has_text=_LOGGED_OUT_RE)
        count = await candidates.count()
        for i in range(min(count, 10)):
            el = candidates.nth(i)
            visible = await el.is_visible()
            testid = (await el.get_attribute("data-testid")) or ""
            href = (await el.get_attribute("href")) or ""
            tag = await el.evaluate("e => e.tagName.toLowerCase()")
            print(
                f"[dbg:logged_out] #{i} tag={tag} testid={testid!r} "
                f"href_path={urlparse(href).path!r} visible={visible}",
                flush=True,
            )
        print(f"[dbg:logged_out] matches={count} url_path={urlparse(page.url).path}", flush=True)
    except Exception as exc:
        print(f"[dbg:logged_out] failed: {type(exc).__name__}", flush=True)


async def _captcha_on_page(page) -> bool:
    """True if the page shows a hard anti-bot challenge. Never raises."""
    try:
        from vinted_session_capture import _page_looks_like_captcha

        return bool(await _page_looks_like_captcha(page))
    except Exception:
        return False


async def _settle_page(page, domain: str) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=8_000)
    except Exception:
        pass
    await page.wait_for_timeout(1_500)
    await agent._dismiss_gates(page, domain)


# Selectors of Vinted's "wrong email or password" message on the login form.
# TODO(A3): capture with ONE deliberate wrong login (MAC_AGENT_DEBUG=1 prints the
# candidates), then list them here. While empty, wrong credentials end as
# login_timeout, never as a guessed bad_credentials.
_LOGIN_ERROR_SEL: list[str] = []
_LOGIN_ERROR_MIN_DELAY_S = 2.0


def _login_error_selectors() -> list[str]:
    extra = os.getenv("MAC_AGENT_LOGIN_ERROR_SEL", "").strip()
    return list(_LOGIN_ERROR_SEL) + ([extra] if extra else [])


async def _login_error_visible(page) -> bool:
    """True when the login form shows its error message and we are still on /member/login."""
    selectors = _login_error_selectors()
    if not selectors:
        return False
    try:
        if "/member/login" not in urlparse(page.url).path:
            return False
    except Exception:
        return False
    for selector in selectors:
        if await _careful_visible(page, selector):
            return not await _captcha_on_page(page)
    return False


def _debug_enabled() -> bool:
    return os.getenv("MAC_AGENT_DEBUG", "0").strip().lower() in ("1", "true", "yes")


async def _dbg_login_error_candidates(page) -> None:
    """MAC_AGENT_DEBUG=1 only: list elements that may be the login error message."""
    if not _debug_enabled():
        return
    try:
        rows = await page.evaluate(
            """() => {
  const out = [];
  const seen = new Set();
  const add = (kind, e) => {
    if (!e || seen.has(e) || out.length >= 40) return;
    seen.add(e);
    const r = e.getBoundingClientRect();
    out.push({
      kind: kind,
      tag: e.tagName.toLowerCase(),
      testid: e.getAttribute('data-testid') || '',
      role: e.getAttribute('role') || '',
      visible: r.width > 0 && r.height > 0,
      text: (e.innerText || '').trim().slice(0, 80),
    });
  };
  document.querySelectorAll("[role='alert'], [aria-invalid='true'], [data-testid*='error' i], [class*='error' i], [class*='invalid' i], [class*='notice' i]").forEach(e => add('sel', e));
  document.querySelectorAll("form [data-testid]").forEach(e => add('form', e));
  const re = /incorrect|invalid|erreur|mot de passe|password|wrong|impossible|unable|essayer/i;
  document.querySelectorAll('div, span, p, li').forEach(e => {
    if (e.children.length === 0 && re.test(e.innerText || '')) add('text', e);
  });
  return out;
}"""
        )
    except Exception as exc:
        print(f"[login][debug] candidates error: {type(exc).__name__}", flush=True)
        return
    try:
        path = urlparse(page.url).path
    except Exception:
        path = "?"
    rows = rows or []
    print(f"[login][debug] candidates={len(rows)} path={path}", flush=True)
    for row in rows:
        text = row.get("text", "")
        if "@" in text:  # never echo anything that looks like the typed email
            text = "<hidden>"
        print(
            f"[login][debug] cand kind={row.get('kind')} tag={row.get('tag')} "
            f"testid={row.get('testid')!r} role={row.get('role')!r} "
            f"visible={row.get('visible')} text={text!r}",
            flush=True,
        )


# ---------------------------------------------------------------------------
# /v1/session/check
# ---------------------------------------------------------------------------


class SessionCheckRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)
    domain: str = Field(min_length=4, max_length=40)  # напр. "vinted.fr"


class SessionCheckResponse(BaseModel):
    ok: bool
    code: str
    message: str = ""
    logged_in: bool = False
    token_fresh: bool = False


@app.post("/v1/session/check", response_model=SessionCheckResponse)
async def check_session(
    payload: SessionCheckRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> SessionCheckResponse:
    """Is the profile still logged in? Opens the home page, closes cookie/country
    gates and reads the session state. No other clicks; the window is closed after."""
    _verify_secret(x_mac_agent_secret)
    return await _check_session_impl(payload)


async def _dbg_challenge_hits(page) -> None:
    """MAC_AGENT_DEBUG=1 only: which words made the page look like a challenge. Prints names, never HTML."""
    if not _debug_enabled():
        return
    try:
        from vinted_antibot import _AUTH_OK_MARKERS, _HARD_CHALLENGE_NEEDLES

        low = ((await page.content()) or "").lower()
        hits = [needle for needle in _HARD_CHALLENGE_NEEDLES if needle in low]
        auth = [marker for marker in _AUTH_OK_MARKERS if marker in low]
        print(
            f"[dbg:challenge] needles={hits} auth_markers={len(auth)} length={len(low)} "
            f"path={urlparse(page.url).path}",
            flush=True,
        )
    except Exception as exc:
        print(f"[dbg:challenge] failed: {type(exc).__name__}", flush=True)


def _challenge_wait_s() -> float:
    return _env_float("MAC_AGENT_CHALLENGE_WAIT_S", 300.0, 0.0)


async def _wait_for_human_session_inner(page, domain: str) -> str | None:
    """A person solves the Vinted check in the window this agent opened. This waits and never clicks.
    Returns "ok", "blocked", "login_required" (check gone, no account shown) or None on timeout."""
    wait_s = _challenge_wait_s()
    deadline = time.monotonic() + wait_s
    print(f"[session] перевірка Vinted: чекаю людину у вікні до {int(wait_s)} с", flush=True)
    while time.monotonic() < deadline:
        await page.wait_for_timeout(3_000)
        if await _careful_blocked(page):
            print("[session] БЛОКУВАННЯ сайтом під час очікування", flush=True)
            return "blocked"
        if await _marker_logged_in(page):
            print("[session] вхід видно (маркер шапки)", flush=True)
            return "ok"
        if await _captcha_on_page(page):
            continue
        for _ in range(10):  # the redirect after a solved check can take a few seconds
            if await _marker_logged_in(page):
                print("[session] перевірку пройдено, вхід видно", flush=True)
                return "ok"
            await page.wait_for_timeout(2_000)
        print("[session] перевірку пройдено, але вхід не видно", flush=True)
        return "login_required"
    print("[session] час очікування минув", flush=True)
    return None


async def _wait_for_human_session(page, domain: str) -> str | None:
    """Same as the inner wait, but a window closed by the person returns "window_closed" instead of an error."""
    try:
        return await _wait_for_human_session_inner(page, domain)
    except Exception as exc:
        if "closed" in f"{type(exc).__name__} {exc}".lower():
            print("[session] вікно закрили до відповіді агента", flush=True)
            return "window_closed"
        raise


async def _check_session_impl(payload: SessionCheckRequest) -> SessionCheckResponse:
    domain = normalize_domain(payload.domain)
    if domain is None:
        return SessionCheckResponse(ok=False, code="bad_domain", message="Невірний домен Vinted.")
    if not valid_account_id(payload.account_id):
        return SessionCheckResponse(ok=False, code="bad_account", message="Невірний account_id.")
    left = _block_cooldown_left(payload.account_id)
    if left > 0:
        return SessionCheckResponse(
            ok=False, code="blocked",
            message=f"Cooldown після блокування: ще {int(left // 60)} хв. Chrome не відкривався.",
        )

    lease = await agent.acquire_profile(payload.account_id, domain)
    if lease is None:
        return SessionCheckResponse(
            ok=False, code="profile_busy",
            message="Mac зайнятий іншою операцією. Повторіть за хвилину.",
        )
    key = profile_key(payload.account_id, domain)
    async with lease:
        if agent.has_parked(key):
            return SessionCheckResponse(
                ok=False, code="profile_busy",
                message="У цьому акаунті відкритий припаркований checkout.",
            )
        ctx = None
        keep_open = False
        token_fresh = False
        try:
            try:
                ctx = await agent._profile_context(key, payload.account_id, domain)
            except Exception as exc:
                return SessionCheckResponse(
                    ok=False, code="profile_busy",
                    message=f"Не вдалось відкрити профіль (вже відкритий?): {type(exc).__name__}",
                )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"https://www.{domain}/", wait_until="domcontentloaded", timeout=30_000)
            for attempt in (1, 2):
                await _settle_page(page, domain)
                if await _careful_blocked(page):
                    _mark_blocked(payload.account_id)
                    return SessionCheckResponse(
                        ok=False, code="blocked",
                        message="Vinted тимчасово обмежив доступ. Не повторюйте спроби кілька годин.",
                    )
                if await _marker_logged_in(page):
                    return SessionCheckResponse(
                        ok=True, code="ok", logged_in=True, token_fresh=True, message="Сесія жива.",
                    )
                if await _captcha_on_page(page):
                    await _dbg_challenge_hits(page)
                    outcome = await _wait_for_human_session(page, domain)
                    if outcome == "ok":
                        return SessionCheckResponse(
                            ok=True, code="ok", logged_in=True, token_fresh=True,
                            message="Сесія жива (перевірку пройдено у вікні).",
                        )
                    if outcome == "blocked":
                        _mark_blocked(payload.account_id)
                        return SessionCheckResponse(
                            ok=False, code="blocked",
                            message="Vinted тимчасово обмежив доступ. Не повторюйте спроби кілька годин.",
                        )
                    if outcome == "window_closed":
                        return SessionCheckResponse(
                            ok=False, code="window_closed", logged_in=False,
                            message="Вікно закрили до відповіді агента. Якщо перевірку вже пройдено, "
                                    "почекайте хвилину і зробіть один запит. Якщо ні, пройдіть її і не закривайте вікно.",
                        )
                    if outcome == "login_required":
                        keep_open = True
                        return SessionCheckResponse(
                            ok=False, code="login_required", logged_in=False,
                            message=(
                                "Перевірку пройдено, але акаунт у вікні не видно. "
                                "Chrome лишено відкритим для ручного входу в цей профіль."
                            ),
                        )
                    return SessionCheckResponse(
                        ok=False, code="datadome_challenge",
                        message=f"Перевірку не пройдено за {int(_challenge_wait_s() // 60)} хв. "
                                "Не повторюйте запит одразу.",
                    )
                token_fresh = _fresh_access_token(await ctx.cookies())
                logged_out_now = await agent._looks_logged_out(page) if token_fresh else True
                if logged_out_now:
                    await _dbg_logged_out_matches(page)
                if await _marker_logged_in(page):
                    return SessionCheckResponse(
                        ok=True, code="ok", logged_in=True, token_fresh=True, message="Сесія жива.",
                    )
                if attempt == 1:
                    await _careful_pause(page, 0.8, 1.6)
                    await page.reload(wait_until="domcontentloaded")
            keep_open = True
            return SessionCheckResponse(
                ok=False, code="login_required", logged_in=False, token_fresh=token_fresh,
                message=(
                    "Сесія застаріла або порожня. Chrome лишено відкритим "
                    "для ручного входу в цей профіль."
                ),
            )
        except Exception as exc:
            return SessionCheckResponse(
                ok=False, code="browser_error", message=f"Помилка перевірки: {type(exc).__name__}",
            )
        finally:
            if keep_open and ctx is not None:
                # The next session check reuses this exact profile, so a human
                # can repair the login without a new Connect round-trip.
                agent._hold(key, ctx)
            else:
                await agent._close_ctx(ctx)


@app.post("/v1/login", response_model=LoginResponse)
async def login_account(
    payload: LoginRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> LoginResponse:
    """Вхід в акаунт Vinted у постійному профілі Chrome на Mac. Пароль не зберігається."""
    _verify_secret(x_mac_agent_secret)
    run = _LoginRun()
    try:
        response = await _login_impl(payload, run)
    except BaseException:
        if run.owns:
            set_stage(payload.account_id, "idle", "error")
        raise
    if run.owns:  # a busy reply must not overwrite the stage of the login that is running
        if response.ok:
            set_stage(payload.account_id, "done", "already_logged_in" if response.already_logged_in else "")
        else:
            set_stage(payload.account_id, "idle", response.code)
    return response


async def _login_impl(payload: LoginRequest, run: _LoginRun) -> LoginResponse:
    import time as _time

    domain = normalize_domain(payload.domain)
    if domain is None:
        return LoginResponse(ok=False, code="bad_domain", message="Невірний домен Vinted.")
    if not valid_account_id(payload.account_id):
        return LoginResponse(ok=False, code="bad_account", message="Невірний account_id.")
    _early = _block_cooldown_left(payload.account_id)
    if _early > 0:
        print(f"[login] cooldown після блокування: ще {int(_early // 60)} хв, Chrome не відкриваю", flush=True)
        return LoginResponse(
            ok=False, code="blocked",
            message=f"Cooldown після блокування: ще {int(_early // 60)} хв. Chrome не відкривався.",
        )
    try:
        from vinted_session_capture import _click_first
    except Exception as exc:
        return LoginResponse(
            ok=False, code="helpers_missing",
            message=f"Не вдалось імпортувати vinted_session_capture: {type(exc).__name__}",
        )

    key = profile_key(payload.account_id, domain)
    lease = await agent.acquire_profile(payload.account_id, domain)
    if lease is None:
        return LoginResponse(
            ok=False, code="profile_busy",
            message="Mac зайнятий: для цього акаунта вже йде операція або відкритий інший Chrome. Повторіть за хвилину.",
        )

    async with lease:
        run.owns = True
        set_stage(payload.account_id, "opening")
        profile = _profile_for(payload.account_id, domain)
        print(f"[login] account={key} profile={profile.name}", flush=True)
        if agent.has_parked(key):
            return LoginResponse(
                ok=False, code="profile_busy", profile=profile.name,
                message="У цьому акаунті відкритий припаркований checkout. Завершіть або скасуйте його.",
            )
        _left0 = _block_cooldown_left(payload.account_id)
        if _left0 > 0:
            return LoginResponse(
                ok=False, code="blocked", profile=profile.name,
                message=f"Cooldown після блокування: ще {int(_left0 // 60)} хв. Chrome не відкривався.",
            )
        ctx = None
        try:
            try:
                ctx = await agent._profile_context(key, payload.account_id, domain)
            except Exception as exc:
                return LoginResponse(
                    ok=False, code="profile_busy",
                    message=f"Не вдалось відкрити профіль (вже відкритий?): {type(exc).__name__}",
                )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(f"https://www.{domain}/", wait_until="domcontentloaded", timeout=30_000)

            async def settle():
                set_stage(payload.account_id, "gates")
                await _settle_page(page, domain)

            async def logged_in() -> bool:
                return await _marker_logged_in(page)

            def _done(already: bool) -> LoginResponse:
                return LoginResponse(
                    ok=True, code="ok", logged_in=True, already_logged_in=already,
                    profile=profile.name,
                    message="Сесія вже жива." if already else "Вхід виконано, сесію збережено в профілі Mac.",
                )

            await settle()
            set_stage(payload.account_id, "verifying", "existing_session")
            if await logged_in():
                print("[login] вже залогінений", flush=True)
                return _done(True)
            await page.reload(wait_until="domcontentloaded")
            await settle()
            if await logged_in():
                print("[login] вже залогінений (після reload)", flush=True)
                return _done(True)

            revealed = False
            try:
                if os.getenv("MAC_AGENT_LOGIN_MANUAL", "0").strip().lower() in ("1", "true", "yes"):
                    print("[login] ручний режим: автоклік вимкнено", flush=True)
                else:
                    revealed = await _careful_reveal(
                        page,
                        full_domain=domain,
                        on_stage=lambda st, d="": set_stage(payload.account_id, st, d),
                    )
            except Exception as exc:
                print(f"[login] reveal error: {type(exc).__name__}", flush=True)
            submitted_at = 0.0
            if revealed:
                set_stage(payload.account_id, "typing", "email")
                email_ok = await _human_fill(page, _LOGIN_EMAIL_SEL, payload.email)
                await page.wait_for_timeout(_human_pause_ms(700, 1_500))
                set_stage(payload.account_id, "typing", "password")
                pass_ok = await _human_fill(page, _LOGIN_PASS_SEL, payload.password, timeout=3_000)
                if email_ok and not pass_ok:
                    await _click_first(page, _LOGIN_SUBMIT_SEL)
                    pass_ok = await _human_fill(page, _LOGIN_PASS_SEL, payload.password)
                print(f"[login] форма: email={email_ok} password={pass_ok}", flush=True)
                if email_ok and pass_ok:
                    await page.wait_for_timeout(_human_pause_ms(600, 1_600))
                    if not await _click_first(page, _LOGIN_SUBMIT_SEL):
                        await page.keyboard.press("Enter")
                    submitted_at = _time.monotonic()
                    set_stage(payload.account_id, "submitted")
                else:
                    set_stage(payload.account_id, "waiting_human", "form_incomplete")
            else:
                print("[login] форма не відкрилась автоматично: заповніть її вручну у вікні", flush=True)
                set_stage(payload.account_id, "waiting_human", "form_not_opened")

            started = _time.monotonic()
            deadline = started + payload.timeout_s
            warned = False
            code_prompted = False
            code_prompt_at = 0.0
            last_diag = 0.0
            dumps_done = 0
            while _time.monotonic() < deadline:
                if await logged_in():
                    set_stage(payload.account_id, "verifying", "token")
                    await page.wait_for_timeout(1_500)
                    fn = globals().get("_log_token_ages")
                    if fn:
                        fn(await ctx.cookies())
                    print("[login] вхід виконано", flush=True)
                    return _done(False)
                if await _careful_blocked(page):
                    _mark_blocked(payload.account_id)
                    print('[login] БЛОКУВАННЯ сайтом: зупиняюсь, cooldown 3 год', flush=True)
                    return LoginResponse(
                        ok=False, code='blocked', profile=profile.name,
                        message='Vinted обмежив доступ. Не повторюйте спроби кілька годин.',
                    )
                if submitted_at and _time.monotonic() - submitted_at >= _LOGIN_ERROR_MIN_DELAY_S:
                    if await _login_error_visible(page):
                        print("[login] Vinted відхилив email або пароль", flush=True)
                        return LoginResponse(
                            ok=False, code="bad_credentials", profile=profile.name,
                            message="Невірний email або пароль.",
                        )
                    if dumps_done < 3 and _time.monotonic() - submitted_at >= (4.0, 12.0, 25.0)[dumps_done]:
                        dumps_done += 1
                        await _dbg_login_error_candidates(page)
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
                    captcha = await _captcha_on_page(page)
                    if not code_prompted:
                        set_stage(payload.account_id, "waiting_human", "captcha" if captcha else "human_check")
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
                # Live code: tell the server a code field is on screen, then type the code the
                # client sends through POST /v1/login/code. The code is never printed.
                otp = _take_login_code(payload.account_id)
                if otp:
                    field = await _login_code_field(page)
                    filled = False
                    if field:
                        set_stage(payload.account_id, "typing", "code")
                        filled = await _human_fill(page, [field], otp, timeout=3_000)
                    otp = ""
                    if filled:
                        await page.wait_for_timeout(_human_pause_ms(500, 1_200))
                        if not await _click_first(page, _LOGIN_SUBMIT_SEL):
                            await page.keyboard.press("Enter")
                        set_stage(payload.account_id, "submitted", "code")
                        print("[login] код введено та надіслано", flush=True)
                        code_prompted = False
                        code_prompt_at = _time.monotonic() + 8.0  # a wrong code may show the field again
                    else:
                        set_stage(payload.account_id, "waiting_human", "code_field_not_found")
                        print("[login] код отримано, але поля для коду не видно: введіть його у вікні", flush=True)
                        code_prompted = True
                elif not code_prompted and _time.monotonic() >= code_prompt_at:
                    if await _login_code_field(page):
                        code_prompted = True
                        set_stage(payload.account_id, "waiting_human", "email_code")
                        print("[login] Vinted просить код з пошти", flush=True)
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


# Cooldown after a Vinted block. One small JSON file:
#   {"global_until": <unix>, "accounts": {"<account_id>": <unix>}}
# A bare number (the old ~/.vinted_agent_block_until format) is read as global_until.
_BLOCK_FILE = Path.home() / ".vinted_agent_state.json"
_LEGACY_BLOCK_FILE = Path.home() / ".vinted_agent_block_until"
_BLOCK_COOLDOWN_S = 3 * 3600


def _load_state() -> dict:
    empty = {"global_until": 0.0, "accounts": {}}
    try:
        raw = _BLOCK_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        return empty
    try:
        return {"global_until": float(raw), "accounts": {}}
    except ValueError:
        pass
    try:
        import json as _json

        data = _json.loads(raw)
        accounts = data.get("accounts") or {}
        return {
            "global_until": float(data.get("global_until") or 0.0),
            "accounts": {str(k): float(v) for k, v in accounts.items()},
        }
    except Exception:
        return empty


def _save_state(state: dict) -> None:
    try:
        import json as _json

        tmp = _BLOCK_FILE.with_name(_BLOCK_FILE.name + ".tmp")
        tmp.write_text(_json.dumps(state), encoding="utf-8")
        os.replace(tmp, _BLOCK_FILE)
    except Exception:
        pass


def _mark_blocked(account_id: str | None = None) -> None:
    """Start the cooldown: for the whole Mac and, when known, for that account."""
    now = time.time()
    until = now + _BLOCK_COOLDOWN_S
    state = _load_state()
    state["global_until"] = max(state["global_until"], until)
    state["accounts"] = {k: v for k, v in state["accounts"].items() if v > now}
    if account_id and valid_account_id(account_id):
        state["accounts"][account_id] = until
    _save_state(state)


def _block_cooldown_left(account_id: str | None = None) -> float:
    """Seconds left of the global cooldown or, if longer, of this account's. 0 when none."""
    state = _load_state()
    until = state["global_until"]
    if account_id:
        until = max(until, state["accounts"].get(account_id, 0.0))
    return max(0.0, until - time.time())


def _migrate_legacy_block() -> None:
    """Carry an active cooldown from the old one-number file into the new state (called at startup)."""
    try:
        legacy = float(_LEGACY_BLOCK_FILE.read_text().strip())
    except Exception:
        return
    state = _load_state()
    if legacy > max(time.time(), state["global_until"]):
        state["global_until"] = legacy
        _save_state(state)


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


async def _careful_reveal(page, *, full_domain: str, on_stage=None) -> bool:
    """Один прохід до форми email. Клікає лише відомі data-testid, ніколи соцмережі."""
    email_btn = "[data-testid='auth-select-type--login-email']"
    switch_btn = "[data-testid='auth-select-type--register-switch']"
    header_btn = "[data-testid='header--login-button']"
    for step in range(4):
        if await _careful_blocked(page):
            print("[login] БЛОКУВАННЯ сайтом: нічого не роблю", flush=True)
            return False
        if await _captcha_on_page(page):
            print("[login] капча на сторінці: не чіпаю, чекаю людину", flush=True)
            _emit(on_stage, "waiting_human", "captcha")
            return False
        _emit(on_stage, "gates")
        try:
            await agent._dismiss_gates(page, full_domain)
        except Exception:
            pass
        if await _careful_country(page, full_domain):
            _emit(on_stage, "switching", "country")
        if await _careful_email_form_visible(page):
            print("[login] форма email відкрита", flush=True)
            _emit(on_stage, "email_form")
            return True
        if await _careful_visible(page, email_btn):
            if await _careful_click(page, email_btn):
                print("[login] клік: e-mail", flush=True)
                _emit(on_stage, "switching", "email_button")
                try:
                    await page.locator(_LOGIN_EMAIL_SEL[0]).first.wait_for(
                        state="visible", timeout=8000
                    )
                except Exception:
                    pass
        elif await _careful_visible(page, switch_btn):
            if await _careful_click(page, switch_btn):
                print("[login] клік: Se connecter (перемикач)", flush=True)
                _emit(on_stage, "switching", "login_switch")
                try:
                    await page.wait_for_url("**/member/login/**", timeout=10000)
                except Exception:
                    pass
        elif await _careful_visible(page, header_btn):
            if await _careful_click(page, header_btn):
                print("[login] клік: Se connecter (хедер)", flush=True)
                _emit(on_stage, "switching", "header_button")
        await _careful_pause(page)
    visible = await _careful_email_form_visible(page)
    if visible:
        _emit(on_stage, "email_form")
    return visible


@app.post("/v1/pay/{checkout_id}", response_model=PayResponse)
async def pay_checkout(
    checkout_id: str,
    payload: PayRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> PayResponse:
    _verify_secret(x_mac_agent_secret)
    if not 1 <= len(checkout_id) <= 128:
        return PayResponse(ok=False, code="not_ready", message="Невірний checkout_id. Pay не натиснуто.")
    return await agent.pay(checkout_id, payload)


# --- Keepalive (A6) ---------------------------------------------------------------------------
# session/check for every acct-* profile, one after another, 30-90 s apart. No clicks beyond what
# session/check does (it closes cookie/country gates). Stops at the first block or challenge.
# The log has profile names and result codes only.

_PROFILE_NAME_RE = re.compile(r"acct-([A-Za-z0-9_-]{1,40})-(vinted\.[a-z.]{2,10})")
_KEEPALIVE_STOP_CODES = {"blocked", "datadome_challenge"}
_KEEPALIVE: dict = {"running": False, "started_at": 0, "finished_at": 0, "results": []}
_KEEPALIVE_TASKS: set = set()


def _list_profiles() -> list[tuple[str, str]]:
    """(account_id, domain) of every acct-* profile directory, sorted by name."""
    try:
        names = sorted(p.name for p in _profiles_root().iterdir() if p.is_dir())
    except Exception:
        return []
    out: list[tuple[str, str]] = []
    for name in names:
        match = _PROFILE_NAME_RE.fullmatch(name)
        if match and valid_account_id(match.group(1)) and normalize_domain(match.group(2)) == match.group(2):
            out.append((match.group(1), match.group(2)))
    return out


def _keepalive_pause_s() -> float:
    low = _env_float("MAC_AGENT_KEEPALIVE_PAUSE_MIN_S", 30.0, 0.0)
    high = _env_float("MAC_AGENT_KEEPALIVE_PAUSE_MAX_S", 90.0, 0.0)
    return random.uniform(min(low, high), max(low, high))


async def _run_keepalive() -> list[dict]:
    results: list[dict] = []
    first = True
    for account_id, domain in _keepalive_targets():
        if _block_cooldown_left() > 0:
            results.append({"profile": "*", "code": "blocked"})
            print("[keepalive] cooldown після блокування: зупиняюсь, Chrome не відкриваю", flush=True)
            break
        name = profile_name(account_id, domain)
        if _block_cooldown_left(account_id) > 0:
            results.append({"profile": name, "code": "blocked"})
            continue
        if not first:
            await asyncio.sleep(_keepalive_pause_s())
        first = False
        response = await _check_session_impl(SessionCheckRequest(account_id=account_id, domain=domain))
        results.append({"profile": name, "code": response.code})
        print(f"[keepalive] {name} -> {response.code}", flush=True)
        if response.code in _KEEPALIVE_STOP_CODES:
            break
    return results


async def _keepalive_body() -> None:
    try:
        _KEEPALIVE["results"] = await _run_keepalive()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[keepalive] помилка: {type(exc).__name__}", flush=True)
        _KEEPALIVE["results"] = [{"profile": "*", "code": "error"}]
    finally:
        _KEEPALIVE.update(running=False, finished_at=int(time.time()))


def _start_keepalive() -> bool:
    """Start one run in the background. False if a run is already going."""
    if _KEEPALIVE["running"]:
        return False
    _KEEPALIVE.update(running=True, started_at=int(time.time()), results=[])
    task = asyncio.get_running_loop().create_task(_keepalive_body())
    _KEEPALIVE_TASKS.add(task)
    task.add_done_callback(_KEEPALIVE_TASKS.discard)
    return True


async def _keepalive_scheduler() -> None:
    hours = _env_float("MAC_AGENT_KEEPALIVE_H", 24.0, 0.0)
    if hours <= 0:
        return
    await asyncio.sleep(_env_float("MAC_AGENT_KEEPALIVE_FIRST_S", 300.0, 0.0))
    while True:
        _start_keepalive()
        await asyncio.sleep(hours * 3600)


@app.post("/v1/keepalive")
async def keepalive_start(x_mac_agent_secret: str | None = Header(default=None)) -> dict:
    """Start a keepalive run now (in the background). Poll GET /v1/keepalive/status."""
    _verify_secret(x_mac_agent_secret)
    started = _start_keepalive()
    return {"started": started, "running": bool(_KEEPALIVE["running"]), "profiles": len(_list_profiles())}


@app.get("/v1/keepalive/status")
async def keepalive_status(x_mac_agent_secret: str | None = Header(default=None)) -> dict:
    _verify_secret(x_mac_agent_secret)
    return {**_KEEPALIVE, "results": list(_KEEPALIVE["results"])}


@app.post("/v1/profile/delete", response_model=ProfileDeleteResponse)
async def profile_delete(
    payload: ProfileDeleteRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> ProfileDeleteResponse:
    _verify_secret(x_mac_agent_secret)
    return await agent.delete_profile(payload)


@app.post("/v1/cancel/{checkout_id}")
async def cancel_checkout(
    checkout_id: str,
    x_mac_agent_secret: str | None = Header(default=None),
) -> dict[str, bool]:
    _verify_secret(x_mac_agent_secret)
    return {"cancelled": await agent.cancel(checkout_id)}


@app.post("/v1/ebay/prepare", response_model=PrepareResponse)
async def ebay_prepare_route(
    payload: PrepareRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> PrepareResponse:
    _verify_secret(x_mac_agent_secret)
    from checkout.ebay_agent import ebay_prepare

    return await ebay_prepare(agent, payload)


@app.post("/v1/ebay/pay/{checkout_id}", response_model=PayResponse)
async def ebay_pay_route(
    checkout_id: str,
    payload: PayRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> PayResponse:
    _verify_secret(x_mac_agent_secret)
    from checkout.ebay_agent import ebay_pay

    return await ebay_pay(agent, checkout_id, payload)


@app.post("/v1/ebay/session/check", response_model=SessionCheckResponse)
async def ebay_session_check_route(
    payload: SessionCheckRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> SessionCheckResponse:
    _verify_secret(x_mac_agent_secret)
    from checkout.ebay_agent import ebay_session_check

    return await ebay_session_check(agent, payload.account_id, payload.domain)


class EbayLoginRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=40)
    domain: str = Field(min_length=4, max_length=40)
    email: str = Field(default="", max_length=254)
    password: str = Field(default="", max_length=256)


@app.post("/v1/ebay/login", response_model=SessionCheckResponse)
async def ebay_login_route(
    payload: EbayLoginRequest,
    x_mac_agent_secret: str | None = Header(default=None),
) -> SessionCheckResponse:
    _verify_secret(x_mac_agent_secret)
    from checkout.ebay_agent import ebay_login

    return await ebay_login(
        agent,
        payload.account_id,
        payload.domain,
        email=payload.email,
        password=payload.password,
    )


def main() -> None:
    import uvicorn

    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    _migrate_legacy_block()
    if not os.getenv("MAC_AGENT_SECRET", "").strip():
        print(
            "[WARN] MAC_AGENT_SECRET is not set in .env; requests to the agent will be rejected.",
            flush=True,
        )
    print(
        f"[proxy] Vinted agent proxy: {_safe_proxy_label(_resolve_agent_proxy_url())}",
        flush=True,
    )
    print(
        f"[pay] ALLOW_PAY={'1' if _pay_allowed() else '0'} DRY={'1' if _pay_dry() else '0'} "
        "(клік можливий лише при ALLOW_PAY=1 і явному DRY=0)",
        flush=True,
    )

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
