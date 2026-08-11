from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List


@dataclass
class Item:
    platform: str
    item_id: str
    title: str
    price: float
    currency: str
    url: str
    image_url: str


class Parser(ABC):
    @abstractmethod
    async def fetch(self, **params) -> List[Item]:
        """Return fetched marketplace items."""
        raise NotImplementedError
