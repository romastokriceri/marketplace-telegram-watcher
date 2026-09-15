import logging
import time

import httpx

logger = logging.getLogger(__name__)

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Перевірені на вересень 2026 безкоштовні :free моделі OpenRouter з
# підтримкою vision (приймають зображення) —
# https://openrouter.ai/collections/free-models
#
# nvidia/nemotron-nano-12b-v2-vl:free прибрано зі списку: станом на
# 05.09.2026 її вже немає в поточному каталозі free-моделей OpenRouter
# (вочевидь, видалена з тіру) — замінена на дійсно присутні зараз
# vision-моделі, відсортовані за якістю в їхньому ж рейтингу.
#
# Порядок має значення: спершу якісніші vision-моделі, останнім —
# openrouter/free (роутер OpenRouter, який сам підбирає доступну free
# vision-модель) як універсальний fallback, коли всі перелічені вище
# недоступні/видалені з тіру/вичерпали ліміт. Безкоштовний каталог
# OpenRouter регулярно змінюється (моделі видаляють без попередження),
# тому список краще тримати з кількома незалежними кандидатами, а не
# з однієї моделі.
DEFAULT_MODELS: tuple[str, ...] = (
    # Free спочатку: без кредитів OpenRouter не сиплемо 402/ERROR на кожен лот.
    # Платну VL увімкніть першою через OPENROUTER_MODELS=… коли баланс є:
    #   OPENROUTER_MODELS=qwen/qwen3-vl-8b-instruct,google/gemma-4-31b-it:free,openrouter/free
    "google/gemma-4-31b-it:free",
    "openrouter/free",
    "qwen/qwen3-vl-8b-instruct",
)

# Безкоштовний тір OpenRouter лімітує запити/хв на кожну модель окремо
# (офіційно ~20 запитів/хв, 200/день на модель станом на вересень 2026).
# Після 429 не пробуємо ту саму модель раніше, ніж через цей час —
# натомість ротуємось на наступну в списку.
RATE_LIMIT_COOLDOWN_SECONDS = 60.0

# 403 від OpenRouter для конкретної моделі (найчастіше — модель тимчасово
# недоступна для цього ключа/тіру, модерація провайдера, або регіональне
# обмеження провайдера-бекенду). На відміну від 429 це не завжди чітко
# документований ретрай-інтервал, тож ставимо трохи довший, ніж rate-limit,
# щоб не бити по забороненій моделі так само часто.
FORBIDDEN_COOLDOWN_SECONDS = 90.0

# Мережевий збій (таймаут, розрив з'єднання, DNS) — швидше за все тимчасовий
# (флап мережі/провайдера), тож короткий cooldown і швидка повторна спроба.
CONNECTION_ERROR_COOLDOWN_SECONDS = 20.0

# 400/404 означає, що моделі більше не існує / вона видалена з каталогу /
# не приймає такий формат запиту (напр. немає vision) — це НЕ минеться
# само собою за секунди, як rate-limit. Без cooldown ми б били цю мертву
# модель на кожному(!) виклику is_relevant/chat_completion, витрачаючи
# зайвий HTTP round-trip щоразу. Ставимо довгий cooldown (а не назавжди
# видаляємо), бо каталог іноді відновлює/повертає моделі, і на випадок
# помилки в самому payload, а не в моделі.
MODEL_UNAVAILABLE_COOLDOWN_SECONDS = 300.0

# 402 Payment Required — на акаунті OpenRouter закінчились кредити
# (типово для платної моделі на кшталт qwen3-vl). Довший кулдаун, щоб
# не сипати traceback на кожному лоті, поки не поповнять баланс.
PAYMENT_REQUIRED_COOLDOWN_SECONDS = 600.0

SYSTEM_PROMPT = (
    "Ти фільтр релевантності оголошень для маркетплейс-моніторингу. "
    "Тобі дають ключові слова пошуку, назву знайденого оголошення і, якщо "
    "доступне, фото товару. Відповідай ЛИШЕ одним словом: 'так' або 'ні'. "
    "'так' — якщо це той самий тип товару/тема пошуку (назва або фото "
    "підтверджують). 'ні' — інший товар, лише картка/постер замість "
    "фігурки, запчастина замість цілого товару, спам, або фото явно "
    "суперечить назві. "
    "НЕ відхиляй через стан: брудне волосся іграшки, used/played-with, "
    "неохайне фото, домашній фон — якщо на фото видно саме той товар "
    "(напр. My Little Pony / MLP фігурка при пошуку млп/pony). "
    "Без пояснень і розділових знаків."
)


class _RateLimited(Exception):
    """429 від OpenRouter для конкретної моделі — не помилка сама по собі,
    сигнал ротувати на наступну модель і поставити цю в кулдаун."""


class _Forbidden(Exception):
    """403 від OpenRouter для конкретної моделі — модель зараз недоступна
    для цього ключа/тіру/регіону. Ротуємо і ставимо в довший кулдаун,
    бо причина зазвичай не минається за секунди."""


class _ConnectionIssue(Exception):
    """Мережевий збій (таймаут, розрив з'єднання, DNS) під час запиту до
    конкретної моделі — найімовірніше тимчасовий флап, короткий кулдаун
    і швидка повторна спроба цієї ж моделі згодом."""


class _ModelUnavailable(Exception):
    """Модель видалена з тіру / не існує / не приймає такий запит (400/404) —
    ротуємо на наступну; довгий кулдаун, бо ця причина сама по собі
    найближчим часом не зникне."""


class _PaymentRequired(Exception):
    """402 від OpenRouter — немає кредитів на цю (зазвичай платну) модель.
    Ротуємо на free fallback; довгий кулдаун до поповнення балансу."""


class AiFilter:
    """Обгортка над OpenRouter (:free моделі, з ротацією) для бінарної
    класифікації 'відповідає keywords (і фото) чи ні'. Fail-open: якщо ВСІ
    моделі в списку недоступні (мережа, 4xx, вичерпаний ліміт) — вважаємо
    лот релевантним, щоб не втрачати реальні знахідки через тимчасову
    недоступність провайдера."""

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
        """Round-robin починаючи з _rotation_start (рівномірний розподіл
        навантаження між моделями), моделі в кулдауні — в кінець списку,
        а не викидаються повністю (раптом інші теж впадуть)."""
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
                # Непередбачена помилка (баг у розборі відповіді тощо) —
                # короткий кулдаун про всяк випадок, щоб не зациклитись
                # на тій самій моделі щоразу, якщо проблема повторюється.
                self._set_cooldown(model, CONNECTION_ERROR_COOLDOWN_SECONDS)
                logger.exception(
                    "AI filter: %s request failed, trying next model", model
                )
                continue

            # успішна відповідь від цієї моделі — наступний виклик почнемо
            # з наступної в списку, щоб рівномірно розподіляти навантаження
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
        """Публічна обгортка для довільних (не is_relevant-специфічних)
        запитів до OpenRouter — та сама ротація моделей і кулдауни, що
        й у is_relevant(), але без фіксованого SYSTEM_PROMPT/зображення:
        викликач сам формує messages (наприклад, diagnose_field у
        vinted_extractors.py).

        На відміну від is_relevant(), тут немає осмисленого fail-open
        значення (немає "так"/"ні" за замовчуванням для довільного
        запиту) — якщо ВСІ моделі недоступні, повертається None, і
        викликач має сам вирішити, що робити з відсутньою відповіддю."""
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
            # Таймаут, розрив з'єднання, DNS-помилка тощо — сама модель тут
            # ні до чого, це проблема мережі/тимчасова недоступність
            # бекенду провайдера. Відрізняємо від _ModelUnavailable, бо тут
            # коротший кулдаун і сенс повторити спробу пізніше.
            raise _ConnectionIssue(str(exc)) from exc

        if response.status_code == 429:
            raise _RateLimited(model)
        if response.status_code == 403:
            raise _Forbidden(f"HTTP 403: {response.text[:200]}")
        if response.status_code == 402:
            raise _PaymentRequired(f"HTTP 402: {response.text[:200]}")
        if response.status_code in (400, 404):
            raise _ModelUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")
        response.raise_for_status()
        return response.json()
