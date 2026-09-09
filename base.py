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


class Parser(ABC):
    @abstractmethod
    async def fetch(self, **params) -> List[Item]:
        """Return fetched marketplace items."""
        raise NotImplementedError