from dataclasses import dataclass
import os

from dotenv import load_dotenv


load_dotenv()


@dataclass(frozen=True)
class Config:
    ebay_client_id: str
    ebay_client_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    db_path: str
    ebay_poll_seconds: int
    vinted_poll_seconds: int
    poll_jitter_seconds: int


def load_config() -> Config:
    return Config(
        ebay_client_id=os.getenv("EBAY_CLIENT_ID", ""),
        ebay_client_secret=os.getenv("EBAY_CLIENT_SECRET", ""),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        db_path=os.getenv("DB_PATH", "items.db"),
        ebay_poll_seconds=int(os.getenv("EBAY_POLL_SECONDS", "300")),
        vinted_poll_seconds=int(os.getenv("VINTED_POLL_SECONDS", "300")),
        poll_jitter_seconds=int(os.getenv("POLL_JITTER_SECONDS", "15")),
    )
