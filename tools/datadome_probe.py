"""Headed local-Mac probe for a Vinted item page.

This tool intentionally does not click Buy, Pay, or any checkout control. It
only establishes whether a buyer's local Chrome profile can open an item page
without a hard DataDome/Cloudflare challenge.

Run on the buyer's Mac, never on the datacenter server:
    python tools/datadome_probe.py https://www.vinted.de/items/...
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse


SUPPORTED_HOSTS = {
    "vinted.de": "de",
    "vinted.fr": "fr",
    "vinted.co.uk": "uk",
    "vinted.com": "us",
    "vinted.es": "es",
    "vinted.it": "it",
    "vinted.pl": "pl",
}
BUY_SELECTORS = (
    "[data-testid='item-buy-button']",
    "[data-testid='buy-now-button']",
    "[data-testid='item-sidebar-buy-button']",
    "button[data-testid*='buy']",
    "a[data-testid*='buy']",
    "button:has-text('Buy')",
    "button:has-text('Kaufen')",
    "button:has-text('Acheter')",
    "button:has-text('Comprar')",
    "button:has-text('Acquista')",
    "button:has-text('Kup teraz')",
)
HARD_CHALLENGE_NEEDLES = (
    "geo.captcha",
    "cf-challenge",
    "challenge-platform",
    "please verify you are a human",
    "unusual traffic",
    "captcha-delivery.com",
    "dd.prod.captcha-delivery",
    "just a moment",
    "checking your browser",
    "access denied",
)


def _domain_from_url(item_url: str) -> str | None:
    parsed = urlparse(item_url)
    if parsed.scheme != "https":
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return SUPPORTED_HOSTS.get(host)


def _validate_environment() -> list[str]:
    """Validate only settings this local, no-purchase probe actually uses.

    The HTTP agent URL and shared secret belong to the later Mac-agent phase.
    Requiring them here made it impossible to establish the prerequisite
    DataDome result before that agent existed.
    """
    errors: list[str] = []
    mode = os.getenv("CHECKOUT_MODE", "").strip()
    if mode and mode != "local_playwright":
        errors.append("CHECKOUT_MODE must be local_playwright when set")
    return errors


def _looks_like_hard_challenge(html: str) -> bool:
    lower = (html or "").lower()
    if 'data-testid="item-buy-button"' in lower or "product-item-id-" in lower:
        return False
    return any(needle in lower for needle in HARD_CHALLENGE_NEEDLES) or (
        len(lower) < 8_000 and "datadome" in lower and "captcha" in lower
    )


async def _first_visible(page) -> str | None:
    for selector in BUY_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.is_visible(timeout=1_500):
                return selector
        except Exception:
            continue
    return None


def _write_report(
    *, result: str, item_url: str, domain: str, detail: str, screenshot: Path | None
) -> Path:
    report = Path("reports/probe.md")
    report.parent.mkdir(parents=True, exist_ok=True)
    time = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    safe_url = f"https://{urlparse(item_url).netloc}{urlparse(item_url).path}"
    image = str(screenshot) if screenshot else "not captured"
    report.write_text(
        "# Vinted local DataDome probe\n\n"
        f"- Time: {time}\n"
        f"- Result: **{result}**\n"
        f"- Domain: `{domain}`\n"
        f"- Item: `{safe_url}`\n"
        f"- Detail: {detail}\n"
        f"- Screenshot: `{image}`\n\n"
        "This probe did not click Buy, Pay, or a checkout action.\n",
        encoding="utf-8",
    )
    return report


async def probe(item_url: str) -> int:
    errors = _validate_environment()
    domain = _domain_from_url(item_url)
    if domain is None:
        print("BLOCKED: item URL must be an HTTPS URL on a supported Vinted domain.")
        return 2
    if errors:
        print("BLOCKED: " + "; ".join(errors))
        return 2

    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("BLOCKED: Playwright is not installed. Run: python -m pip install playwright")
        return 2

    profile_dir = Path.home() / "vinted-profiles" / domain
    shots_dir = Path("logs/shots")
    shots_dir.mkdir(parents=True, exist_ok=True)
    screenshot = shots_dir / f"datadome_probe_{domain}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    result = "BLOCKED"
    detail = "unknown"
    try:
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                channel="chrome",
                headless=False,
                viewport={"width": 1440, "height": 1000},
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                response = await page.goto(item_url, wait_until="domcontentloaded", timeout=20_000)
                html = await page.content()
                await page.screenshot(path=str(screenshot), full_page=False)
                status = getattr(response, "status", None)
                if _looks_like_hard_challenge(html):
                    detail = f"hard challenge detected (HTTP {status or 'unknown'})"
                elif status in {401, 403}:
                    detail = f"HTTP {status}; treated as blocked"
                else:
                    buy_selector = await _first_visible(page)
                    if buy_selector:
                        result = "OK"
                        detail = f"Buy control visible: {buy_selector} (HTTP {status or 'unknown'})"
                    else:
                        detail = f"no challenge, but Buy control is not visible (HTTP {status or 'unknown'})"
            finally:
                await context.close()
    except Exception as exc:
        detail = f"browser probe failed: {type(exc).__name__}"

    report = _write_report(
        result=result,
        item_url=item_url,
        domain=domain,
        detail=detail,
        screenshot=screenshot if screenshot.is_file() else None,
    )
    print(f"{result}: {detail}")
    print(f"Report: {report}")
    return 0 if result == "OK" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe a Vinted item from headed local Chrome without checkout actions.")
    parser.add_argument("item_url", help="Test Vinted item URL; no purchase actions are performed")
    return asyncio.run(probe(parser.parse_args().item_url))


if __name__ == "__main__":
    raise SystemExit(main())
