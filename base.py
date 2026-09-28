from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Item:
    platform: str
    item_id: str
    title: str
    price: float
    currency: str
    url: str
    image_url: str
    is_apartment: Optional[bool] = None
    pets_allowed: Optional[str] = None
    description: str = ""
    # 10.09.2026: тип лістингу для eBay ("FIXED_PRICE" | "AUCTION"), взятий
    # з поля buyingOptions Browse API (ebay_parser.py). Дефолт "FIXED_PRICE"
    # безпечний для Vinted/Kleinanzeigen, які це поле не заповнюють —
    # ніде далі по пайплайну (scheduler.py) не потрібно перевіряти platform
    # окремо від listing_type, бо для не-eBay воно завжди буде дефолтним.
    listing_type: str = "FIXED_PRICE"
    # Unix-час публікації з відповіді API (якщо є). Для діагностики
    # "прихованої черги" Vinted: порівняти з моментом, коли парсер побачив лот.
    published_at_ts: float | None = None
    # Ключі user.* з catalog-item (діагностика фільтра вік/відгуки).
    seller_meta: dict = field(default_factory=dict)
    # eBay AUCTION (Browse summary) — для caption / підказки ставки.
    bid_count: int | None = None
    buy_it_now_price: float | None = None
    minimum_to_bid: float | None = None
    auction_end_ts: float | None = None


class Parser(ABC):
    @abstractmethod
    async def fetch(self, **params) -> List[Item]:
        """Return fetched marketplace items."""
        raise NotImplementedError
