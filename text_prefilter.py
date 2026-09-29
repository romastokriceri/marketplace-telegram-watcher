"""
Локальний текстовий пре-фільтр релевантності — рахується миттєво і без
жодного мережевого запиту (на відміну від AI filter/CLIP), тож іде
ПЕРШИМ, найдешевшим етапом конвеєра: text -> photo (CLIP) -> AI.

Навіщо: платформний пошук (Vinted/Kleinanzeigen) сам по собі досить
"дірявий" — за ключовими словами в видачу регулярно потрапляють товари
лише з частковим текстовим збігом (дитячі версії того ж бренду/товару,
одяг з принтом-назвою, колекційні картки із зображенням товару тощо),
які очевидно не є шуканим товаром. Це видно вже за самою назвою
оголошення — тож відсіюється тут найдешевше, ще до фото-пре-фільтра й
тим паче до лімітованого vision-LLM.

BLOCKLIST_WORDS — керований список "сміттєвих" підрядків (реальні
спостереження власника бота: дитячі товари, одяг, колекційні картки
регулярно проходять повз пошук). Список НАВМИСНЕ короткий і явний, без
спроби вгадати наперед усе можливе сміття для будь-якого watch — його
варто доповнювати вручну за фактичними спостереженнями, а не
намагатись зробити один "розумний" список на всі випадки.
"""
from __future__ import annotations

import re
import unicodedata

# 13.09.2026 (false_pass / false_reject паки):
# - "baby" ПРИБРАНО з глобального hard-block: назви MLP/LPS часто містять
#   Baby Buttons / baby newborn / Baby Bright — це сам товар, не "дитяче сміття".
# - "card"/"karte" більше не substring (ламало Postcard Pets); лише \bcard\b.
# - MERCH_* відсікає футболки/сумки з принтом MLP, які раніше проходили
#   text auto-accept бо keywords були в назві.
# - BOOKS_* / JUNK_DOLL_* — книги та класичні/старі/звичайні дитячі ляльки
#   (не Monster High / Bratz / MLP figure).

BLOCKLIST_WORDS: list[str] = [
    "scam",
    "kinderwagen",
]

# Підрядки, які НЕ ріжемо, якщо в назві є контекст колекційної фігурки
# (інакше "Doll Removable Clothes" / "Kinderspielzeug MLP" → False до AI).
COLLECTIBLE_SOFT_BLOCK_SUBSTRINGS: list[str] = [
    "clothes",
    "clothing",
    "kleidung",
]

# Цілі слова: kids/kinder — soft при toy-context; інакше hard-reject.
COLLECTIBLE_SOFT_BLOCK_WORDS: list[str] = [
    "kids",
    "kinder",
]

# Цілі слова (word-boundary) — trading cards + книги.
BLOCKLIST_WORD_BOUNDARIES: list[str] = [
    "card",
    "cards",
    "karte",
    "karten",
    "book",
    "books",
    "buch",
    "bucher",
    "roman",
    "novels",
    "novel",
    "paperback",
    "hardcover",
    "guidebook",
    "bilderbuch",
    "kinderbuch",
    "livre",
    "libros",
    "libro",
    "manga",
]

# Одяг/мерч з принтом персонажа — false_pass: "Süßes T-shirt my little pony",
# "Plush Shoulder Bag Fluttershy", шапка/гаманець LPS/MH.
# Hard-reject на text-етапі (навіть якщо всі keywords у назві).
MERCH_BLOCKLIST_WORDS: list[str] = [
    "t-shirt",
    "tshirt",
    "t shirt",
    "hoodie",
    "pullover",
    "sweatshirt",
    "shoulder bag",
    "umbrella",
    "phone case",
    "hulle",
    "bonnet",
    "beanie",
    "casquette",
    "mutze",
    "muetze",
    "muts",
    "wallet",
    "portafoglio",
    "portefeuille",
    "porte-monnaie",
    "porte monnaie",
    "portemonnaie",
    "geldborse",
    "geldboerse",
    "purse",
    "handbag",
]

# Класичні / антикварні / звичайні дитячі ляльки (не fashion-line типу MH/Bratz).
# Навмисно НЕ блокуємо голе "doll"/"puppe" — інакше відсіються "Monster High doll".
JUNK_DOLL_PHRASES: list[str] = [
    "porcelain doll",
    "porzellanpuppe",
    "porzellan puppe",
    "china doll",
    "bisque doll",
    "antique doll",
    "antike puppe",
    "classic doll",
    "klassische puppe",
    "klassische puppen",
    "old doll",
    "alte puppe",
    "alte puppen",
    "rag doll",
    "stoffpuppe",
    "baby doll",
    "babypuppe",
    "babyborn",
    "baby born",
    "baby-born",
    "kinderpuppe",
    "kinderpuppen",
    "children doll",
    "childrens doll",
    "kids doll",
    "toddler doll",
    "stehpuppe",
    "weichpuppe",
    "puppenhaus",
    "doll house",
    "dollhouse",
    "doll house miniature",
]

# Контекст іграшок/фігурок: якщо є — не блокуємо за "card", коли це
# аксесуар до LPS ("with pink case and card"), а не TCG.
TOY_CONTEXT_WORDS: list[str] = [
    "pony",
    "mlp",
    "figurine",
    "figur",
    "figure",
    "lps",
    "pet shop",
    "littlest",
    "hasbro",
    "barbie",
    "bratz",
    "monster high",
    "doll",
    "cutie mark",
    "sunset shimmer",
    "equestria",
    "freaky fusion",
    "ever after high",
    "my little pony",
]

# 11.09.2026: сигнали "це не окремий товар, а лот/бандл з десятків речей"
BUNDLE_SIGNAL_WORDS: list[str] = [
    "lot",
    "joblot",
    "job lot",
    "bundle",
    "konvolut",
    "sammlung",
    "wholesale",
    "et autres",
    "und mehr",
    "u.a.",
    "diverse",
    "mixed lot",
]

_QUANTITY_PATTERN = re.compile(
    r"\+?\d{2,}\s*(accessoires?|pi[e]ces?|items?|teile|stuck|pieces?)"
)

_WORD_BOUNDARY_RES = {
    word: re.compile(rf"\b{re.escape(word)}\b")
    for word in BLOCKLIST_WORD_BOUNDARIES
}

_SOFT_WORD_RES = {
    word: re.compile(rf"\b{re.escape(word)}\b")
    for word in COLLECTIBLE_SOFT_BLOCK_WORDS
}


def _normalize(text: str) -> str:
    """Нижній регістр + прибирання діакритики, щоб варіанти з умлаутами/
    наголосами не вислизали від порівняння токенів."""
    text = text.lower()
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-zа-яіїєґ0-9]+", _normalize(text)))


def _looks_like_bundle(normalized_title: str) -> bool:
    if any(word in normalized_title for word in BUNDLE_SIGNAL_WORDS):
        return True
    return bool(_QUANTITY_PATTERN.search(normalized_title))


def _has_toy_context(normalized_title: str) -> bool:
    return any(word in normalized_title for word in TOY_CONTEXT_WORDS)


def _has_merch_signal(normalized_title: str) -> bool:
    return any(word in normalized_title for word in MERCH_BLOCKLIST_WORDS)


def _has_junk_doll_signal(normalized_title: str) -> bool:
    return any(phrase in normalized_title for phrase in JUNK_DOLL_PHRASES)


def _blocklist_hit(normalized_title: str) -> bool:
    toyish = _has_toy_context(normalized_title)

    if any(word in normalized_title for word in BLOCKLIST_WORDS):
        return True

    for word in COLLECTIBLE_SOFT_BLOCK_SUBSTRINGS:
        if word in normalized_title and not toyish:
            return True

    for word, pattern in _SOFT_WORD_RES.items():
        if pattern.search(normalized_title) and not toyish:
            return True

    if _has_merch_signal(normalized_title):
        return True
    if _has_junk_doll_signal(normalized_title):
        return True
    for word, pattern in _WORD_BOUNDARY_RES.items():
        if not pattern.search(normalized_title):
            continue
        # LPS "… with card" / фігурки з карткою-аксесуаром — не TCG.
        if word in {"card", "cards", "karte", "karten"} and toyish:
            continue
        return True
    return False

def text_verdict(title: str, keywords: list[str]) -> bool | None:
    """Шар 1 (евристика). Мета: зняти навантаження з AI.

    False = сміття / нульовий збіг по багатослівних keywords → reject, без AI.
    True  = усі keywords у назві, не бандл → accept, без AI.
    None  = спірно (частковий збіг / бандл / короткий тег) → шар 2 / AI.
    """
    if not title:
        return None

    normalized_title = _normalize(title)

    if _blocklist_hit(normalized_title):
        return False

    title_tokens = _tokenize(title)
    keyword_tokens = _tokenize(" ".join(keywords))
    if not keyword_tokens:
        return None

    overlap = keyword_tokens & title_tokens

    # Усі ключові слова в назві — дешевий accept (бандл лишаємо спірним).
    if keyword_tokens <= title_tokens:
        if _looks_like_bundle(normalized_title):
            return None
        return True

    # Жодного збігу при ≥2 keywords — зазвичай reject.
    # Але з toy-context («Ml sunset shimmer…» під watch my/little/pony) —
    # віддаємо на AI/allow-list, не ріжемо в нуль.
    if not overlap and len(keyword_tokens) >= 2:
        if _has_toy_context(normalized_title):
            return None
        return False

    # Частковий збіг — найспірніші лоти → далі на CLIP/AI.
    return None
