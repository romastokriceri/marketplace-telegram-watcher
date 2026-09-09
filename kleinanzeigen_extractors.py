"""
Self-healing діагностика CSS-селекторів для Kleinanzeigen.

Архітектурно віддзеркалює vinted_extractors.py (FIELD_STRATEGIES ->
extract_field -> diagnose_field -> verify_proposed_path ->
create_pending_extractor -> approve_pending_extractor), але з двома
свідомими відмінностями:

1. Кандидат-селектор шукається ЕВРИСТИКОЮ, без виклику AI. Простір
   валідних кандидатів вузький (елемент з ціною / текстом опису), на
   відміну від довільної JSON-структури Vinted, де без LLM не обійтись.
2. PENDING_KA_EXTRACTORS — ОКРЕМИЙ від vinted_extractors.PENDING_EXTRACTORS
   словник. Обидва - плоскі in-memory dict без прив'язки до платформи
   в самому record'і (лише "field": "price"/"description"), тож якби
   стор був спільний, "price" від Kleinanzeigen і "price" від Vinted
   колізили б у has_recent_pending(). Розділення стору - найпростіший
   спосіб цього уникнути без міграції db.py.

Ця версія - єдине джерело правди для PRICE_SELECTOR/DESCRIPTION_SELECTORS:
kleinanzeigen_parser.py імпортує МОДУЛЬ (не окремі імена) і викликає
extract_price()/extract_description() звідси, щоб approve_pending_ka_extractor()
одразу впливав на живий парсинг.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

PRICE_RE = re.compile(r"\d[\d.,]*\s?€")
LINE_THROUGH_TOKEN = "line-through"
DESCRIPTION_HINT_RE = re.compile(r"descr|content", re.IGNORECASE)

# --- живі стратегії (аналог FIELD_STRATEGIES) ---
# Для price - ОДИН активний селектор картки пошуку (на відміну від
# Vinted, тут немає сенсу в списку альтернатив: селектор або актуальний,
# або ні). Підтверджено живою діагностикою 10.09.2026.
PRICE_SELECTOR = "p.text-title3.font-strong:not(.line-through)"

# Для description - впорядкований fallback-ланцюжок; перший елемент,
# що дав непорожній текст, і є результатом. Теж підтверджено 10.09.2026.
DESCRIPTION_SELECTORS: list[str] = [
    "#viewad-description-text",
    "meta[property='og:description']",
    "meta[name='description']",
]


def extract_price(card_html: str) -> float:
    """card_html: raw HTML однієї картки оголошення (str(el))."""
    soup = BeautifulSoup(card_html, "html.parser")
    el = soup.select_one(PRICE_SELECTOR)
    if el is None:
        return 0.0
    digits = re.sub(r"[^\d]", "", el.get_text(strip=True))
    return float(digits) if digits else 0.0


def extract_description(detail_html_or_soup: str | BeautifulSoup) -> str:
    """detail_html_or_soup: HTML сторінки оголошення (рядок або вже
    розпарсений BeautifulSoup)."""
    soup = (
        detail_html_or_soup
        if isinstance(detail_html_or_soup, BeautifulSoup)
        else BeautifulSoup(detail_html_or_soup, "html.parser")
    )
    for selector in DESCRIPTION_SELECTORS:
        el = soup.select_one(selector)
        if el is None:
            continue
        text = (
            (el.get("content") or "").strip()
            if el.name == "meta"
            else el.get_text(" ", strip=True)
        )
        if text:
            return text
    return ""


# --- евристична діагностика кандидатів ---

@dataclass
class FieldDiagnosis:
    field: str
    old_selector: str
    new_selector: str | None
    matched_fail: int
    total_fail: int
    sample_values: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.new_selector is not None and self.matched_fail > 0


def _selector_for(tag: Tag) -> str:
    classes = tag.get("class") or []
    if not classes:
        return tag.name
    return tag.name + "." + ".".join(classes)


def _is_crossed_out(tag: Tag) -> bool:
    classes = tag.get("class") or []
    return any(LINE_THROUGH_TOKEN in c for c in classes)


def diagnose_price_selector(
    fail_html_samples: list[str], old_selector: str = PRICE_SELECTOR
) -> FieldDiagnosis:
    """fail_html_samples: raw HTML карток (str(el)), для яких
    extract_price() поточним PRICE_SELECTOR повернув 0.0."""
    candidates: Counter[str] = Counter()
    sample_values: list[str] = []

    for html in fail_html_samples:
        soup = BeautifulSoup(html, "html.parser")
        for text_node in soup.find_all(string=PRICE_RE):
            tag = text_node.parent
            if tag is None or _is_crossed_out(tag):
                continue
            candidates[_selector_for(tag)] += 1
            if len(sample_values) < 5:
                sample_values.append(text_node.strip())

    if not candidates:
        return FieldDiagnosis("price", old_selector, None, 0, len(fail_html_samples), sample_values)

    best_selector, count = candidates.most_common(1)[0]
    return FieldDiagnosis("price", old_selector, best_selector, count, len(fail_html_samples), sample_values)


def verify_price_selector(
    selector: str, html_samples: list[str], min_success_ratio: float = 0.8
) -> tuple[bool, float, list[str]]:
    """Застосовує кандидата до семплів (зазвичай усі картки з нічної
    вибірки, а не тільки fail) і рахує частку позитивних цін."""
    errors: list[str] = []
    ok = 0
    for html in html_samples:
        soup = BeautifulSoup(html, "html.parser")
        el = soup.select_one(selector)
        if el is None:
            continue
        digits = re.sub(r"[^\d]", "", el.get_text(strip=True))
        if digits and float(digits) > 0:
            ok += 1

    ratio = ok / len(html_samples) if html_samples else 0.0
    if ratio < min_success_ratio:
        errors.append(
            f"only {ok}/{len(html_samples)} samples parsed to a positive price "
            f"(selector={selector!r}, ratio={ratio:.0%} < {min_success_ratio:.0%})"
        )
    return (not errors, ratio, errors)


def diagnose_description_selector(fail_html_samples: list[str]) -> FieldDiagnosis:
    """Викликається лише коли ВЕСЬ ланцюжок DESCRIPTION_SELECTORS не дав
    тексту на жодному фейл-семплі. Шукає контейнер з id/class ~
    'descr'/'content' з найбільшим обсягом тексту."""
    candidates: Counter[str] = Counter()
    sample_values: list[str] = []
    old_selector = " | ".join(DESCRIPTION_SELECTORS)

    for html in fail_html_samples:
        soup = BeautifulSoup(html, "html.parser")
        best_tag: Tag | None = None
        best_len = 0
        for tag in soup.find_all(True):
            ident = " ".join([tag.get("id", ""), " ".join(tag.get("class") or [])])
            if not DESCRIPTION_HINT_RE.search(ident):
                continue
            text_len = len(tag.get_text(strip=True))
            if text_len > best_len:
                best_tag, best_len = tag, text_len
        if best_tag is not None and best_len > 20:
            selector = f"#{best_tag['id']}" if best_tag.get("id") else _selector_for(best_tag)
            candidates[selector] += 1
            if len(sample_values) < 3:
                sample_values.append(best_tag.get_text(" ", strip=True)[:120])

    if not candidates:
        return FieldDiagnosis("description", old_selector, None, 0, len(fail_html_samples), sample_values)

    best_selector, count = candidates.most_common(1)[0]
    return FieldDiagnosis("description", old_selector, best_selector, count, len(fail_html_samples), sample_values)


# --- pending proposals (окремий стор від vinted_extractors.PENDING_EXTRACTORS) ---

@dataclass(frozen=True)
class KaVerifyResult:
    ok: bool
    ratio: float
    errors: list[str]


@dataclass(frozen=True)
class PendingKaExtractor:
    id: str
    field: str  # "price" | "description"
    old_selector: str
    new_selector: str
    verify: KaVerifyResult
    sample_values: list[str]
    created_at: float


PENDING_KA_EXTRACTORS: dict[str, PendingKaExtractor] = {}
DEFAULT_PENDING_TTL_SECONDS = 24 * 60 * 60  # 24 год, як у Vinted


def purge_expired_ka_pending(ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS) -> list[str]:
    now = time.time()
    expired = [pid for pid, p in PENDING_KA_EXTRACTORS.items() if now - p.created_at >= ttl_seconds]
    for pid in expired:
        PENDING_KA_EXTRACTORS.pop(pid, None)
    return expired


def has_recent_ka_pending(
    field_name: str, ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS
) -> PendingKaExtractor | None:
    now = time.time()
    for pending in PENDING_KA_EXTRACTORS.values():
        if pending.field == field_name and now - pending.created_at < ttl_seconds:
            return pending
    return None


def create_pending_ka_extractor(
    field_name: str,
    old_selector: str,
    new_selector: str,
    verify: KaVerifyResult,
    sample_values: list[str],
) -> PendingKaExtractor:
    purge_expired_ka_pending()
    pending = PendingKaExtractor(
        id=uuid.uuid4().hex[:8],
        field=field_name,
        old_selector=old_selector,
        new_selector=new_selector,
        verify=verify,
        sample_values=sample_values,
        created_at=time.time(),
    )
    PENDING_KA_EXTRACTORS[pending.id] = pending
    return pending


def approve_pending_ka_extractor(pending_id: str) -> PendingKaExtractor | None:
    """Застосовує пропозицію: для price - підміняє PRICE_SELECTOR, для
    description - вставляє новий селектор ПЕРШИМ у fallback-ланцюжок
    (старі лишаються як запасні, раптом розмітка ще відкотиться)."""
    global PRICE_SELECTOR
    pending = PENDING_KA_EXTRACTORS.pop(pending_id, None)
    if pending is None:
        return None
    if pending.field == "price":
        PRICE_SELECTOR = pending.new_selector
    elif pending.field == "description":
        if pending.new_selector in DESCRIPTION_SELECTORS:
            DESCRIPTION_SELECTORS.remove(pending.new_selector)
        DESCRIPTION_SELECTORS.insert(0, pending.new_selector)
    return pending
