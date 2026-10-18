"""Long-lived Playwright contexts for Vinted checkout.

The normal catalog parser may stay stateless. Checkout is different: Vinted
can render Buy/Pay as a same-page modal, so closing the browser would destroy
the only usable state. This manager keeps one persistent context per buyer and
region, with a short-lived pending checkout that can be confirmed from
Telegram.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


def _truthy(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _profile_root() -> Path:
    raw = os.getenv(
        "VINTED_BROWSER_PROFILE_DIR", "data/vinted_browser_profiles"
    ).strip()
    return Path(raw or "data/vinted_browser_profiles")


def profile_key(chat_id: int, domain: str) -> str:
    safe_domain = re.sub(r"[^a-z0-9_-]+", "_", (domain or "de").lower())
    return f"{int(chat_id)}_{safe_domain}"


def _read_storage_state(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as state_file:
            state = json.load(state_file)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Не вдалося прочитати Vinted session state: {exc}") from exc
    if not isinstance(state, dict):
        raise RuntimeError("Vinted session state має некоректний формат.")
    return state


def _local_storage_init_script(origins: list[dict]) -> str:
    values: dict[str, dict[str, str]] = {}
    for entry in origins:
        if not isinstance(entry, dict):
            continue
        origin = entry.get("origin")
        items = entry.get("localStorage") or []
        if not isinstance(origin, str) or not isinstance(items, list):
            continue
        values[origin] = {
            str(item["name"]): str(item.get("value", ""))
            for item in items
            if isinstance(item, dict) and item.get("name") is not None
        }
    serialized = json.dumps(values, ensure_ascii=True)
    return (
        "(() => { const state = "
        + serialized
        + "; const values = state[location.origin]; "
        "if (!values) return; for (const [key, value] of Object.entries(values)) "
        "localStorage.setItem(key, value); })();"
    )


def checkout_ttl_seconds() -> float:
    try:
        minutes = float(os.getenv("VINTED_CHECKOUT_TTL_MINUTES", "15"))
    except ValueError:
        minutes = 15.0
    return max(60.0, minutes * 60.0)


@dataclass
class BrowserProfile:
    key: str
    context: object
    playwright: object
    proxy_url: str | None
    user_data_dir: Path
    created_at: float = field(default_factory=time.time)


@dataclass
class PendingCheckout:
    checkout_id: str
    profile_key: str
    chat_id: int
    domain: str
    item_url: str
    page: object
    pay_selector: str
    created_at: float = field(default_factory=time.time)
    payment_clicked: bool = False
    pay_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class VintedBrowserManager:
    def __init__(self) -> None:
        self._profiles: dict[str, BrowserProfile] = {}
        self._pending: dict[str, PendingCheckout] = {}
        self._guard = asyncio.Lock()

    async def open_page(
        self,
        *,
        chat_id: int,
        domain: str,
        storage_state_path: str,
        proxy_config: dict | None,
        proxy_url: str | None,
    ) -> tuple[BrowserProfile, object]:
        """Return a page from a persistent profile, creating it if needed."""
        key = profile_key(chat_id, domain)
        async with self._guard:
            profile = self._profiles.get(key)
            if profile is not None and not profile.context.is_closed():
                return profile, await profile.context.new_page()

            if profile is not None:
                await self._close_profile_locked(key)

            try:
                from playwright.async_api import async_playwright
            except ImportError:
                raise RuntimeError(
                    "playwright не встановлений (pip install playwright && "
                    "playwright install chromium)."
                )

            user_data_dir = _profile_root() / key
            user_data_dir.mkdir(parents=True, exist_ok=True)
            playwright = await async_playwright().start()
            try:
                storage_state = _read_storage_state(storage_state_path)
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(user_data_dir),
                    headless=_truthy("VINTED_BROWSER_HEADLESS", "1"),
                    proxy=proxy_config,
                    viewport={"width": 1440, "height": 1000},
                )
                cookies = storage_state.get("cookies") or []
                if cookies:
                    await context.add_cookies(cookies)
                origins = storage_state.get("origins") or []
                if origins:
                    await context.add_init_script(_local_storage_init_script(origins))
            except Exception:
                if "context" in locals():
                    await context.close()
                await playwright.stop()
                raise

            profile = BrowserProfile(
                key=key,
                context=context,
                playwright=playwright,
                proxy_url=proxy_url,
                user_data_dir=user_data_dir,
            )
            self._profiles[key] = profile
            page = await context.new_page()
            logger.info(
                "Vinted persistent browser ready profile=%s headless=%s proxy=%s",
                key,
                _truthy("VINTED_BROWSER_HEADLESS", "1"),
                (proxy_url or "none").split("@")[-1],
            )
            return profile, page

    def has_pending_for_profile(self, key: str) -> bool:
        self._expire_pending()
        return any(p.profile_key == key for p in self._pending.values())

    def add_pending(
        self,
        *,
        checkout_id: str,
        profile: BrowserProfile,
        chat_id: int,
        domain: str,
        item_url: str,
        page: object,
        pay_selector: str,
    ) -> PendingCheckout:
        self._expire_pending()
        pending = PendingCheckout(
            checkout_id=str(checkout_id),
            profile_key=profile.key,
            chat_id=int(chat_id),
            domain=domain,
            item_url=item_url,
            page=page,
            pay_selector=pay_selector,
        )
        self._pending[pending.checkout_id] = pending
        logger.info(
            "Vinted checkout parked checkout_id=%s profile=%s url=%s",
            pending.checkout_id,
            profile.key,
            page.url,
        )
        return pending

    def get_pending(self, checkout_id: str) -> PendingCheckout | None:
        self._expire_pending()
        return self._pending.get(str(checkout_id))

    def remove_pending(self, checkout_id: str) -> None:
        self._pending.pop(str(checkout_id), None)

    async def cancel_pending(self, checkout_id: str) -> None:
        pending = self._pending.pop(str(checkout_id), None)
        if pending is None:
            return
        try:
            await pending.page.close()
        except Exception:
            logger.debug("Could not close cancelled checkout %s", checkout_id, exc_info=True)

    async def discard_profile(self, key: str) -> None:
        async with self._guard:
            await self._close_profile_locked(key)
            for checkout_id, pending in list(self._pending.items()):
                if pending.profile_key == key:
                    self._pending.pop(checkout_id, None)

    async def _close_profile_locked(self, key: str) -> None:
        profile = self._profiles.pop(key, None)
        if profile is None:
            return
        try:
            await profile.context.close()
        except Exception:
            logger.debug("Could not close Vinted persistent context %s", key, exc_info=True)
        try:
            await profile.playwright.stop()
        except Exception:
            logger.debug("Could not stop Playwright %s", key, exc_info=True)

    def _expire_pending(self) -> None:
        now = time.time()
        for checkout_id, pending in list(self._pending.items()):
            if now - pending.created_at > checkout_ttl_seconds():
                self._pending.pop(checkout_id, None)
                try:
                    asyncio.create_task(pending.page.close())
                except Exception:
                    pass
                logger.info("Expired Vinted checkout checkout_id=%s", checkout_id)

    async def close_all(self) -> None:
        async with self._guard:
            for key in list(self._profiles):
                await self._close_profile_locked(key)
            self._pending.clear()


_MANAGER: VintedBrowserManager | None = None


def get_manager() -> VintedBrowserManager:
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = VintedBrowserManager()
    return _MANAGER


async def close_all() -> None:
    if _MANAGER is not None:
        await _MANAGER.close_all()


async def check_runtime() -> None:
    """Check the same persistent-context mode used by checkout on this host."""
    if not _truthy("VINTED_PERSISTENT_BROWSER", "1"):
        return
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright Python package is missing. Install requirements.txt."
        ) from exc

    playwright = await async_playwright().start()
    context = None
    try:
        with tempfile.TemporaryDirectory(
            prefix="vinted-playwright-check-"
        ) as profile_dir:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                headless=_truthy("VINTED_BROWSER_HEADLESS", "1"),
                viewport={"width": 800, "height": 600},
            )
            await context.close()
            context = None
    except Exception as exc:
        raise RuntimeError(
            "Playwright persistent Chromium cannot start. Install Chromium with: "
            "python -m playwright install chromium"
        ) from exc
    finally:
        if context is not None:
            await context.close()
        await playwright.stop()
