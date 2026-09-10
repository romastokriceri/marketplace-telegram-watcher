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

# 10.09.2026: стартовий список. Редагуй за спостереженнями — свідомо не
# намагаюсь вгадати все можливе сміття наперед, лише те, що вже реально
# заважало (дитячі товари/одяг/колекційні картки в скоупі).
BLOCKLIST_WORDS: list[str] = [
    "scam",
    "card",
    "cards",
    "karte",
    "karten",
    "clothes",
    "clothing",
    "kleidung",
    "kids",
    "kinder",
    "kinderwagen",
    "baby",
]


def _normalize(text: str) -> str:
    """Нижній регістр + прибирання діакритики, щоб варіанти з умлаутами/
    наголосами не вислизали від порівняння токенів."""
    text = text.lower()
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-zа-яіїєґ0-9]+", _normalize(text)))


def text_verdict(title: str, keywords: list[str]) -> bool | None:
    """None = непереконливо (немає ні явного сміття, ні впевненого
    повного збігу за ключовими словами) — падає далі на фото-пре-фільтр
    /AI, як і раніше, жодних додаткових витрат тут не заощаджує, але й
    не блокує.

    False = у назві є "сміттєве" слово з BLOCKLIST_WORDS — впевнений
    reject без жодного подальшого виклику (ні фото, ні AI).

    True = ВСІ ключові слова (як окремі слова) присутні в назві, і
    жодного сміттєвого слова немає — впевнений accept, теж без
    подальших витрат на фото/AI.
    """
    if not title:
        return None

    normalized_title = _normalize(title)

    # Підрядок, а не порівняння токенів: німецькі складені слова
    # (Kinderfahrrad, Kinderwagen, Kinderkleidung) зливаються в один
    # токен і НЕ зловилися б точним збігом "kinder" == "kinderfahrrad".
    if any(word in normalized_title for word in BLOCKLIST_WORDS):
        return False

    title_tokens = _tokenize(title)
    keyword_tokens = _tokenize(" ".join(keywords))
    if not keyword_tokens:
        return None

    if keyword_tokens <= title_tokens:
        return True

    return None
