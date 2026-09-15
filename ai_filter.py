import logging
import re
import time

import httpx

logger = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# ──────────────────────────────────────────────────────────────────────
# Детерміністичний прешар категорій — спрацьовує ДО виклику AI.
#
# Категорії нижче — це ПОВНІ, безумовні бани за правилами власника
# (зафіксовано 2026-09-15): плюшеві іграшки, одяг (включно з дитячим),
# книги/друковані видання/відео, меблі та будиночки для ляльок, а також
# однозначний мерч (постери / trading cards / art print). Це банимо за
# назвою тут, а не лишаємо на AI, з двох причин:
#   1) економія безкоштовного ліміту OpenRouter;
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


def _banned_category(title: str) -> str | None:
    """Категорія безумовного бану за назвою, інакше None."""
    for category, pattern in _BANNED_PATTERNS.items():
        if pattern.search(title):
            return category
    return None


# Free спочатку; платну VL — через OPENROUTER_MODELS коли є баланс.
DEFAULT_MODELS: tuple[str, ...] = (
    "google/gemma-4-31b-it:free",
    "openrouter/free",
    "qwen/qwen3-vl-8b-instruct",
)

RATE_LIMIT_COOLDOWN_SECONDS = 60.0
FORBIDDEN_COOLDOWN_SECONDS = 90.0
CONNECTION_ERROR_COOLDOWN_SECONDS = 20.0
MODEL_UNAVAILABLE_COOLDOWN_SECONDS = 300.0
PAYMENT_REQUIRED_COOLDOWN_SECONDS = 600.0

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
    "2. Пластикові фігурки/ляльки дозволені ЛИШЕ цих брендів: Bratz, "
    "Monster High, My Little Pony (будь-яке покоління — і старі G1/G2/"
    "G3, і нові), Littlest Pet Shop. Інші ляльки/фігурки (Barbie, Fisher "
    "Price Little People, реборн-ляльки, порцелянові колекційні ляльки, "
    "аніме-фігурки тощо) — 'ні', навіть якщо в назві є слово 'doll'.\n"
    "3. Nintendo Switch (консоль, ігри під Switch, аксесуари до Switch) — "
    "'так'. Будь-яка ІНША консоль/приставка Nintendo (Wii, Game & Watch, "
    "Game Boy, SNES/Super Nintendo, NES, GameCube, 3DS, N64 тощо) — "
    "'ні'.\n"
    "4. Аксесуари, що НЕ є самою іграшкою (сумки/рюкзаки, велосипеди, "
    "викрійки/шаблони для шиття, наклейки, листівки, постери, "
    "колекційні картки без самої фігурки) — 'ні', навіть з потрібним "
    "брендом у назві.\n"
    "5. Якщо фото підтверджує, що це справжня фігурка/лялька дозволеного "
    "бренду (правило 2) або Nintendo Switch (правило 3) — 'так'. НЕ "
    "відхиляй через стан товару: брудне волосся іграшки, used/"
    "played-with, потерта фарба, неохайний фон, відсутність коробки чи "
    "бірки — якщо на фото видно саме той товар.\n\n"
    "Без пояснень і розділових знаків — лише 'так' або 'ні'."
)


class _RateLimited(Exception):
    """429 від OpenRouter для конкретної моделі."""


class _Forbidden(Exception):
    """403 від OpenRouter для конкретної моделі."""


class _ConnectionIssue(Exception):
    """Мережевий збій під час запиту до моделі."""


class _ModelUnavailable(Exception):
    """Модель видалена / 400/404."""


class _PaymentRequired(Exception):
    """402 — немає кредитів на (зазвичай платну) модель."""


class AiFilter:
    """OpenRouter (:free + ротація). Fail-open, якщо всі моделі недоступні."""

    def __init__(
        self,
        api_key: str,
        models: list[str] | tuple[str, ...] | None = None,
        timeout: float = 20.0,
        enabled: bool = False,
    ):
        self.api_key = api_key
        self.models: list[str] = list(models) if models else list(DEFAULT_MODELS)
        self.timeout = timeout
        self._enabled = enabled
        self._cooldown_until: dict[str, float] = {}
        self._rotation_start = 0

    @property
    def enabled(self) -> bool:
        return self._enabled and bool(self.api_key)

    def _set_cooldown(self, model: str, seconds: float) -> None:
        self._cooldown_until[model] = time.monotonic() + seconds

    def _ordered_models(self) -> list[str]:
        now = time.monotonic()
        n = len(self.models)
        rotated = [self.models[(self._rotation_start + i) % n] for i in range(n)]
        ready = [m for m in rotated if self._cooldown_until.get(m, 0.0) <= now]
        cooling = [m for m in rotated if m not in ready]
        return ready + cooling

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
                self._set_cooldown(model, RATE_LIMIT_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s rate-limited (429), cooldown %.0fs, trying next model",
                    model,
                    RATE_LIMIT_COOLDOWN_SECONDS,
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
                    "поповніть OpenRouter або приберіть платну модель з "
                    "OPENROUTER_MODELS; trying next model (%s)",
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
                answer = data["choices"][0]["message"]["content"].strip().lower()
            except (KeyError, IndexError, TypeError):
                logger.warning(
                    "AI filter: %s unexpected response shape %r; trying next model",
                    model,
                    data,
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
                self._set_cooldown(model, RATE_LIMIT_COOLDOWN_SECONDS)
                logger.warning(
                    "AI filter: %s rate-limited (429), cooldown %.0fs, trying next model",
                    model,
                    RATE_LIMIT_COOLDOWN_SECONDS,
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
                    "поповніть OpenRouter або приберіть платну модель з "
                    "OPENROUTER_MODELS; trying next model (%s)",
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
            raise RuntimeError("OpenRouter API key is not configured")

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    OPENROUTER_URL,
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
            raise _Forbidden(f"HTTP 403: {response.text[:200]}")
        if response.status_code == 402:
            raise _PaymentRequired(f"HTTP 402: {response.text[:200]}")
        if response.status_code in (400, 404):
            raise _ModelUnavailable(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        response.raise_for_status()
        return response.json()
