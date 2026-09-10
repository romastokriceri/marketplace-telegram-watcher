import asyncio
import logging
import re
import time
from typing import List
from urllib.parse import urljoin, urlparse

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

CATEGORY_BAD = re.compile(
    r"wg-zimmer|gewerbeimmobilien|garagen|stellpl[aä]tze|"
    r"h[aä]user\s*zum\s*(kauf|mieten)|grundst[uü]cke|ferienwohnung",
    re.IGNORECASE,
)

PETS_KEYWORDS = re.compile(
    r"haustiere?\s*(erlaubt|willkommen|ok|nach\s*absprache)|"
    r"pets?\s*(allowed|welcome|ok)|"
    r"tiere?\s*(erlaubt|willkommen|ok|nach\s*absprache)|"
    r"tierfreundlich",
    re.IGNORECASE,
)
PETS_FORBIDDEN = re.compile(
    r"keine?\s*haustiere?|no\s*pets?|tiere?\s*(nicht\s*erlaubt|verboten)",
    re.IGNORECASE,
)

PETS_ALLOWED = "✅ Дозволено"
PETS_FORBIDDEN_LABEL = "❌ Заборонено"
PETS_UNKNOWN = "❓ Не вказано"


def _slugify(keywords: list[str]) -> str:
    text = " ".join(keywords).strip().lower()
    text = re.sub(r"[^a-z0-9äöüß\s-]", "", text)
    text = re.sub(r"\s+", "-", text)
    return text or "suche"


def build_search_url(keywords: list[str], price_min: float | None, price_max: float | None) -> str:
    slug = _slugify(keywords)
    lo = "" if price_min is None else str(int(price_min))
    hi = "" if price_max is None else str(int(price_max))
    if price_min is not None or price_max is not None:
        return f"{BASE_URL}/s-{slug}/preis:{lo}:{hi}/k0"
    return f"{BASE_URL}/s-{slug}/k0"


def _normalize_url(raw_url: str) -> str:
    """Приймає посилання як є (з усіма фільтрами користувача), лише
    перевіряє, що це дійсно kleinanzeigen.de."""
    parsed = urlparse(raw_url)
    if "kleinanzeigen.de" not in parsed.netloc:
        raise ValueError(f"Not a kleinanzeigen.de URL: {raw_url}")
    return raw_url


def _resolve_item_url(href: str) -> str | None:
    """Будує абсолютне посилання на конкретне оголошення й ВІДКИДАЄ його,
    якщо результат не є сторінкою оголошення (а не головною/каталогом) —
    саме звідси раніше бралась кнопка на головну сторінку замість товару."""
    if not href or href.strip() in ("", "#", "/"):
        return None

    url = urljoin(BASE_URL, href)
    parsed = urlparse(url)

    if "kleinanzeigen.de" not in parsed.netloc:
        return None
    if "/s-anzeige/" not in parsed.path:
        # це не сторінка конкретного оголошення (могло дозбиратись до
        # головної/категорії) — краще пропустити item, ніж постити биту кнопку
        return None
    return url


def _detect_pets(text: str) -> str:
    if PETS_FORBIDDEN.search(text):
        return PETS_FORBIDDEN_LABEL
    if PETS_KEYWORDS.search(text):
        return PETS_ALLOWED
    return PETS_UNKNOWN


class KleinanzeigenParser(Parser):
    def __init__(self, retries: int = 3):
        self.retries = retries

    async def fetch(
        self,
        keywords: list[str] | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        url: str | None = None,
    ) -> List[Item]:
        """Якщо переданий готовий url (з усіма фільтрами користувача) —
        використовуємо його напряму. Інакше — стара поведінка на основі
        keywords/price для сумісності зі старими watches."""
        if url:
            search_url = _normalize_url(url)
        else:
            search_url = build_search_url(keywords or [], price_min, price_max)
        return await asyncio.to_thread(self._fetch_sync, search_url)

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
        skipped_bad_url = 0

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

                item_url = _resolve_item_url(href)
                if item_url is None:
                    skipped_bad_url += 1
                    continue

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
                        url=item_url,
                        image_url=image_url,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Kleinanzeigen: skip item due to parsing error: %s", exc)

        if skipped_bad_url:
            logger.warning(
                "Kleinanzeigen: skipped %s items with unresolved/home-page link", skipped_bad_url
            )
        logger.info("Kleinanzeigen: found %s ads", len(items))
        return items

    async def fetch_detail(self, item: Item) -> Item:
        """Заходить на сторінку оголошення й доповнює item категорією
        (is_apartment) та статусом тварин (pets_allowed). Викликається
        планувальником лише для НОВИХ (ще не бачених) оголошень."""
        html = await asyncio.to_thread(self._fetch_page_detail, item.url)
        if not html:
            item.is_apartment = True   # немає даних — не блокуємо консервативно
            item.pets_allowed = PETS_UNKNOWN
            return item

        soup = BeautifulSoup(html, "html.parser")

        crumb = soup.select_one(".breadcrump-list, [data-testid='breadcrumb']")
        crumb_text = crumb.get_text(" ", strip=True) if crumb else ""
        item.is_apartment = not CATEGORY_BAD.search(crumb_text)

        full_text = soup.get_text(" ", strip=True)
        item.pets_allowed = _detect_pets(full_text)

        return item

    def _fetch_page_detail(self, url: str) -> str | None:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20) as client:
            for attempt in range(1, 3):
                try:
                    response = client.get(url)
                except httpx.RequestError as exc:
                    logger.warning("Kleinanzeigen detail request error for %s: %s", url, exc)
                    time.sleep(5)
                    continue
                if response.status_code == 200:
                    return response.text
                if response.status_code in (403, 429, 503):
                    time.sleep(10 * attempt)
                    continue
                logger.warning("Kleinanzeigen detail unexpected status %s for %s", response.status_code, url)
        return None

    @staticmethod
    def _extract_price(price_raw: str) -> float:
        digits = re.sub(r"[^\d]", "", price_raw)
        return float(digits) if digits else 0.0