import logging
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

OMNIROUTER_BASE_URL = "https://omnirouter.li/v1"

# ──────────────────────────────────────────────────────────────────────
# Детерміністичний прешар категорій — спрацьовує ДО виклику AI.
#
# Категорії нижче — це ПОВНІ, безумовні бани за правилами власника
# (зафіксовано 2026-09-15): плюшеві іграшки, одяг (включно з дитячим),
# книги/друковані видання/відео, меблі та будиночки для ляльок, а також
# однозначний мерч (постери / trading cards / art print). Це банимо за
# назвою тут, а не лишаємо на AI, з двох причин:
#   1) економія запитів до OmniRouter;
#   2) детермінізм: слабкі :free vision-моделі іноді помиляються.
#
# Список свідомо КОНСЕРВАТИВНИЙ: без голих "clothes"/"shoes"/"dress"/"top"/
# "card"/"print" — вони легітимно зустрічаються в назвах комплектів ляльок
# або дають хибні збіги (SD card, fingerprint).
BANNED_KEYWORDS: dict[str, tuple[str, ...]] = {
    "плюш": (
        "plush",
        "plushie",
        "plüsch",
        "pluesch",
        "kuscheltier",
        "stofftier",
        "stuffed animal",
        "peluche",
        "peluches",
        # м'яка іграшка навіть під брендом ("My little pony teddy")
        "teddy",
        "soft toy",
        "knuffel",
    ),
    "одяг": (
        "t-shirt",
        "tshirt",
        "jeans",
        "bikini",
        "hoodie",
        "pullover",
        "jacke",
        "kleid",
        "hose",
        "pyjama",
        "romper",
        "onesie",
        # сукні/спідниці людини ("My little pony dress", "babydoll dress");
        # вбрання ляльки в описах іде як "Clothes/Outfit", не "dress"
        "dress",
        "robe",
        "skirt",
        "jupe",
    ),
    # Взуття людини під брендом іграшки. "shoes" свідомо НЕ тут —
    # воно легітимне у "Doll ... Clothes Shoes Accessories".
    "взуття": (
        "trainers",
        "sneakers",
        "sandals",
        "sandalen",
        "boots",
        "botte",
        "bottes",
        "slippers",
        "chaussures",
        "schuhe",
        "wedge",
        "high-top",
        "footwear",
        "stiefel",
        "baskets",
    ),
    # Сумки/рюкзаки/гаманці — аксесуар, не іграшка, навіть з брендом.
    "сумки": (
        "handbag",
        "sac à main",
        "sac a main",
        "borsa",
        "backpack",
        "rucksack",
        "tote bag",
        "shoulder bag",
        "purse",
        "wallet",
        "geldbörse",
        "geldboerse",
        "portafoglio",
        "portefeuille",
        "porte-monnaie",
        "porte monnaie",
        "portemonnaie",
    ),
    # Шапки/головні убори з логотипом бренду — мерч, не фігурка.
    "шапки": (
        "bonnet",
        "beanie",
        "casquette",
        "mütze",
        "muetze",
        "muts",
        "baseball cap",
        "snapback",
    ),
    # Дозволена ЛИШЕ Switch; решта консолей/ігор Nintendo — бан.
    "нінтендо_не_switch": (
        "wii",
        "gamecube",
        "game cube",
        "nes game",
        "super nintendo",
        "snes",
        "game boy",
        "gameboy",
        "nintendo ds",
        "nintendo 3ds",
        "game & watch",
        "game and watch",
        "n64",
        "nintendo 64",
    ),
    # Ляльки поза дозволеним списком (Bratz / Monster High / MLP / LPS).
    # Ляльки поза дозволеним списком. Ever After High свідомо НЕ тут —
    # власник приймає її нарівні з Monster High (той самий Mattel,
    # часто продаються одним лотом).
    "чужі_бренди_ляльок": (
        "rainbow high",
        "barbie",
        "reborn",
        "l.o.l. surprise",
        "lol surprise",
        "amiibo",
    ),
    # Промо-міні-поні з фастфуду — не колекційні фігурки, які нас цікавлять.
    "промо_фастфуд": (
        "happy meal",
        "mcdonald's",
        "mcdonalds",
        "burger king toy",
        "kinder surprise",
    ),
    # Порожня упаковка без самої фігурки.
    "порожня_упаковка": (
        "empty box",
        "box only",
        "empty blister",
        "blister only",
        "leere schachtel",
        "nur verpackung",
        "boîte vide",
        "boite vide",
    ),
    "книги_медіа": (
        "paperback",
        "hardcover",
        "novel",
        "roman",
        "livre",
        "buch",
        "dvd",
        "blu-ray",
        "bluray",
        "comic book",
        "junior novel",
        "cd",
        "vinyl",
        "slipcase",
        "slipcover",
        "album cover",
        "book cover",
    ),
    "меблі_ляльок": (
        "dollhouse",
        "doll house",
        "doll furniture",
        "bunk bed",
        "nursery set",
        "miniature furniture",
        # транспорт / плейсети / шафки — бан навіть під дозволеним брендом
        "playset",
        "play set",
        "scooter",
        "camper",
        "locker",
        "spielset",
        "wardrobe",
    ),
    # Постери / карти / принти — без голого "card"/"print".
    "мерч_друк": (
        "poster",
        "plakat",
        "wall poster",
        "posterdruck",
        "art print",
        "fanart print",
        "poster print",
        "t-shirt print",
        "shirt print",
        "bedrucktes shirt",
        "trading card",
        "trading cards",
        "sammelkarte",
        "sammelkarten",
        "collectible card",
        "collector card",
        "carte collector",
        # "postcard" свідомо НЕ тут — частина назви серії LPS "Postcard Pets"
        "carte rare",
        "kayou",
        "booster pack",
        "card pack",
        "sticker album",
        "stickeralbum",
    ),
}


def _compile_keyword_pattern(keywords: tuple[str, ...]) -> re.Pattern:
    """Один regex з межами слова (\\b) для списку ключових слів."""
    escaped = [re.escape(k) for k in keywords]
    return re.compile(r"\b(?:" + "|".join(escaped) + r")\b", re.IGNORECASE)


_BANNED_PATTERNS: dict[str, re.Pattern] = {
    category: _compile_keyword_pattern(words)
    for category, words in BANNED_KEYWORDS.items()
}


# Категорії, які НЕ застосовуються, якщо в назві є ознака, що це річ для
# САМОЇ ляльки: одяг і взуття лялькового розміру власник приймає навіть
# окремо, без ляльки. Без цього винятку "Monster High doll boots" чи
# "vêtements de poupée Bratz" хибно падали б у бан по слову boots/robe.
_DOLL_SCOPED_CATEGORIES = ("одяг", "взуття")

_DOLL_CONTEXT = _compile_keyword_pattern(
    (
        "doll", "dolls", "doll's", "puppen", "puppe", "poupée", "poupee",
        "barbie size", "monster high", "bratz", "ever after high",
        "littlest pet shop", "my little pony", "mlp", "cutie mark",
        "freaky fusion", "equestria girls",
    )
)


def _banned_category(title: str) -> str | None:
    """Категорія безумовного бану за назвою, інакше None."""
    doll_context = bool(_DOLL_CONTEXT.search(title))
    for category, pattern in _BANNED_PATTERNS.items():
        if not pattern.search(title):
            continue
        if category in _DOLL_SCOPED_CATEGORIES and doll_context:
            # Ймовірно вбрання/взуття самої ляльки — віддаємо на AI,
            # який бачить фото і відрізнить лялькове від людського.
            continue
        return category
    return None


# Очевидні колекційні лоти дозволених брендів — без AI (моделі часто
# хибно ріжуть через "Clothes" / "non officiel" / G4 vs G5).
# НЕ allow-list-ити голий бренд / neuf / шапки / гаманці (мерч).
_ALLOW_BRAND_RE = re.compile(
    r"\b(?:"
    r"monster\s+high|ever\s+after\s+high|bratz|"
    r"littlest\s+pet\s+shop|\blps\b|"
    r"my\s+little\s+pony|equestria\s+girls|\bmlp\b"
    r")\b",
    re.IGNORECASE,
)
_ALLOW_FIGURE_HINT_RE = re.compile(
    r"\b(?:"
    r"doll|dolls|figurine|figure|figures|figur|figuren|"
    r"pony|ponies|cutie\s+mark|"
    r"nib|nrfb|hybrids?|freaky\s+fusion|"
    r"boyz|babyz|lot\s+de|lots?\s+de|lot\s+of|bundle"
    r")\b",
    re.IGNORECASE,
)
_ALLOW_CHARACTER_RE = re.compile(
    r"\b(?:"
    r"sunset\s+shimmer|twilight\s+sparkle|rainbow\s+dash|"
    r"pinkie\s+pie|fluttershy|applejack|"
    r"cutie\s+mark\s+magic|"
    r"avea\s+trotter|jackson\s+jekyll|draculaura|clawdeen|"
    r"frankie\s+stein|lagoona"
    r")\b",
    re.IGNORECASE,
)
# Мерч/аксесуари з логотипом — ніколи не skip-AI allow-list.
_MERCH_VETO_RE = re.compile(
    r"(?:"
    r"\bbonnet\b|\bbeanie\b|\bcasquette\b|\bm[uü]tze\b|\bmuts\b|"
    r"\bhat\b|\bcaps?\b|"
    r"\bwallet\b|\bportafoglio\b|\bportefeuille\b|porte-?monnaie|"
    r"\bgeldb[oö]rse\b|\bpurse\b|\bhandbag\b|"
    r"\bt-?shirt\b|\bhoodie\b|\bpullover\b|\bsweatshirt\b|"
    r"shoulder\s+bag|\bbackpack\b|\brucksack\b|"
    r"\bumbrella\b|phone\s+case"
    r")",
    re.IGNORECASE,
)


def _clearly_allowed_collectible(title: str) -> bool:
    """True = однозначна фігурка/лялька дозволеного бренду за назвою."""
    t = (title or "").strip()
    if not t:
        return False
    if _MERCH_VETO_RE.search(t):
        return False
    if _ALLOW_CHARACTER_RE.search(t):
        return True
    if _ALLOW_BRAND_RE.search(t) and _ALLOW_FIGURE_HINT_RE.search(t):
        return True
    return False


# OmniRouter model IDs verified against this account's live /models catalog.
DEFAULT_MODELS: tuple[str, ...] = (
    "gemini/gemini-3.1-flash-lite",
    "openrouter/google/gemini-3.1-flash-lite",
)

# Paid 429: короткий skip + зсув ротації на наступну (у тому ж запиті continue вже миттєвий).
PAID_RATE_LIMIT_COOLDOWN_SECONDS = 15.0
RATE_LIMIT_COOLDOWN_SECONDS = PAID_RATE_LIMIT_COOLDOWN_SECONDS  # alias
FORBIDDEN_COOLDOWN_SECONDS = 90.0
CONNECTION_ERROR_COOLDOWN_SECONDS = 15.0
MODEL_UNAVAILABLE_COOLDOWN_SECONDS = 300.0
PAYMENT_REQUIRED_COOLDOWN_SECONDS = 600.0
EMPTY_CONTENT_COOLDOWN_SECONDS = 120.0
# Legacy helper retained for callers that still configure a :free model ID.
FREE_EXHAUSTED_MIN_SECONDS = 3600.0


def _is_free_model(model: str) -> bool:
    name = (model or "").strip().lower()
    return name.endswith(":free") or name == "openrouter/free"


def _free_exhausted_cooldown_seconds() -> float:
    """Скільки сек тримати free вимкненими після 429 (до наступного ранку)."""
    hour = int(os.getenv("DAY_START_HOUR", "8"))
    tz_name = os.getenv("TIMEZONE", "Europe/Berlin")
    try:
        from datetime import timezone as _tz

        if tz_name.upper() in ("UTC", "GMT"):
            tz = _tz.utc
        else:
            tz = ZoneInfo(tz_name)
        now = datetime.now(tz)
        reset = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if now >= reset:
            reset += timedelta(days=1)
        wait = (reset - now).total_seconds()
        return max(FREE_EXHAUSTED_MIN_SECONDS, wait)
    except Exception:
        # Windows без tzdata / дивний TZ — фіксоване вікно 6 год.
        return max(FREE_EXHAUSTED_MIN_SECONDS, 6 * 3600.0)

SYSTEM_PROMPT = (
    "Ти фільтр релевантності оголошень для маркетплейс-моніторингу "
    "колекційних іграшок (eBay/Vinted/Kleinanzeigen). Тобі дають ключові "
    "слова пошуку, назву оголошення і, якщо доступне, фото товару. "
    "Відповідай ЛИШЕ одним словом: 'так' або 'ні'.\n\n"
    "Застосовуй ці правила по черзі (перше правило, що спрацювало, "
    "визначає відповідь):\n"
    "1. Безумовний бан НЕЗАЛЕЖНО від бренду в назві чи на фото: плюшеві/"
    "м'які іграшки, одяг для людини (НЕ вбрання самої ляльки з "
    "комплекту — його дозволено), книги/журнали/DVD/Blu-ray/CD/вінілові "
    "платівки, обкладинки чи постери медіа без самої іграшки, trading "
    "cards / колекційні картки / стікер-альбоми без фігурки, art print / "
    "принти на футболках і постерах без іграшки, меблі та будиночки для "
    "ляльок. Приклад: книга чи футболка з написом 'My Little Pony' — "
    "'ні'; сама пластикова іграшка — 'так'.\n"
    "2. Пластикові фігурки/ляльки дозволені ЛИШЕ цих брендів: Bratz "
    "(включно з Bratz Boyz, Bratz Babyz, Lil' Bratz), Monster High, Ever "
    "After High, My Little Pony поколінь G1/G2/G3/G4 (включно з ляльками "
    "Equestria Girls), Littlest Pet Shop. Інші ляльки/фігурки (Barbie, "
    "Rainbow High, Fisher Price Little People, реборн-ляльки, порцелянові "
    "колекційні ляльки, amiibo, аніме-фігурки тощо) — 'ні', навіть якщо в "
    "назві є слово 'doll'.\n"
    "2b. Виняток усередині MLP: покоління G5 (перезапуск 2021 року і "
    "новіші, стиль 'A New Generation' / 'Make Your Mark') — 'ні'. Промо-"
    "міні-поні з фастфуду (Happy Meal / McDonald's, Kinder) — 'ні'. "
    "Якщо НЕ впевнений, G4 це чи G5 — відповідай 'так' (краще пропустити, "
    "ніж відхилити класику на кшталт Sunset Shimmer / Cutie Mark Magic).\n"
    "2c. Великий міксований лот ('bundle', 'lot of 50 toys'), де серед "
    "іншого є фігурки дозволених брендів — 'так'.\n"
    "2d. Порожня коробка, блістер чи упаковка без самої фігурки — 'ні'.\n"
    "2e. НЕ відхиляй через unofficial / non officiel / bootleg / réplique / "
    "custom / knockoff: якщо на фото пластикові фігурки у стилі Littlest "
    "Pet Shop / Monster High / Bratz / MLP — 'так'.\n"
    "2f. У назві 'Removable Clothes' / 'Clothes' / 'Outfit' / 'Accessories' "
    "разом із лялькою (Doll) дозволеного бренду — це комплектація ляльки, "
    "НЕ одяг людини: 'так'.\n"
    "3. Nintendo Switch (консоль, ігри під Switch, аксесуари до Switch) — "
    "'так'. Будь-яка ІНША консоль/приставка Nintendo (Wii, Game & Watch, "
    "Game Boy, SNES/Super Nintendo, NES, GameCube, 3DS, N64 тощо) — "
    "'ні'.\n"
    "4. Аксесуари та товари, що НЕ є самою іграшкою — 'ні', навіть якщо "
    "бренд у назві правильний: взуття та одяг людини (кросівки, босоніжки, "
    "чоботи, капці, сукні), сумки/рюкзаки/гаманці, велосипеди, "
    "викрійки/шаблони для шиття, наклейки, листівки, постери, колекційні "
    "картки без самої фігурки. Ключове питання: чи продають саму "
    "пластикову фігурку/ляльку — якщо ні, це 'ні'.\n"
    "4b. Товар лише З ЛОГОТИПОМ бренду (дитяча іграшка, гумові чоботи, "
    "інтерактивна м'яка тварина під маркою Littlest Pet Shop / My Little "
    "Pony тощо) — це мерч, а не колекційна фігурка: 'ні'. Ознаки на фото "
    "та в назві: розмір одягу/взуття (Taille 30, 24-36 mois), тканина або "
    "гума замість твердого пластику.\n"
    "4c. ВИНЯТОК до правила 4: одяг та взуття ЛЯЛЬКОВОГО розміру "
    "(вбрання, сукні, черевички для Monster High / Bratz / Equestria "
    "Girls тощо) — 'так' навіть якщо продаються окремо, без самої ляльки. "
    "Відрізняй за фото: мініатюрний масштаб і крій під ляльку, а не "
    "розмір для людини.\n"
    "4d. Меблі, будиночки, транспорт, плейсети та шафки навіть під "
    "дозволеним брендом (шафка Monster High, скутер чи машина Bratz, "
    "'MLP Sweet Shoppe Playset') — 'ні': приймаємо лише самі фігурки та "
    "лялькове вбрання за правилом 4c.\n"
    "5. Якщо фото підтверджує, що це справжня фігурка/лялька дозволеного "
    "бренду (правило 2) або Nintendo Switch (правило 3) — 'так'. НЕ "
    "відхиляй через стан товару: брудне волосся іграшки, used/"
    "played-with, потерта фарба, неохайний фон, відсутність коробки чи "
    "бірки — якщо на фото видно саме той товар.\n"
    "6. При сумніві між 'так' і 'ні' для дозволених брендів — відповідай "
    "'так' (пропущений лот дорожчий за зайвий пост).\n\n"
    "Без пояснень і розділових знаків — лише 'так' або 'ні'."
)


class _RateLimited(Exception):
    """429 від OmniRouter або upstream-моделі."""


class _Forbidden(Exception):
    """403 від OmniRouter або upstream-моделі."""


class _ConnectionIssue(Exception):
    """Мережевий збій під час запиту до моделі."""


class _ModelUnavailable(Exception):
    """Модель видалена / 400/404."""


class _PaymentRequired(Exception):
    """402 — немає кредитів на (зазвичай платну) модель."""


class _AuthenticationFailed(Exception):
    """401 — ключ OmniRouter відсутній або недійсний."""


class AiFilter:
    """OmniRouter chat client with model rotation and fail-open filtering."""

    def __init__(
        self,
        api_key: str,
        models: list[str] | tuple[str, ...] | None = None,
        timeout: float = 20.0,
        enabled: bool = False,
        base_url: str = OMNIROUTER_BASE_URL,
    ):
        self.api_key = api_key
        self.models: list[str] = list(models) if models else list(DEFAULT_MODELS)
        self.timeout = timeout
        self._enabled = enabled
        self.base_url = base_url.rstrip("/")
        self._cooldown_until: dict[str, float] = {}
        self._rotation_start = 0

    @property
    def enabled(self) -> bool:
        return self._enabled and bool(self.api_key)

    def _set_cooldown(self, model: str, seconds: float) -> None:
        self._cooldown_until[model] = time.monotonic() + seconds

    def _demote_all_free(self, seconds: float) -> None:
        """Після 429 на free — вимкнути весь free-пул до ранкового reset."""
        for m in self.models:
            if _is_free_model(m):
                self._set_cooldown(m, seconds)
        logger.warning(
            "AI filter: free pool exhausted — paid-only for %.0fs "
            "(until next DAY_START_HOUR)",
            seconds,
        )

    def _on_rate_limited(self, model: str) -> float:
        """Cooldown після 429; для free — довгий demote усього пулу."""
        if _is_free_model(model):
            seconds = _free_exhausted_cooldown_seconds()
            self._demote_all_free(seconds)
            return seconds
        self._set_cooldown(model, PAID_RATE_LIMIT_COOLDOWN_SECONDS)
        # Наступні лоти стартують з іншої paid, не чекаючи відігріву цієї.
        try:
            idx = self.models.index(model)
            self._rotation_start = (idx + 1) % len(self.models)
        except ValueError:
            pass
        return PAID_RATE_LIMIT_COOLDOWN_SECONDS

    def _ordered_models(self) -> list[str]:
        """Ready першими; cooling лише якщо ready порожній (fail-open шлях)."""
        now = time.monotonic()
        n = len(self.models)
        rotated = [self.models[(self._rotation_start + i) % n] for i in range(n)]
        ready = [m for m in rotated if self._cooldown_until.get(m, 0.0) <= now]
        if ready:
            return ready
        # Усі в cooldown — все одно спробувати (швидкий 429 → next / fail-open),
        # від найраніше «відігрітої».
        return sorted(
            rotated,
            key=lambda m: self._cooldown_until.get(m, 0.0),
        )

    async def is_relevant(
        self, keywords: list[str], title: str, image_url: str | None = None
    ) -> bool:
        if not self.enabled or not title:
            return True

        banned = _banned_category(title)
        if banned is not None:
            logger.info(
                "AI filter: %r rejected by keyword pre-filter (category=%s), "
                "AI call skipped",
                title,
                banned,
            )
            return False

        if _clearly_allowed_collectible(title):
            logger.info(
                "AI filter: %r allow-listed by title (AI call skipped)",
                title,
            )
            return True

        text = (
            f"Ключові слова пошуку: {' '.join(keywords)}\n"
            f"Назва оголошення: {title}"
        )
        content: str | list[dict] = text
        if image_url:
            content = [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ]

        for model in self._ordered_models():
            try:
                data = await self._chat_completion(
                    model, messages, max_tokens=5, temperature=0
                )
            except _RateLimited:
                cd = self._on_rate_limited(model)
                logger.warning(
                    "AI filter: %s rate-limited (429), cooldown %.0fs, trying next model",
                    model,
                    cd,
                )
                continue
            except _Forbidden:
                self._set_cooldown(model, FORBIDDEN_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s forbidden (403), cooldown %.0fs, trying next model",
                    model,
                    FORBIDDEN_COOLDOWN_SECONDS,
                )
                continue
            except _AuthenticationFailed as exc:
                logger.error("OmniRouter authentication failed: %s", exc)
                return True
            except _ConnectionIssue as exc:
                self._set_cooldown(model, CONNECTION_ERROR_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s connection issue (%s), cooldown %.0fs, trying next model",
                    model,
                    exc,
                    CONNECTION_ERROR_COOLDOWN_SECONDS,
                )
                continue
            except _ModelUnavailable as exc:
                self._set_cooldown(model, MODEL_UNAVAILABLE_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s unavailable (%s), cooldown %.0fs, trying next model",
                    model,
                    exc,
                    MODEL_UNAVAILABLE_COOLDOWN_SECONDS,
                )
                continue
            except _PaymentRequired as exc:
                self._set_cooldown(model, PAYMENT_REQUIRED_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s payment required (402), cooldown %.0fs — "
                    "перевірте баланс OmniRouter; trying next model (%s)",
                    model,
                    PAYMENT_REQUIRED_COOLDOWN_SECONDS,
                    exc,
                )
                continue
            except Exception:
                self._set_cooldown(model, CONNECTION_ERROR_COOLDOWN_SECONDS)
                logger.exception(
                    "AI filter: %s request failed, trying next model", model
                )
                continue

            self._rotation_start = (self.models.index(model) + 1) % len(self.models)

            try:
                raw_content = data["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                logger.warning(
                    "AI filter: %s unexpected response shape %r; trying next model",
                    model,
                    data,
                )
                continue

            # Деякі :free vision-моделі інколи вертають content=null
            # (порожня відповідь / tool-only) — не валимо is_relevant.
            if raw_content is None:
                self._set_cooldown(model, EMPTY_CONTENT_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s empty content (null), cooldown %.0fs; trying next model",
                    model,
                    EMPTY_CONTENT_COOLDOWN_SECONDS,
                )
                continue
            if not isinstance(raw_content, str):
                # інколи list parts — беремо текстовий шматок
                if isinstance(raw_content, list):
                    parts = []
                    for part in raw_content:
                        if isinstance(part, str):
                            parts.append(part)
                        elif isinstance(part, dict) and part.get("type") == "text":
                            parts.append(str(part.get("text") or ""))
                    raw_content = " ".join(parts)
                else:
                    raw_content = str(raw_content)
            answer = raw_content.strip().lower()
            if not answer:
                self._set_cooldown(model, EMPTY_CONTENT_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s blank content, cooldown %.0fs; trying next model",
                    model,
                    EMPTY_CONTENT_COOLDOWN_SECONDS,
                )
                continue

            if answer.startswith(("так", "yes")):
                return True
            if answer.startswith(("ні", "no")):
                return False

            logger.warning(
                "AI filter: %s ambiguous answer %r; trying next model", model, answer
            )
            continue

        logger.warning(
            "AI filter: all %d model(s) exhausted/unavailable; fail-open (treating as relevant)",
            len(self.models),
        )
        return True

    async def chat_completion(
        self,
        messages: list[dict],
        max_tokens: int = 512,
        temperature: float = 0,
    ) -> dict | None:
        if not self.enabled:
            return None

        for model in self._ordered_models():
            try:
                return await self._chat_completion(
                    model, messages, max_tokens=max_tokens, temperature=temperature
                )
            except _RateLimited:
                cd = self._on_rate_limited(model)
                logger.warning(
                    "AI filter: %s rate-limited (429), cooldown %.0fs, trying next model",
                    model,
                    cd,
                )
                continue
            except _Forbidden:
                self._set_cooldown(model, FORBIDDEN_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s forbidden (403), cooldown %.0fs, trying next model",
                    model,
                    FORBIDDEN_COOLDOWN_SECONDS,
                )
                continue
            except _AuthenticationFailed as exc:
                logger.error("OmniRouter authentication failed: %s", exc)
                return None
            except _ConnectionIssue as exc:
                self._set_cooldown(model, CONNECTION_ERROR_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s connection issue (%s), cooldown %.0fs, trying next model",
                    model,
                    exc,
                    CONNECTION_ERROR_COOLDOWN_SECONDS,
                )
                continue
            except _ModelUnavailable as exc:
                self._set_cooldown(model, MODEL_UNAVAILABLE_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s unavailable (%s), cooldown %.0fs, trying next model",
                    model,
                    exc,
                    MODEL_UNAVAILABLE_COOLDOWN_SECONDS,
                )
                continue
            except _PaymentRequired as exc:
                self._set_cooldown(model, PAYMENT_REQUIRED_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s payment required (402), cooldown %.0fs — "
                    "перевірте баланс OmniRouter; trying next model (%s)",
                    model,
                    PAYMENT_REQUIRED_COOLDOWN_SECONDS,
                    exc,
                )
                continue
            except Exception:
                self._set_cooldown(model, CONNECTION_ERROR_COOLDOWN_SECONDS)
                logger.exception(
                    "AI filter: %s request failed, trying next model", model
                )
                continue

        logger.warning(
            "AI filter: all %d model(s) exhausted/unavailable for chat_completion",
            len(self.models),
        )
        return None

    async def _chat_completion(
        self,
        model: str,
        messages: list[dict],
        max_tokens: int = 512,
        temperature: float = 0,
    ) -> dict:
        if not self.api_key:
            raise RuntimeError("OmniRouter API key is not configured")

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    },
                )
        except httpx.RequestError as exc:
            raise _ConnectionIssue(str(exc)) from exc

        if response.status_code == 429:
            raise _RateLimited(model)
        if response.status_code == 403:
            raise _Forbidden(f"OmniRouter HTTP 403: {response.text[:200]}")
        if response.status_code == 401:
            raise _AuthenticationFailed("HTTP 401: invalid or missing API key")
        if response.status_code == 402:
            raise _PaymentRequired(f"HTTP 402: {response.text[:200]}")
        if response.status_code in (400, 404):
            raise _ModelUnavailable(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        response.raise_for_status()
        return response.json()
