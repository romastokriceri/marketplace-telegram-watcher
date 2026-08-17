import asyncio
import logging
import re
import time
from typing import List
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from base import Item, Parser

logger = logging.getLogger(__name__)

BASE_URL = "https://www.kleinanzeigen.de"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def _slugify(keywords: list[str]) -> str:
    text = " ".join(keywords).strip().lower()
    text = re.sub(r"[^a-z0-9äöüß\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    return text or "suche"


def build_search_url(keywords: list[str], price_min: float | None, price_max: float | None) -> str:
    """Формат підтверджений реальними прикладами Kleinanzeigen:
    /s-<keyword-slug>/preis:<min>:<max>/k0
    """
    slug = _slugify(keywords)
    lo = "" if price_min is None else str(int(price_min))
    hi = "" if price_max is None else str(int(price_max))
    if price_min is not None or price_max is not None:
        return f"{BASE_URL}/s-{slug}/preis:{lo}:{hi}/k0"
    return f"{BASE_URL}/s-{slug}/k0"


class KleinanzeigenParser(Parser):
    def __init__(self, retries: int = 3):
        self.retries = retries

    async def fetch(
        self,
        keywords: list[str],
        price_min: float | None = None,
        price_max: float | None = None,
    ) -> List[Item]:
        url = build_search_url(keywords, price_min, price_max)
        return await asyncio.to_thread(self._fetch_sync, url)

    def _fetch_sync(self, url: str) -> List[Item]:
        html = self._fetch_page(url)
        if not html:
            return []
        return self._parse_listings(html)

    def _fetch_page(self, url: str) -> str | None:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=25) as client:
            for attempt in range(1, self.retries + 1):
                try:
                    response = client.get(url)
                except httpx.RequestError as exc:
                    logger.error("Kleinanzeigen request error for %s: %s", url, exc)
                    time.sleep(8)
                    continue

                if response.status_code == 200:
                    return response.text

                if response.status_code == 429:
                    wait = 60 * attempt
                    logger.warning("Kleinanzeigen rate limit, waiting %ss", wait)
                    time.sleep(wait)
                    continue

                if response.status_code in (403, 503):
                    wait = 15 * attempt
                    logger.warning(
                        "Kleinanzeigen blocked (%s), retry in %ss", response.status_code, wait
                    )
                    time.sleep(wait)
                    continue

                logger.error("Kleinanzeigen unexpected status %s for %s", response.status_code, url)

        return None

    def _parse_listings(self, html: str) -> List[Item]:
        soup = BeautifulSoup(html, "html.parser")
        items: List[Item] = []

        elements = soup.select("article.aditem, li.aditem")
        if not elements:
            elements = soup.select("[data-adid]")

        for el in elements:
            try:
                nested = el.select_one("[data-adid]")
                ad_id = el.get("data-adid") or el.get("data-id") or (nested.get("data-adid") if nested else "")
                if not ad_id:
                    continue

                title_el = el.select_one(".ellipsis, .aditem-main--middle--headline, h2 a")
                title = title_el.get_text(strip=True) if title_el else "-"

                price_el = el.select_one(".aditem-main--middle--price-shipping--price, .price")
                price_raw = price_el.get_text(strip=True) if price_el else ""
                price = self._extract_price(price_raw)

                link_el = el.select_one("a[href*='/s-anzeige/']")
                if not link_el:
                    continue
                href = link_el.get("href", "")
                if not href:
                    continue
                url = urljoin(BASE_URL, href)

                img_el = el.select_one("img")
                image_url = ""
                if img_el:
                    image_url = img_el.get("src") or img_el.get("data-src") or ""

                items.append(
                    Item(
                        platform="kleinanzeigen",
                        item_id=str(ad_id),
                        title=title,
                        price=price,
                        currency="EUR",
                        url=url,
                        image_url=image_url,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Kleinanzeigen: skip item due to parsing error: %s", exc)

        logger.info("Kleinanzeigen: found %s ads", len(items))
        return items

    @staticmethod
    def _extract_price(price_raw: str) -> float:
        digits = re.sub(r"[^\d]", "", price_raw)
        return float(digits) if digits else 0.0
