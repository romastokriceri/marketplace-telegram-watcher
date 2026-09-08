from dataclasses import dataclass
import os

from dotenv import load_dotenv


load_dotenv()


def _int_or_none(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


@dataclass(frozen=True)
class Config:
    ebay_client_id: str
    ebay_client_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    db_path: str
    dedupe_db_path: str
    access_db_path: str
    stats_db_path: str
    owner_chat_id: int | None
    owner_client_chat_id: int | None
    ebay_poll_seconds: int
    vinted_poll_seconds: int
    kleinanzeigen_poll_seconds: int
    poll_jitter_seconds: int
    openrouter_api_key: str
    ai_filter_enabled: bool
    ai_filter_prefs_db_path: str


def load_config() -> Config:
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    return Config(
        ebay_client_id=os.getenv("EBAY_CLIENT_ID") or os.getenv("EBAY_APP_ID", ""),
        ebay_client_secret=os.getenv("EBAY_CLIENT_SECRET", ""),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=telegram_chat_id,
        db_path=os.getenv("DB_PATH") or os.getenv("VINTED_EBAY_AUTOPOST_DB", "data/watches.db"),
        dedupe_db_path=os.getenv("DEDUPE_DB_PATH", "data/dedupe.db"),
        access_db_path=os.getenv("ACCESS_DB_PATH", "data/access.db"),
        stats_db_path=os.getenv("STATS_DB_PATH", "data/stats.db"),
        owner_chat_id=_int_or_none(os.getenv("OWNER_CHAT_ID", "")) or _int_or_none(telegram_chat_id),
        owner_client_chat_id=_int_or_none(os.getenv("OWNER_CLIENT_CHAT_ID", "")),
        ebay_poll_seconds=int(os.getenv("EBAY_POLL_SECONDS", "300")),
        vinted_poll_seconds=int(os.getenv("VINTED_POLL_SECONDS", "300")),
        kleinanzeigen_poll_seconds=int(os.getenv("KLEINANZEIGEN_POLL_SECONDS", "300")),
        poll_jitter_seconds=int(os.getenv("POLL_JITTER_SECONDS", "15")),
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", ""),
        ai_filter_enabled=os.getenv("AI_FILTER", "").strip().lower() in ("1", "true", "yes"),
        ai_filter_prefs_db_path=os.getenv("AI_FILTER_PREFS_DB_PATH", "data/ai_filter_prefs.db"),
    )
