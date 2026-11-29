"""Self-healing CSS/DOM селектори для каталогу й сторінки поста Vinted.

Архітектурно віддзеркалює ``kleinanzeigen_extractors.py`` і
``vinted_checkout_selectors.py``:
- Єдине джерело правди для селекторів каталогу, картки продавця на сторінці поста
  (/items/{id}) та віку відгуків у профілі (/member/{id}).
- Нічна діагностика (``nightly_extractors.py``) відкриває реальну видачу й пост,
  перевіряє селектори, у разі поломки знаходить нового кандидата, верифікує на
  семплах і шле адміну ``/approve_extractor <id>``.
- Після затвердження селектори зберігаються у JSON-файлі (за замовчуванням
  ``data/vinted_dom_selectors.json``), щоб переживати перезапуски.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

DEFAULT_SELECTORS_STATE_PATH = "data/vinted_dom_selectors.json"
DEFAULT_PENDING_TTL_SECONDS = 24 * 60 * 60

_RATING_OUT_OF_5_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(?:/|out\s+of|of|von|sur|de|su|z)\s*5\b",
    re.IGNORECASE,
)
_REVIEW_COUNT_RE = re.compile(
    r"^\s*\(?(\d{1,6})\)?\s*(?:reviews?|bewertungen?|évaluations?|avis|valoraciones?|recensioni|opinii)?\s*$",
    re.IGNORECASE,
)
_MEMBER_HREF_RE = re.compile(r"/member/(\d+)(?:-([A-Za-z0-9._-]+))?")

# Актуальні живі селектори (підтверджені на www.vinted.de 28.11.2026)
DEFAULT_CATALOG_SELECTORS: dict[str, list[str]] = {
    "catalog_card": [
        "[data-testid^='product-item-id-']:not([data-testid*='--'])",
        "[data-testid='grid-item']",
    ],
    "catalog_link": [
        "a[data-testid$='--overlay-link']",
        "a[href*='/items/']",
    ],
    "catalog_price": [
        "[data-testid$='--price-text']",
    ],
    "catalog_image": [
        "img[data-testid$='--image--img']",
        "img",
    ],
}

DEFAULT_SELLER_SELECTORS: dict[str, list[str]] = {
    "item_seller_link": [
        "a[href*='/member/']:has([data-testid='profile-username'])",
        "a.web_ui__Cell__cell[href*='/member/']",
        "a[href*='/member/']",
    ],
    "item_seller_username": [
        "a[href*='/member/'] [data-testid='profile-username']",
        "[data-testid='profile-username']",
    ],
    "item_seller_rating": [
        "a[href*='/member/'] [role='group'][aria-label]",
        "div.web_ui__Rating__rating[aria-label]",
        "[role='group'][aria-label*='5']",
        "[data-testid*='rating'][aria-label]",
        "[aria-label*='of 5']",
        "[aria-label*='von 5']",
        "[aria-label*='sur 5']",
    ],
    "item_seller_feedback_count": [
        "a[href*='/member/'] .web_ui__Rating__label",
        "div.web_ui__Rating__rating .web_ui__Rating__label",
        "[data-testid='rating-button'] .web_ui__Rating__label",
        ".web_ui__Rating__label",
        "[data-testid*='rating']",
    ],
    "item_upload_date": [
        "[data-testid='item-attributes-upload_date']",
        "[data-testid*='upload_date']",
    ],
    "member_feedback_age": [
        "[data-testid='feedback-item'] [data-testid='feedback-item--subtitle']",
    ],
}

CATALOG_SELECTORS: dict[str, list[str]] = {
    k: list(v) for k, v in DEFAULT_CATALOG_SELECTORS.items()
}
SELLER_SELECTORS: dict[str, list[str]] = {
    k: list(v) for k, v in DEFAULT_SELLER_SELECTORS.items()
}


def _state_path() -> str:
    return os.getenv("VINTED_DOM_SELECTORS_PATH", DEFAULT_SELECTORS_STATE_PATH).strip()


def load_persisted_selectors() -> None:
    path_str = _state_path()
    if not path_str:
        return
    p = Path(path_str)
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        logger.debug("Could not load persisted Vinted DOM selectors from %s", p, exc_info=True)
        return
    if not isinstance(data, dict):
        return
    for target, key in ((CATALOG_SELECTORS, "catalog"), (SELLER_SELECTORS, "seller")):
        block = data.get(key)
        if isinstance(block, dict):
            for field_name, sels in block.items():
                if field_name in target and isinstance(sels, list):
                    clean = [str(s).strip() for s in sels if isinstance(s, str) and s.strip()]
                    if clean:
                        target[field_name] = clean


def save_persisted_selectors() -> None:
    path_str = _state_path()
    if not path_str:
        return
    p = Path(path_str)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "catalog": CATALOG_SELECTORS,
            "seller": SELLER_SELECTORS,
        }
        p.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.debug("Could not persist Vinted DOM selectors to %s", p, exc_info=True)


load_persisted_selectors()


def _as_soup(html_or_soup: str | BeautifulSoup) -> BeautifulSoup:
    if isinstance(html_or_soup, BeautifulSoup):
        return html_or_soup
    return BeautifulSoup(html_or_soup or "", "html.parser")


def _select_first(soup: BeautifulSoup, selectors: list[str]) -> tuple[Tag | None, str | None]:
    for sel in selectors:
        try:
            el = soup.select_one(sel)
        except Exception:
            continue
        if el is not None:
            return el, sel
    return None, None


def _parse_rating_from_element(el: Tag) -> float | None:
    for raw in (el.get("aria-label"), el.get("title"), el.get_text(" ", strip=True)):
        if not raw:
            continue
        m = _RATING_OUT_OF_5_RE.search(str(raw))
        if m:
            try:
                val = float(m.group(1).replace(",", "."))
                if 0.0 <= val <= 5.0:
                    return val
            except ValueError:
                continue
    return None


def _parse_feedback_count_from_element(el: Tag) -> int | None:
    txt = el.get_text(" ", strip=True)
    if not txt:
        return None
    m = _REVIEW_COUNT_RE.match(txt)
    if m:
        return int(m.group(1))
    m_any = re.search(
        r"\((\d{1,6})\)|(\d{1,6})\s*(?:reviews?|bewertungen?|évaluations?|avis|valoraciones?|recensioni|opinii)",
        txt,
        re.IGNORECASE,
    )
    if m_any:
        raw = m_any.group(1) or m_any.group(2)
        return int(raw)
    return None


def extract_item_seller_dom(html_or_soup: str | BeautifulSoup) -> dict[str, Any]:
    """Витягує дані продавця зі сторінки поста (/items/{id}) за SELLER_SELECTORS."""
    soup = _as_soup(html_or_soup)
    user: dict[str, Any] = {}

    link_el, _ = _select_first(soup, SELLER_SELECTORS["item_seller_link"])
    if link_el is not None:
        href = str(link_el.get("href") or "")
        m = _MEMBER_HREF_RE.search(href)
        if m:
            user["id"] = int(m.group(1))
            if m.group(2):
                user["login"] = m.group(2)

    uname_el, _ = _select_first(soup, SELLER_SELECTORS["item_seller_username"])
    if uname_el is not None:
        uname = uname_el.get_text(" ", strip=True)
        if uname:
            user["login"] = uname

    rating_el, _ = _select_first(soup, SELLER_SELECTORS["item_seller_rating"])
    if rating_el is not None:
        rating = _parse_rating_from_element(rating_el)
        if rating is not None:
            user["rating"] = rating

    fb_el, _ = _select_first(soup, SELLER_SELECTORS["item_seller_feedback_count"])
    if fb_el is not None:
        count = _parse_feedback_count_from_element(fb_el)
        if count is not None:
            user["feedback_count"] = count

    # Якщо рейтинг не знайдено або знайдено зірки без лейблу відгуків, але є aria-label без відгуків
    if "feedback_count" not in user and rating_el is not None:
        lbl = rating_el.select_one(".web_ui__Rating__label")
        if lbl is not None:
            count = _parse_feedback_count_from_element(lbl)
            if count is not None:
                user["feedback_count"] = count

    return user


def extract_seller_field(html_or_soup: str | BeautifulSoup, field_name: str) -> Any:
    """Перевіряє конкретне поле продавця на HTML сторінки поста."""
    soup = _as_soup(html_or_soup)
    selectors = SELLER_SELECTORS.get(field_name, [])
    if field_name == "item_seller_link":
        el, _ = _select_first(soup, selectors)
        if el is None:
            return None
        href = str(el.get("href") or "")
        return href if _MEMBER_HREF_RE.search(href) else None
    if field_name == "item_seller_username":
        el, _ = _select_first(soup, selectors)
        return el.get_text(" ", strip=True) if el and el.get_text(strip=True) else None
    if field_name == "item_seller_rating":
        el, _ = _select_first(soup, selectors)
        return _parse_rating_from_element(el) if el is not None else None
    if field_name == "item_seller_feedback_count":
        el, _ = _select_first(soup, selectors)
        return _parse_feedback_count_from_element(el) if el is not None else None
    if field_name == "item_upload_date":
        el, _ = _select_first(soup, selectors)
        return el.get_text(" ", strip=True) if el and el.get_text(strip=True) else None
    return None


@dataclass(frozen=True)
class SelectorProbeRow:
    field: str
    ok: bool
    matched_selector: str | None
    sample_value: Any


def verify_catalog_html_selectors(html: str) -> list[SelectorProbeRow]:
    """Перевіряє селектори сторінки каталогу (/catalog?...)."""
    soup = _as_soup(html)
    results: list[SelectorProbeRow] = []

    card_el, card_sel = _select_first(soup, CATALOG_SELECTORS["catalog_card"])
    cards = soup.select(card_sel) if card_sel else []
    results.append(
        SelectorProbeRow(
            field="catalog_card",
            ok=bool(cards),
            matched_selector=card_sel,
            sample_value=len(cards),
        )
    )

    scope = card_el if card_el is not None else soup
    for field_name in ("catalog_link", "catalog_price", "catalog_image"):
        el, sel = _select_first(scope, CATALOG_SELECTORS[field_name])
        val: Any = None
        if el is not None:
            if field_name == "catalog_link":
                val = el.get("href")
            elif field_name == "catalog_image":
                val = el.get("src")
            else:
                val = el.get_text(" ", strip=True)
        results.append(
            SelectorProbeRow(
                field=field_name,
                ok=bool(val),
                matched_selector=sel,
                sample_value=val,
            )
        )
    return results


def verify_item_seller_html_selectors(html: str) -> list[SelectorProbeRow]:
    """Перевіряє селектори сторінки поста (/items/{id}) для блоку продавця."""
    soup = _as_soup(html)
    results: list[SelectorProbeRow] = []
    for field_name in (
        "item_seller_link",
        "item_seller_username",
        "item_seller_rating",
        "item_seller_feedback_count",
        "item_upload_date",
    ):
        el, sel = _select_first(soup, SELLER_SELECTORS[field_name])
        val = extract_seller_field(soup, field_name)
        results.append(
            SelectorProbeRow(
                field=field_name,
                ok=val is not None and val != "",
                matched_selector=sel if val is not None else None,
                sample_value=val,
            )
        )
    return results


# --- Евристична діагностика та self-healing (як у kleinanzeigen_extractors.py) ---

@dataclass(frozen=True)
class DomVerifyResult:
    ok: bool
    ratio: float
    errors: list[str]


@dataclass(frozen=True)
class DomFieldDiagnosis:
    field: str
    old_selector: str
    new_selector: str | None
    matched_fail: int
    total_fail: int
    sample_values: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PendingVintedDomSelector:
    id: str
    field: str
    old_selector: str
    new_selector: str
    verify: DomVerifyResult
    sample_values: list[str]
    created_at: float


PENDING_VINTED_DOM_SELECTORS: dict[str, PendingVintedDomSelector] = {}


def _css_selector_for(tag: Tag) -> str:
    tid = tag.get("data-testid")
    if tid:
        return f"{tag.name}[data-testid='{tid}']"
    role = tag.get("role")
    classes = [c for c in (tag.get("class") or []) if c]
    if classes:
        return f"{tag.name}." + ".".join(classes[:3])
    if role:
        return f"{tag.name}[role='{role}']"
    return tag.name


def diagnose_item_seller_selector(
    field_name: str,
    fail_htmls: list[str],
) -> DomFieldDiagnosis:
    """Шукає новий CSS-селектор на сторінках постів, де старий ланцюжок зламався."""
    old_selector = " | ".join(SELLER_SELECTORS.get(field_name, []))
    candidates: Counter[str] = Counter()
    samples: list[str] = []

    for html in fail_htmls:
        soup = _as_soup(html)
        if field_name == "item_seller_link":
            for a in soup.find_all("a", href=_MEMBER_HREF_RE):
                txt = a.get_text(" ", strip=True)
                if not txt:
                    continue
                sel = "a[href*='/member/']"
                cls = [c for c in (a.get("class") or []) if c]
                if cls:
                    sel = f"a.{'.'.join(cls[:2])}[href*='/member/']"
                candidates[sel] += 1
                if len(samples) < 5:
                    samples.append(str(a.get("href") or ""))
                break
        elif field_name == "item_seller_username":
            seller_a, _ = _select_first(soup, SELLER_SELECTORS["item_seller_link"])
            scope = seller_a if seller_a is not None else soup
            for el in scope.find_all(["span", "div", "h1", "h2", "p"]):
                txt = el.get_text(" ", strip=True)
                if not txt or len(txt) > 40 or _RATING_OUT_OF_5_RE.search(txt):
                    continue
                if el.get("data-testid") or el.get("class"):
                    candidates[_css_selector_for(el)] += 1
                    if len(samples) < 5:
                        samples.append(txt)
                    break
        elif field_name == "item_seller_rating":
            for el in soup.find_all(attrs={"aria-label": _RATING_OUT_OF_5_RE}):
                sel = _css_selector_for(el)
                if el.get("aria-label"):
                    sel += "[aria-label]"
                candidates[sel] += 1
                if len(samples) < 5:
                    samples.append(str(el.get("aria-label") or ""))
                break
        elif field_name == "item_seller_feedback_count":
            rating_el, _ = _select_first(soup, SELLER_SELECTORS["item_seller_rating"])
            scope = rating_el if rating_el is not None else soup
            for el in scope.find_all(["div", "span", "p"]):
                if el.find(["div", "span", "p"]):
                    continue
                cnt = _parse_feedback_count_from_element(el)
                if cnt is not None:
                    candidates[_css_selector_for(el)] += 1
                    if len(samples) < 5:
                        samples.append(el.get_text(" ", strip=True))
                    break
        elif field_name == "item_upload_date":
            for el in soup.find_all(attrs={"data-testid": re.compile(r"upload", re.I)}):
                txt = el.get_text(" ", strip=True)
                if txt and len(txt) <= 80 and re.search(r"\d", txt):
                    candidates[_css_selector_for(el)] += 1
                    if len(samples) < 5:
                        samples.append(txt)
                    break

    if not candidates:
        return DomFieldDiagnosis(field_name, old_selector, None, 0, len(fail_htmls), samples)

    best_sel, count = candidates.most_common(1)[0]
    return DomFieldDiagnosis(field_name, old_selector, best_sel, count, len(fail_htmls), samples)


def verify_item_seller_selector(
    field_name: str,
    selector: str,
    html_samples: list[str],
    min_success_ratio: float = 0.7,
) -> DomVerifyResult:
    errors: list[str] = []
    ok_count = 0
    for html in html_samples:
        soup = _as_soup(html)
        try:
            el = soup.select_one(selector)
        except Exception:
            continue
        if el is None:
            continue
        if field_name == "item_seller_link":
            if _MEMBER_HREF_RE.search(str(el.get("href") or "")):
                ok_count += 1
        elif field_name == "item_seller_username":
            if el.get_text(" ", strip=True):
                ok_count += 1
        elif field_name == "item_seller_rating":
            if _parse_rating_from_element(el) is not None:
                ok_count += 1
        elif field_name == "item_seller_feedback_count":
            if _parse_feedback_count_from_element(el) is not None:
                ok_count += 1
        elif field_name == "item_upload_date":
            if el.get_text(" ", strip=True) and re.search(r"\d", el.get_text(" ", strip=True)):
                ok_count += 1

    ratio = ok_count / len(html_samples) if html_samples else 0.0
    if ratio < min_success_ratio:
        errors.append(
            f"only {ok_count}/{len(html_samples)} samples matched "
            f"(selector={selector!r}, ratio={ratio:.0%} < {min_success_ratio:.0%})"
        )
    return DomVerifyResult(ok=not errors, ratio=ratio, errors=errors)


def purge_expired_dom_pending(ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS) -> list[str]:
    now = time.time()
    expired = [
        pid
        for pid, p in PENDING_VINTED_DOM_SELECTORS.items()
        if now - p.created_at >= ttl_seconds
    ]
    for pid in expired:
        PENDING_VINTED_DOM_SELECTORS.pop(pid, None)
    return expired


def has_recent_dom_pending(
    field_name: str, ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS
) -> PendingVintedDomSelector | None:
    now = time.time()
    for p in PENDING_VINTED_DOM_SELECTORS.values():
        if p.field == field_name and now - p.created_at < ttl_seconds:
            return p
    return None


def create_pending_dom_selector(
    field_name: str,
    old_selector: str,
    new_selector: str,
    verify: DomVerifyResult,
    sample_values: list[str],
) -> PendingVintedDomSelector:
    purge_expired_dom_pending()
    pending = PendingVintedDomSelector(
        id=uuid.uuid4().hex[:8],
        field=field_name,
        old_selector=old_selector,
        new_selector=new_selector,
        verify=verify,
        sample_values=sample_values,
        created_at=time.time(),
    )
    PENDING_VINTED_DOM_SELECTORS[pending.id] = pending
    return pending


def approve_pending_dom_selector(pending_id: str) -> PendingVintedDomSelector | None:
    pending = PENDING_VINTED_DOM_SELECTORS.pop(pending_id, None)
    if pending is None:
        return None
    target = (
        CATALOG_SELECTORS
        if pending.field in CATALOG_SELECTORS
        else SELLER_SELECTORS
    )
    sels = target.setdefault(pending.field, [])
    if pending.new_selector in sels:
        sels.remove(pending.new_selector)
    sels.insert(0, pending.new_selector)
    save_persisted_selectors()
    return pending
