"""Коди відповіді Mac-агента (prepare) -> повідомлення й поведінка бота.

Усі коди контракту й серверні коди (agent_*, account_*, blocked_cooldown) мають
окремий запис. Нічого, окрім цієї таблиці, не вирішує, що писати клієнтові.
"""

from __future__ import annotations

from dataclasses import dataclass

# Коди, після яких checkout можна повторити (intent лишається awaiting_confirm).
RECOVERABLE_CODES = frozenset(
    {
        "login_required",
        "account_login_required",
        "account_missing",
        "profile_busy",
        "agent_unreachable",
        "agent_error",
        "blocked",
        "blocked_cooldown",
        "checkout_incomplete",
        "delivery_not_set",
        "datadome_challenge",
    }
)
# Потрібен новий вхід в акаунт (показати кнопку «Повторити вхід на Mac»).
RELOGIN_CODES = frozenset({"login_required", "account_login_required", "account_missing"})
# Людина має пройти перевірку на Mac (існуюча кнопка «Перевірити після ручної перевірки»).
HUMAN_RETRY_CODES = frozenset({"datadome_challenge"})
# Коди, що змінюють статус акаунта у vinted_accounts (профіль-залежні відповіді).
STATUS_CHANGING_CODES = frozenset({"login_required", "blocked", "datadome_challenge"})

PREPARE_MESSAGES: dict[str, str] = {
    "checkout_ready": "Checkout відкрито на Mac.",
    "login_required": "Сесія Vinted на Mac застаріла. Chrome лишено відкритим у профілі акаунта для ручного входу.",
    "account_login_required": "Не вдалося підтвердити Vinted-сесію на Mac. Checkout не відкривався і Pay не натиснуто.",
    "account_missing": "Акаунт Vinted для цього регіону не підключено.",
    "checkout_incomplete": "У Vinted-акаунті бракує адреси або картки.",
    "delivery_not_set": "Не вдалося підтвердити обраний спосіб доставки. Щоб не відправити не туди, оплату зупинено.",
    "item_unavailable": "Лот уже недоступний (проданий або прихований).",
    "buy_not_found": "На сторінці лота не знайдено кнопку «Купити».",
    "datadome_challenge": "Vinted показав перевірку на робота. Її має пройти людина у Chrome на Mac.",
    "blocked": "Vinted тимчасово обмежив доступ. Повторні спроби протягом 3 годин не допоможуть.",
    "blocked_cooldown": "Триває пауза після обмеження від Vinted. Повторіть пізніше.",
    "profile_busy": "Mac зайнятий іншою операцією з цим акаунтом.",
    "pay_screen_not_found": "Не знайдено екран оплати у checkout.",
    "browser_error": "Помилка браузера на Mac.",
    "agent_unreachable": "Mac недоступний: agent не запущений або SSH-тунель до нього розірваний.",
    "agent_auth": "Mac відхилив секретний ключ сервера (MAC_AGENT_SECRET).",
    "agent_unconfigured": "Не налаштовано зв'язок із Mac (MAC_CHECKOUT_URL / MAC_AGENT_SECRET).",
    "agent_error": "Mac відповів у неочікуваному форматі (це не схоже на відповідь агента). Pay не натискався, нічого не списано.",
    "bad_request": "Некоректні дані запиту до Mac.",
}

NEXT_STEPS: dict[str, str] = {
    "login_required": "Якщо маєте доступ до Mac: увійдіть у вже відкрите вікно Chrome, далі «Мої акаунти» → «Перевірити». Якщо це неможливо — «🔁 Повторити вхід на Mac» / Connect, потім знову «Придбати».",
    "account_login_required": "Бот уже спробував безпечну перевірку профілю Mac. Якщо Vinted справді завершив сесію, потрібен лише одноразовий вхід або капча у Chrome на Mac; після цього знову натисніть «Придбати».",
    "account_missing": "Мої акаунти → Підключити Vinted (Connect), потім знову «Придбати».",
    "checkout_incomplete": "Додайте адресу й картку на сайті Vinted у профілі Chrome на Mac, "
    "потім знову «Придбати».",
    "delivery_not_set": "У відкритому Chrome вручну виберіть потрібну доставку або збережіть її в акаунті Vinted. Не підтверджуйте Pay, якщо Vinted показує інший пункт; після цього натисніть «Придбати» ще раз.",
    "datadome_challenge": "Після проходження перевірки натисніть «Перевірити після ручної перевірки».",
    "blocked": "Спробуйте пізніше. Повторні спроби лише погіршать ситуацію.",
    "blocked_cooldown": "Спробуйте пізніше.",
    "profile_busy": "Повторіть через хвилину.",
    "agent_unreachable": "На Mac перевірте `scripts/install_launchd.sh status` і `scripts/mac_home_proxy.sh status`; коли обидва UP — натисніть «Придбати» ще раз.",
    "agent_error": "Найчастіше це агент на Mac, що ще не оновлений або щойно перезапускався, чи збій тунелю. На Mac виконайте `git pull`, `scripts/install_launchd.sh start --allow-live-pay` і `status`; причину дивіться в ~/Library/Logs/mac_vinted_agent.log. Потім натисніть «Придбати» ще раз.",
}


@dataclass(frozen=True)
class PrepareInfo:
    code: str
    message: str
    next_step: str
    recoverable: bool
    relogin: bool
    human_retry: bool


def describe_prepare(code: str, agent_message: str = "", summary: dict | None = None) -> PrepareInfo:
    """Повідомлення для коду. agent_message використовується лише для успіху й невідомих кодів."""
    code = code or "browser_error"
    message = PREPARE_MESSAGES.get(code)
    if code == "checkout_ready":
        message = agent_message or message
    elif code == "checkout_incomplete" and summary:
        missing = []
        if summary.get("address_present") is False:
            missing.append("адреси")
        if summary.get("card_present") is False:
            missing.append("картки")
        if missing:
            message = f"У Vinted-акаунті бракує {' і '.join(missing)}."
    if message is None:
        message = agent_message or "Невідома відповідь Mac-агента."
    return PrepareInfo(
        code=code,
        message=message,
        next_step=NEXT_STEPS.get(code, ""),
        recoverable=code in RECOVERABLE_CODES,
        relogin=code in RELOGIN_CODES,
        human_retry=code in HUMAN_RETRY_CODES,
    )


def clean_summary(raw: object) -> dict | None:
    """Лише відомі поля summary з коректними типами; усе інше відкидається."""
    if not isinstance(raw, dict):
        return None
    out: dict = {}
    for key in ("total_cents", "shipping_cents"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            out[key] = val
    cur = raw.get("currency")
    if isinstance(cur, str) and 2 <= len(cur) <= 4 and cur.isalpha():
        out["currency"] = cur.upper()
    for key in ("address_present", "card_present"):
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    last4 = raw.get("card_last4")
    if isinstance(last4, str) and len(last4) == 4 and last4.isdigit():
        out["card_last4"] = last4
    delivery_label = raw.get("delivery_label")
    if isinstance(delivery_label, str):
        delivery_label = " ".join(delivery_label.split())
        if delivery_label:
            # A checkout label, not a recipient address. It is shown in the
            # same Telegram chat as the purchase confirmation.
            out["delivery_label"] = delivery_label[:160]
    return out or None


# ---- оплата (POST /v1/pay/{checkout_id}) ------------------------------------------------

@dataclass(frozen=True)
class PayInfo:
    code: str
    message: str
    status: str  # новий статус intent
    release: bool  # True: клік точно не виконано, спробу повертаємо
    show_cancel: bool = False


_NOT_CHARGED = "Нічого не списано."
_DO_NOT_REPEAT = "Перевірте акаунт Vinted і не оплачуйте вдруге."

# код -> (повідомлення, статус intent, release, show_cancel)
PAY_TABLE: dict[str, tuple[str, str, bool, bool]] = {
    "order_confirmed": ("✅ Vinted підтвердив замовлення.", "paid", False, False),
    "already_paid": ("Це замовлення вже оплачено.", "paid", False, False),
    "pay_clicked_unverified": (
        f"⚠️ Pay натиснуто, але Vinted не підтвердив замовлення. {_DO_NOT_REPEAT}",
        "pay_unverified", False, False,
    ),
    "three_ds_required": (
        "🔐 Потрібне підтвердження в банку (3-D Secure). Завершіть його у Chrome на Mac "
        "або в застосунку банку.",
        "three_ds_required", False, False,
    ),
    "pay_error": (
        f"⚠️ Помилка під час оплати: невідомо, чи вона пройшла. {_DO_NOT_REPEAT}",
        "pay_unverified", False, False,
    ),
    "amount_mismatch": (
        f"Сума в checkout змінилась і не збігається з підтвердженою. Оплату не виконано. {_NOT_CHARGED}",
        "confirmed", True, True,
    ),
    "not_ready": (
        f"Checkout уже не готовий (закрито або застарів). Оплату не виконано. {_NOT_CHARGED}",
        "awaiting_confirm", True, False,
    ),
    "would_click": (
        f"🧪 Пробний режим Mac (PAY_DRY=1): усі перевірки пройдено, Pay не натиснуто. {_NOT_CHARGED}",
        "confirmed", True, True,
    ),
    "pay_disabled": (
        f"Оплата вимкнена на Mac. {_NOT_CHARGED}", "confirmed", True, True,
    ),
    "agent_auth": (f"Mac відхилив секретний ключ сервера. {_NOT_CHARGED}", "confirmed", True, True),
    "agent_unconfigured": (
        f"Не налаштовано зв'язок із Mac. {_NOT_CHARGED}", "confirmed", True, True,
    ),
    "bad_request": (f"Некоректний запит до Mac. {_NOT_CHARGED}", "confirmed", True, True),
}


def describe_pay(code: str, maybe_sent: bool = False) -> PayInfo:
    """Результат оплати. Усе, про що не відомо точно, що клік не виконано, не повторюється."""
    code = code or "pay_error"
    if code in ("agent_unreachable", "agent_error"):
        if not maybe_sent:
            return PayInfo(
                code, f"Mac недоступний. Оплату не виконано. {_NOT_CHARGED}",
                "confirmed", True, True,
            )
        return PayInfo(
            code,
            f"⚠️ Немає відповіді Mac під час оплати: невідомо, чи вона пройшла. {_DO_NOT_REPEAT}",
            "pay_unverified", False, False,
        )
    row = PAY_TABLE.get(code)
    if row is None:
        return PayInfo(
            code,
            f"⚠️ Невідома відповідь Mac на оплату ({code[:40]}). {_DO_NOT_REPEAT}",
            "pay_unverified", False, False,
        )
    message, status, release, show_cancel = row
    return PayInfo(code, message, status, release, show_cancel)
