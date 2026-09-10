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


class Parser(ABC):
    @abstractmethod
    async def fetch(self, **params) -> List[Item]:
        """Return fetched marketplace items."""
        raise NotImplementedError
