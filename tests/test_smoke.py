import asyncio
import json
from unittest.mock import AsyncMock

import pytest
import respx
from httpx import Response
from telegram import InlineKeyboardMarkup

from base import Item
from config import Config
from db import Watch, create_watch, delete_watch, get_watches, set_active
from dedupe import Dedupe
from ebay_parser import EbayParser
from scheduler import Scheduler
from telegram_bot import parse_watch_args
from telegram_poster import post_item
from vinted_parser import VintedParser


def make_item(platform: str = "ebay", item_id: str = "1", image_url: str = "https://img.test/1.jpg") -> Item:
    return Item(
        platform=platform,
        item_id=item_id,
        title="Test Watch",
        price=99.5,
        currency="USD",
        url="https://item.test/1",
        image_url=image_url,
    )


@pytest.mark.asyncio
async def test_dedupe_uses_composite_platform_item_id(tmp_path):
    dedupe = Dedupe(str(tmp_path / "items.db"))
    await dedupe.init_db()

    ebay_item = make_item(platform="ebay", item_id="same-id")
    vinted_item = make_item(platform="vinted", item_id="same-id")

    assert await dedupe.is_new(ebay_item) is True
    await dedupe.mark_posted(ebay_item)
    assert await dedupe.is_new(ebay_item) is False
    assert await dedupe.is_new(vinted_item) is True


@pytest.mark.asyncio
@respx.mock
async def test_ebay_parser_oauth():
    token_route = respx.post("https://api.ebay.com/identity/v1/oauth2/token").mock(
        return_value=Response(
            200,
            json={"access_token": "token-123", "expires_in": 7200},
        )
    )
    search_route = respx.get(
        "https://api.ebay.com/buy/browse/v1/item_summary/search"
    ).mock(
        return_value=Response(
            200,
            json={
                "itemSummaries": [
                    {
                        "itemId": "abc",
                        "title": "Vintage Watch",
                        "itemWebUrl": "https://ebay.test/abc",
                        "image": {"imageUrl": "https://img.test/abc.jpg"},
                        "price": {"value": "42.50", "currency": "USD"},
                    }
                ],
            },
        )
    )

    items = await EbayParser("client-id", "client-secret").fetch(
        keywords=["vintage", "watch"],
        price_min=10,
        price_max=100,
        category_ids="31387",
    )

    assert token_route.called
    assert search_route.called
    request = search_route.calls[0].request
    assert request.headers["Authorization"] == "Bearer token-123"
    assert request.url.params["q"] == "vintage watch"
    assert request.url.params["filter"] == "price:[10..100]"
    assert request.url.params["category_ids"] == "31387"
    assert items == [
        Item(
            platform="ebay",
            item_id="abc",
            title="Vintage Watch",
            price=42.5,
            currency="USD",
            url="https://ebay.test/abc",
            image_url="https://img.test/abc.jpg",
        )
    ]


@pytest.mark.asyncio
async def test_vinted_parser_params(monkeypatch):
    statuses: list[int] = []
    api_params: list[dict] = []

    class FakeRequestsResponse:
        def __init__(self, status_code: int, payload: dict | None = None):
            self.status_code = status_code
            self._payload = payload or {}

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError(f"unexpected status {self.status_code}")

        def json(self):
            return self._payload

    class FakeSession:
        def __init__(self):
            self.headers = {}

        def get(self, url, **kwargs):
            if url == "https://www.vinted.de/":
                statuses.append(200)
                return FakeRequestsResponse(200)
            if url == "https://www.vinted.de/api/v2/catalog/items":
                statuses.append(200)
                api_params.append(kwargs["params"])
                return FakeRequestsResponse(
                    200,
                    {
                "items": [
                    {
                        "id": 123,
                        "title": "Casio Watch",
                        "url": "https://vinted.test/items/123",
                        "photo": {"url": "https://img.test/123.jpg"},
                        "price": {"amount": "25.00", "currency_code": "EUR"},
                    }
                ]
                    },
                )
            raise AssertionError(f"unexpected URL {url}")

        def close(self):
            pass

    monkeypatch.setattr("vinted_parser.requests.Session", FakeSession)

    parser = VintedParser()
    items = await parser.fetch(
        keywords=["casio"],
        price_min=10,
        price_max=50,
        catalog_ids="123",
    )
    await parser.aclose()

    assert statuses == [200, 200]
    assert 401 not in statuses
    assert api_params == [
        {
            "per_page": 20,
            "order": "newest_first",
            "search_text": "casio",
            "price_from": 10,
            "price_to": 50,
            "catalog_ids": "123",
        }
    ]
    assert items == [
        Item(
            platform="vinted",
            item_id="123",
            title="Casio Watch",
            price=25.0,
            currency="EUR",
            url="https://vinted.test/items/123",
            image_url="https://img.test/123.jpg",
        )
    ]


@pytest.mark.asyncio
async def test_telegram_poster_sends_photo_with_caption_and_button(monkeypatch):
    bot = AsyncMock()
    bot.send_photo = AsyncMock()
    bot.send_message = AsyncMock()

    class FakeBot:
        def __init__(self, token: str):
            assert token == "token"

        async def send_photo(self, **kwargs):
            return await bot.send_photo(**kwargs)

        async def send_message(self, **kwargs):
            return await bot.send_message(**kwargs)

    monkeypatch.setattr("telegram_poster.Bot", FakeBot)
    item = make_item()

    assert await post_item(item, "token", "chat-id") is True

    bot.send_photo.assert_awaited_once()
    bot.send_message.assert_not_awaited()
    kwargs = bot.send_photo.await_args.kwargs
    assert kwargs["chat_id"] == "chat-id"
    assert kwargs["photo"] == item.image_url
    assert "Test Watch" in kwargs["caption"]
    assert "99.50 USD" in kwargs["caption"]
    assert isinstance(kwargs["reply_markup"], InlineKeyboardMarkup)
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == item.url


@pytest.mark.asyncio
async def test_scheduler_watch_lifecycle(monkeypatch, tmp_path):
    fetched_params: list[dict] = []
    fetch_started = asyncio.Event()

    class FakeParser:
        async def fetch(self, **params):
            fetched_params.append(params)
            fetch_started.set()
            return []

    async def fake_get_active_watches(db_path: str):
        assert db_path == str(tmp_path / "items.db")
        return [
            Watch(
                id=1,
                platform="ebay",
                url="",
                params_json=json.dumps(
                    {"keywords": ["omega"], "price_min": 10, "category_ids": "31387"}
                ),
                tag="watches",
                active=True,
                created_at="2026-08-12 00:00:00",
            )
        ]

    monkeypatch.setattr("scheduler.EbayParser", lambda app_id, app_secret: FakeParser())
    monkeypatch.setattr("scheduler.VintedParser", lambda: FakeParser())
    monkeypatch.setattr("scheduler.get_active_watches", fake_get_active_watches)

    scheduler = Scheduler(
        Config(
            ebay_client_id="client-id",
            ebay_client_secret="client-secret",
            telegram_bot_token="token",
            telegram_chat_id="chat",
            db_path=str(tmp_path / "items.db"),
            ebay_poll_seconds=300,
            vinted_poll_seconds=300,
            poll_jitter_seconds=0,
        )
    )

    await scheduler.sync_watches()
    await asyncio.wait_for(fetch_started.wait(), timeout=1)
    await scheduler.close()

    assert 1 in scheduler._tasks
    assert fetched_params == [
        {"keywords": ["omega"], "price_min": 10, "category_ids": "31387"}
    ]


def test_telegram_bot_parse_watch_args_for_ebay():
    parsed = parse_watch_args(
        [
            "ebay",
            "omega",
            "seamaster",
            "price_min=100",
            "price_max=500",
            "category_ids=31387",
            "tag=omega",
        ]
    )

    assert parsed.platform == "ebay"
    assert parsed.tag == "omega"
    assert json.loads(parsed.params_json) == {
        "price_min": 100.0,
        "price_max": 500.0,
        "category_ids": "31387",
        "keywords": ["omega", "seamaster"],
    }


def test_db_watch_lifecycle(tmp_path):
    db_path = str(tmp_path / "items.db")
    watch_id = create_watch(
        platform="vinted",
        params_json=json.dumps({"keywords": ["casio"]}),
        tag="casio",
        db_path=db_path,
    )

    watches = get_watches(db_path)
    assert len(watches) == 1
    assert watches[0].id == watch_id
    assert watches[0].active is True

    set_active(watch_id, False, db_path)
    assert get_watches(db_path)[0].active is False

    delete_watch(watch_id, db_path)
    assert get_watches(db_path) == []
