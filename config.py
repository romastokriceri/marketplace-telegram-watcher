from dataclasses import dataclass
import os

from dotenv import load_dotenv


load_dotenv()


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
    ebay_daily_budget: int
    ebay_poll_seconds: int
    vinted_poll_seconds: int
    kleinanzeigen_poll_seconds: int
    poll_jitter_seconds: int
    # 10.09.2026: eBay-аукціони (buyingOptions=AUCTION) раніше йшли в той
    # самий потік, що й fixed-price лоти, невідрізненними одне від одного —
    # окремого призначення для них не існувало. Коли True, ebay_parser
    # позначені як AUCTION Item'и в scheduler._post_destination йдуть
    # напряму в особистий чат власника watch (watch.owner_chat_id), а не в
    # груповий "ebay"-топік — аукціон типово вимагає швидкої особистої
    # реакції (сніп), тож не має сенсу губити його серед fixed-price потоку.
    ebay_auction_to_owner_dm: bool
    ai_filter_enabled: bool
    openrouter_api_key: str
    openrouter_model: str      # DEPRECATED: більше не читається AiFilter'ом
                                # напряму, лишено для сумісності зі старими
                                # .env/тестами. Список моделей і ротація —
                                # через openrouter_models / OPENROUTER_MODELS.
    openrouter_models: list[str]  # OPENROUTER_MODELS з .env, через кому.
                                   # Порожній список -> AiFilter бере свій
                                   # вбудований DEFAULT_MODELS (актуальні
                                   # безкоштовні vision-моделі OpenRouter).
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


def load_config() -> Config:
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
        snipe_default_fire_offset_ms=int(os.getenv("SNIPE_DEFAULT_FIRE_OFFSET_MS", "3000")),
        purchase_intents_db_path=os.getenv(
            "PURCHASE_INTENTS_DB_PATH", "data/purchase_intents.db"
        ),
        ebay_daily_budget=int(os.getenv("EBAY_DAILY_BUDGET", "4800")),
        ebay_poll_seconds=int(os.getenv("EBAY_POLL_SECONDS", "300")),
        vinted_poll_seconds=int(os.getenv("VINTED_POLL_SECONDS", "5")),
        kleinanzeigen_poll_seconds=int(os.getenv("KLEINANZEIGEN_POLL_SECONDS", "60")),
        poll_jitter_seconds=int(os.getenv("POLL_JITTER_SECONDS", "2")),
        ebay_auction_to_owner_dm=_bool_env(os.getenv("EBAY_AUCTION_TO_OWNER_DM", "1")),
        ai_filter_enabled=_bool_env(os.getenv("AI_FILTER_ENABLED", "0")),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
        openrouter_model=os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free"),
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
        item_max_age_minutes=int(os.getenv("ITEM_MAX_AGE_MINUTES", "10")),
    )
