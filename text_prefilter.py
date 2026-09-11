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

# 11.09.2026: сигнали "це не окремий товар, а лот/бандл з десятків речей"
# ("Gros lot ... et autres", "Konvolut", "job lot", "plus de 20
# accessoires"). Спостереження: watch на конкретний товар (напр. Wii
# Sports Resort) матчив ВСІ свої keyword_tokens усередині назви такого
# лоту й одразу йшов у впевнений accept — хоча шуканий товар там міг бути
# лише одним з 20+ інших предметів. Це НЕ проблема BLOCKLIST_WORDS (лот
# сам по собі не "сміття" — там дійсно може бути шуканий товар), тому
# сюди його додавати не варто: додавання "nintendo" в BLOCKLIST_WORDS
# заблокувало б і легітимні одиночні Nintendo-лоти для watches, які
# саме Nintendo й шукають. Правильніше — не довіряти "впевненому" accept
# для лотів і віддати рішення фото/AI-етапу (None), а не блокувати
# наосліп за брендом.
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

# "plus de 20 accessoires", "+15 pieces", "30 teile" — числівник (від 2
# цифр, щоб не зловити "2 controllers" як окремий нормальний товар) одразу
# перед словом-одиницею лоту. Не намагається бути вичерпним — доповнюй за
# спостереженнями, як і BLOCKLIST_WORDS.
_QUANTITY_PATTERN = re.compile(
    r"\+?\d{2,}\s*(accessoires?|pi[e]ces?|items?|teile|stuck|pieces?)"
)


def _normalize(text: str) -> str:
    """Нижній регістр + прибирання діакритики, щоб варіанти з умлаутами/
    наголосами не вислизали від порівняння токенів."""
    text = text.lower()
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r"[a-zа-яіїєґ0-9]+", _normalize(text)))


def _looks_like_bundle(normalized_title: str) -> bool:
    """True, якщо назва містить явний сигнал лоту/бандлу з багатьох
    речей — тоді повний keyword-збіг більше не має бути автоматичним
    accept (див. коментар над BUNDLE_SIGNAL_WORDS вище)."""
    if any(word in normalized_title for word in BUNDLE_SIGNAL_WORDS):
        return True
    return bool(_QUANTITY_PATTERN.search(normalized_title))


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
        # 11.09.2026: повний збіг keyword'ів у назві лоту/бандлу (див.
        # BUNDLE_SIGNAL_WORDS) — це вже не "впевнено той товар", шуканий
        # товар може бути одним із десятків інших у купі. Не блокуємо
        # (лот може виявитись і легітимним), просто не довіряємо
        # "впевненому" accept і пускаємо далі на фото/AI перевірку.
        if _looks_like_bundle(normalized_title):
            return None
        return True

    return None
