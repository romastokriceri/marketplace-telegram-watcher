from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
import os

from dotenv import load_dotenv


load_dotenv()

logger = logging.getLogger(__name__)
DEFAULT_MAX_BID_LIMIT = Decimal("100")


def _optional_int(raw: str) -> int | None:
    raw = raw.strip()
    return int(raw) if raw else None


def _bool_env(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_model_list(raw: str) -> list[str]:
    return [m.strip() for m in raw.split(",") if m.strip()]


@dataclass(frozen=True)
class Config:
    ebay_client_id: str
    ebay_client_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_chat_id_filtered: str
    db_path: str
    access_db_path: str
    stats_db_path: str
    dedupe_db_path: str
    owner_chat_id: int | None
    owner_client_chat_id: int | None
    # eBay OAuth (3-legged, per-user) — окремо від client_credentials App-токена
    ebay_ru_name: str          # RuName з кабінету розробника eBay (redirect_uri)
    ebay_oauth_scope: str
    ebay_environment: str      # "production" або "sandbox"
    oauth_state_secret: str    # ключ для підпису state-параметра (HMAC)
    oauth_callback_port: int
    oauth_callback_base_url: str  # публічний https-URL вашого callback-сервера
    accounts_db_path: str
    accounts_encryption_key: str  # Fernet-ключ для шифрування токенів у БД
    snipes_db_path: str
    snipe_default_fire_offset_ms: int  # за скільки мс до кінця лоту стріляти
    purchase_intents_db_path: str  # confirm-to-pay заявки (без автооплати)
    checkout_prefs_db_path: str  # адреса / доставка / last4 для autofill
    ebay_daily_budget: int
    ebay_poll_seconds: int
    ebay_run_at_night: bool
    vinted_poll_seconds: int
    kleinanzeigen_poll_seconds: int
    poll_jitter_seconds: int
    # False (дефолт): аукціони в груповий "ebay"-топік разом з fixed-price.
    # True (EBAY_AUCTION_TO_OWNER_DM=1): аукціони в DM власнику watch.
    ebay_auction_to_owner_dm: bool
    ai_filter_enabled: bool
    openrouter_api_key: str  # deprecated constructor compatibility; not read from .env
    openrouter_model: str    # deprecated constructor compatibility
    openrouter_models: list[str]  # deprecated constructor compatibility
    ai_filter_prefs_db_path: str  # per-owner_chat_id on/off перемикач
                                   # (/ai_filter on|off), незалежний від
                                   # глобального AI_FILTER_ENABLED — той
                                   # лишається головним рубильником.
    photo_prefilter_enabled: bool  # локальний CLIP zero-shot пре-фільтр
                                    # фото (photo_prefilter.py) — відсіює
                                    # завідомо нерелевантні фото (картки,
                                    # скріншоти, людей, лого) ще ДО
                                    # виклику vision-LLM через AiFilter,
                                    # без жодного мережевого запиту. Діє
                                    # лише коли AI_FILTER_ENABLED теж
                                    # увімкнено (сенс лише як економія
                                    # перед ним) і лише для watches, де є
                                    # keywords (з них будуються
                                    # positive_prompts). Потребує важких
                                    # залежностей (torch/open_clip/pillow)
                                    # — якщо вони не встановлені,
                                    # scheduler.py сам це виявить і
                                    # відключить фічу з попередженням у
                                    # лог, не падаючи.
    day_start_hour: int
    night_start_hour: int
    day_target_rpm: float  # DEPRECATED: більше не читається scheduler'ом,
                            # лишено для сумісності зі старими .env/тестами.
                            # Ліміт eBay тепер керується через ebay_daily_budget.
    timezone: str
    group_topics_db_path: str
    enable_buy_button: bool
    # Після простою/рестарту: перший фетч watch лише сідить dedupe, без постингу.
    startup_seed_dedupe: bool
    # Не постити лоти старші за N хвилин (за published_at_ts). 0 = вимкнено.
    item_max_age_minutes: int  # inline «Придбати зараз» / «Написати продавцю»
    # Official third-party sniper integration.
    ebay_sniper_provider: str = ""
    bidslammer_api_key: str = ""
    ebay_sniper_max_bid_limit: Decimal = Decimal("0")
    # OmniRouter is the only active remote LLM gateway. The openrouter_* fields
    # above remain as constructor compatibility for existing local callers.
    omnirouter_api_key: str = ""
    omnirouter_base_url: str = "https://omnirouter.li/v1"
    omnirouter_models: list[str] | None = None
    ai_model: str = "auto"
    checkout_metrics_db_path: str = "data/checkout_metrics.db"
    feed_routing_mode: str = "main"
    vinted_feed_bot_token: str = ""
    ebay_feed_bot_token: str = ""
    vinted_feed_chat_id: str = ""
    ebay_feed_chat_id: str = ""


def load_config() -> Config:
    raw_provider_bid_limit = os.getenv("EBAY_SNIPER_MAX_BID_LIMIT", "").strip()
    try:
        provider_bid_limit = Decimal(raw_provider_bid_limit or DEFAULT_MAX_BID_LIMIT)
    except InvalidOperation as exc:
        raise ValueError("EBAY_SNIPER_MAX_BID_LIMIT must be a positive decimal") from exc
    if not provider_bid_limit.is_finite() or provider_bid_limit <= 0:
        raise ValueError("EBAY_SNIPER_MAX_BID_LIMIT must be a positive decimal")
    ai_model = os.getenv("AI_MODEL", "auto").strip() or "auto"
    configured_models = _parse_model_list(
        os.getenv("AI_MODELS", "") or os.getenv("OMNIROUTER_MODELS", "")
    )
    if configured_models:
        omnirouter_models = configured_models
    elif ai_model.lower() == "auto":
        omnirouter_models = [
            "gemini/gemini-3.1-flash-lite",
            "openrouter/google/gemini-3.1-flash-lite",
        ]
    else:
        omnirouter_models = [ai_model]
    omnirouter_api_key = (
        os.getenv("AI_API_KEY", "").strip()
        or os.getenv("OMNIROUTER_API_KEY", "").strip()
    )
    omnirouter_base_url = (
        os.getenv("AI_BASE_URL", "").strip()
        or os.getenv("OMNIROUTER_BASE_URL", "https://omnirouter.li/v1").strip()
    ).rstrip("/")
    legacy_openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if legacy_openrouter_key and not omnirouter_api_key:
        logger.warning(
            "OPENROUTER_API_KEY is ignored; set OMNIROUTER_API_KEY to use OmniRouter"
        )
    return Config(
        ebay_client_id=os.getenv("EBAY_CLIENT_ID", ""),
        ebay_client_secret=os.getenv("EBAY_CLIENT_SECRET", ""),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        telegram_chat_id_filtered=os.getenv("TELEGRAM_CHAT_ID_FILTERED", ""),
        db_path=os.getenv("DB_PATH", "data/items.db"),
        access_db_path=os.getenv("ACCESS_DB_PATH", "data/access.db"),
        stats_db_path=os.getenv("STATS_DB_PATH", "data/stats.db"),
        dedupe_db_path=os.getenv("DEDUPE_DB_PATH", "data/dedupe.db"),
        owner_chat_id=_optional_int(os.getenv("OWNER_CHAT_ID", "")),
        owner_client_chat_id=_optional_int(os.getenv("OWNER_CLIENT_CHAT_ID", "")),
        ebay_ru_name=os.getenv("EBAY_RU_NAME", ""),
        ebay_oauth_scope=os.getenv(
            "EBAY_OAUTH_SCOPE",
            "https://api.ebay.com/oauth/api_scope",
        ),
        ebay_environment=os.getenv("EBAY_ENVIRONMENT", "production"),
        oauth_state_secret=os.getenv("OAUTH_STATE_SECRET", ""),
        oauth_callback_port=int(os.getenv("OAUTH_CALLBACK_PORT", "8443")),
        oauth_callback_base_url=os.getenv("OAUTH_CALLBACK_BASE_URL", ""),
        accounts_db_path=os.getenv("ACCOUNTS_DB_PATH", "data/accounts.db"),
        accounts_encryption_key=os.getenv("ACCOUNTS_ENCRYPTION_KEY", ""),
        snipes_db_path=os.getenv("SNIPES_DB_PATH", "data/snipes.db"),
        snipe_default_fire_offset_ms=int(os.getenv("SNIPE_DEFAULT_FIRE_OFFSET_MS", "120000")),
        purchase_intents_db_path=os.getenv(
            "PURCHASE_INTENTS_DB_PATH", "data/purchase_intents.db"
        ),
        checkout_prefs_db_path=os.getenv(
            "CHECKOUT_PREFS_DB_PATH", "data/checkout_prefs.db"
        ),
        ebay_daily_budget=int(os.getenv("EBAY_DAILY_BUDGET", "4800")),
        ebay_poll_seconds=int(os.getenv("EBAY_POLL_SECONDS", "300")),
        ebay_run_at_night=_bool_env(os.getenv("EBAY_RUN_AT_NIGHT", "0")),
        vinted_poll_seconds=int(os.getenv("VINTED_POLL_SECONDS", "5")),
        kleinanzeigen_poll_seconds=int(os.getenv("KLEINANZEIGEN_POLL_SECONDS", "60")),
        poll_jitter_seconds=int(os.getenv("POLL_JITTER_SECONDS", "2")),
        ebay_auction_to_owner_dm=_bool_env(os.getenv("EBAY_AUCTION_TO_OWNER_DM", "0")),
        ai_filter_enabled=_bool_env(os.getenv("AI_FILTER_ENABLED", "0")),
        # Preserve reading old values for config introspection only. Active AI
        # clients below use omnirouter_* exclusively.
        openrouter_api_key=legacy_openrouter_key,
        openrouter_model=os.getenv("OPENROUTER_MODEL", ""),
        openrouter_models=_parse_model_list(os.getenv("OPENROUTER_MODELS", "")),
        ai_filter_prefs_db_path=os.getenv(
            "AI_FILTER_PREFS_DB_PATH", "data/ai_filter_prefs.db"
        ),
        photo_prefilter_enabled=_bool_env(os.getenv("PHOTO_PREFILTER_ENABLED", "0")),
        day_start_hour=int(os.getenv("DAY_START_HOUR", "8")),
        night_start_hour=int(os.getenv("NIGHT_START_HOUR", "22")),
        day_target_rpm=float(os.getenv("DAY_TARGET_RPM", "2.5")),
        timezone=os.getenv("TIMEZONE", "Europe/Berlin"),
        group_topics_db_path=os.getenv("GROUP_TOPICS_DB_PATH", "data/group_topics.db"),
        enable_buy_button=_bool_env(os.getenv("ENABLE_BUY_BUTTON", "1")),
        startup_seed_dedupe=_bool_env(os.getenv("STARTUP_SEED_DEDUPE", "1")),
        item_max_age_minutes=int(os.getenv("ITEM_MAX_AGE_MINUTES", "5")),
        ebay_sniper_provider=os.getenv("EBAY_SNIPER_PROVIDER", "").strip().lower(),
        bidslammer_api_key=os.getenv("BIDSLAMMER_API_KEY", "").strip(),
        ebay_sniper_max_bid_limit=provider_bid_limit,
        omnirouter_api_key=omnirouter_api_key,
        omnirouter_base_url=omnirouter_base_url,
        omnirouter_models=omnirouter_models,
        ai_model=ai_model,
        checkout_metrics_db_path=os.getenv(
            "CHECKOUT_METRICS_DB_PATH", "data/checkout_metrics.db"
        ),
        feed_routing_mode=(
            os.getenv("FEED_ROUTING_MODE", "main").strip().lower() or "main"
        ),
        vinted_feed_bot_token=os.getenv("VINTED_FEED_BOT_TOKEN", "").strip(),
        ebay_feed_bot_token=os.getenv("EBAY_FEED_BOT_TOKEN", "").strip(),
        vinted_feed_chat_id=os.getenv("VINTED_FEED_CHAT_ID", "").strip(),
        ebay_feed_chat_id=os.getenv("EBAY_FEED_CHAT_ID", "").strip(),
    )
