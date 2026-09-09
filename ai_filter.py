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
# 09.09.2026: minimax/minimax-m3:free теж прибрано — модель більше не
# доступна безкоштовно (404, "use minimax/minimax-m3 instead" — це вже
# платний слаг). Порядок має значення: спершу якісніші vision-моделі,
# останнім — openrouter/free (роутер OpenRouter, який сам підбирає
# доступну free vision-модель) як універсальний fallback, коли всі
# перелічені вище недоступні/видалені з тіру/вичерпали ліміт. Безкоштовний
# каталог OpenRouter регулярно змінюється (моделі видаляють без
# попередження), тому список краще тримати з кількома незалежними
# кандидатами, а не з однієї моделі.
DEFAULT_MODELS: tuple[str, ...] = (
    "thinkingmachines/inkling-small:free",
    "thinkingmachines/inkling:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "dots-studio/dots-3-note-preview:free",
    "openrouter/free",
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

SYSTEM_PROMPT = (
    "Ти фільтр релевантності оголошень для маркетплейс-моніторингу. "
    "Тобі дають ключові слова пошуку, назву знайденого оголошення і, якщо "
    "доступне, фото товару. Відповідай ЛИШЕ одним словом: 'так', якщо "
    "оголошення дійсно відповідає ключовим словам (той самий товар/тема "
    "пошуку — за назвою і, якщо є фото, підтверджено візуально), або 'ні', "
    "якщо це нерелевантний збіг (інший товар, лише запчастина/аксесуар "
    "замість самого товару, спам, надто далека відповідність, або фото "
    "явно суперечить назві). Без пояснень, без розділових знаків — просто "
    "'так' або 'ні'."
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
        навантаження між моделями). 09.09.2026: раніше моделі в кулдауні
        просто відсувались у кінець списку, але й далі поверталися й
        реально викликались у is_relevant()/chat_completion() — cooldown
        рахувався, але ніде не перевірявся перед запитом. При масовому
        напливі товарів це означало, що КОЖЕН айтем все одно бив по вже
        відомо мертвій/залімітованій моделі, замість пропустити її до
        завершення кулдауну. Тепер моделі в кулдауні виключаються з
        видачі повністю; якщо в кулдауні всі - цикл у is_relevant() просто
        не зробить жодної спроби й одразу піде у fail-open, не витрачаючи
        зайвих запитів на моделі, які й так відхилять."""
        now = time.monotonic()
        n = len(self.models)
        rotated = [self.models[(self._rotation_start + i) % n] for i in range(n)]
        return [m for m in rotated if self._cooldown_until.get(m, 0.0) <= now]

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
                # AttributeError додано 09.09.2026: OpenRouter іноді віддає
                # HTTP 200 з "content": null (порожня відповідь моделі, не
                # помилка формату) — KeyError/IndexError/TypeError це НЕ
                # ловили, .strip() падав на None некотченим і вилітав аж до
                # scheduler.py, де AI filter вважався "crashed" на кожному
                # товарі й усе фейлилось у fail-open "relevant" без ротації
                # на наступну модель.
                answer = data["choices"][0]["message"]["content"].strip().lower()
            except (KeyError, IndexError, TypeError, AttributeError):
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
        if response.status_code in (400, 404):
            raise _ModelUnavailable(f"HTTP {response.status_code}: {response.text[:200]}")
        response.raise_for_status()
        return response.json()
