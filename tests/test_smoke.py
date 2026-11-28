import asyncio
import json
from unittest.mock import AsyncMock, ANY
from types import SimpleNamespace

import pytest
import respx
from httpx import Response
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest

from base import Item
from config import Config, load_config
from db import Watch, create_watch, delete_watch, get_watches, set_active
from dedupe import Dedupe
from ebay_parser import EbayParser
import group_topics
import vinted_extractors
from scheduler import Scheduler
from telegram_bot import parse_ebay_link, parse_vinted_link
from telegram_poster import build_caption, post_item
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


def make_config(tmp_path) -> Config:
    return Config(
        ebay_client_id="client-id",
        ebay_client_secret="client-secret",
        telegram_bot_token="token",
        telegram_chat_id="chat",
        telegram_chat_id_filtered="",
        db_path=str(tmp_path / "watches.db"),
        dedupe_db_path=str(tmp_path / "dedupe.db"),
        access_db_path=str(tmp_path / "access.db"),
        stats_db_path=str(tmp_path / "stats.db"),
        owner_chat_id=111,
        owner_client_chat_id=222,
        ebay_ru_name="",
        ebay_oauth_scope="scope",
        ebay_environment="production",
        oauth_state_secret="secret",
        oauth_callback_port=8443,
        oauth_callback_base_url="https://example.test",
        accounts_db_path=str(tmp_path / "accounts.db"),
        accounts_encryption_key="",
        snipes_db_path=str(tmp_path / "snipes.db"),
        snipe_default_fire_offset_ms=3000,
        purchase_intents_db_path=str(tmp_path / "purchase_intents.db"),
        checkout_prefs_db_path=str(tmp_path / "checkout_prefs.db"),
        ebay_daily_budget=4800,
        ebay_poll_seconds=300,
        ebay_run_at_night=False,
        vinted_poll_seconds=300,
        kleinanzeigen_poll_seconds=60,
        poll_jitter_seconds=0,
        ebay_auction_to_owner_dm=True,
        ai_filter_enabled=False,
        openrouter_api_key="",
        openrouter_model="meta-llama/llama-3.3-70b-instruct:free",
        openrouter_models=[],
        ai_filter_prefs_db_path=str(tmp_path / "ai_filter_prefs.db"),
        photo_prefilter_enabled=False,
        day_start_hour=0,
        night_start_hour=0,
        day_target_rpm=0,
        timezone="Europe/Berlin",
        group_topics_db_path=str(tmp_path / "group_topics.db"),
        enable_buy_button=True,
        startup_seed_dedupe=False,
        item_max_age_minutes=0,
    )


def test_vinted_extractors_treat_empty_values_as_failures(monkeypatch):
    strategies = {
        "photo": ["photo.full_size_url", "photo.url", "photos.0.url"],
    }
    monkeypatch.setattr(vinted_extractors, "FIELD_STRATEGIES", strategies)

    raw = {
        "photo": {"full_size_url": "", "url": ""},
        "photos": [{"url": "https://img.test/fallback.jpg"}],
    }

    assert vinted_extractors.extract_field(raw, "photo") == "https://img.test/fallback.jpg"


def test_vinted_extractor_verify_and_approve(monkeypatch):
    strategies = {"photo": ["photo.url"]}
    monkeypatch.setattr(vinted_extractors, "FIELD_STRATEGIES", strategies)
    monkeypatch.setattr(vinted_extractors, "PENDING_EXTRACTORS", {})

    verify = vinted_extractors.verify_proposed_path(
        field="photo",
        path="photos.0.full_size_url",
        fail_samples=[
            {
                "photo": {"url": ""},
                "photos": [{"full_size_url": "https://img.test/new.jpg"}],
            }
        ],
        ok_samples=[
            {
                "photo": {"url": "https://img.test/old.jpg"},
                "photos": [{"full_size_url": "https://img.test/new-ok.jpg"}],
            }
        ],
    )

    assert verify.ok is True
    assert strategies["photo"] == ["photo.url"]

    pending = vinted_extractors.create_pending_extractor("photo", "photos.0.full_size_url", verify)
    assert strategies["photo"] == ["photo.url"]

    applied = vinted_extractors.approve_pending_extractor(pending.id)

    assert applied == pending
    assert strategies["photo"][0] == "photos.0.full_size_url"


@pytest.mark.asyncio
async def test_diagnose_field_uses_omnirouter_client():
    class FakeAiClient:
        api_key = "key"

        def __init__(self):
            self.calls = []

        async def chat_completion(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "choices": [
                    {"message": {"content": '{"path":"photos.0.full_size_url"}'}}
                ]
            }

    client = FakeAiClient()
    path = await vinted_extractors.diagnose_field(
        field="photo",
        fail_samples=[{"photos": [{"full_size_url": "https://img.test/1.jpg"}]}],
        ok_samples=[],
        ai_client=client,
    )

    assert path == "photos.0.full_size_url"
    assert client.calls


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
                        "itemId": "123456789012",
                        "title": "Vintage Watch",
                        "itemWebUrl": "https://www.ebay.com/itm/abc",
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
            item_id="123456789012",
            title="Vintage Watch",
            price=42.5,
            currency="USD",
            url="https://www.ebay.com/itm/abc",
            image_url="https://img.test/abc.jpg",
        )
    ]


@pytest.mark.asyncio
async def test_vinted_parser_params(monkeypatch):
    monkeypatch.setenv("VINTED_USE_CURL_CFFI", "0")
    statuses: list[int] = []
    api_params: list[dict] = []

    class FakeRequestsResponse:
        def __init__(self, status_code: int, payload: dict | None = None):
            self.status_code = status_code
            self._payload = payload or {}
            self.headers = {"Content-Type": "application/json"}
            import json as _json

            self.text = _json.dumps(self._payload) if payload is not None else ""

        def raise_for_status(self):
            if self.status_code >= 400:
                raise AssertionError(f"unexpected status {self.status_code}")

        def json(self):
            return self._payload

    class FakeSession:
        def __init__(self, *args, **kwargs):
            self.headers = {}
            self.cookies = {}

        def get(self, url, **kwargs):
            if url == "https://www.vinted.de/":
                statuses.append(200)
                return FakeRequestsResponse(200, {})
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
        def __init__(self, token: str, **kwargs):
            assert token == "token"

        async def initialize(self):
            pass

        async def send_photo(self, **kwargs):
            return await bot.send_photo(**kwargs)

        async def send_message(self, **kwargs):
            return await bot.send_message(**kwargs)

    monkeypatch.setattr("telegram_poster._bots", {})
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
async def test_telegram_poster_falls_back_to_text_when_photo_fails(monkeypatch):
    bot = AsyncMock()
    bot.send_photo = AsyncMock(side_effect=BadRequest("Failed to get http url content"))
    bot.send_message = AsyncMock()

    class FakeBot:
        def __init__(self, token: str, **kwargs):
            assert token == "token"

        async def initialize(self):
            pass

        async def send_photo(self, **kwargs):
            return await bot.send_photo(**kwargs)

        async def send_message(self, **kwargs):
            return await bot.send_message(**kwargs)

    monkeypatch.setattr("telegram_poster._bots", {})
    monkeypatch.setattr("telegram_poster.Bot", FakeBot)

    assert await post_item(make_item(platform="vinted"), "token", "chat-id") is True

    bot.send_photo.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == "chat-id"


def test_telegram_caption_marks_ai_rejected_item():
    caption = build_caption(make_item(), tag="AI_FILTER_REJECTED")

    assert caption.startswith("AI FILTER: NOT PASSED")
    assert "Tag: AI_FILTER_REJECTED" in caption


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
                owner_chat_id=333,
            )
        ]

    monkeypatch.setattr("scheduler.EbayParser", lambda app_id, app_secret, marketplace="de": FakeParser())
    monkeypatch.setattr("scheduler.VintedParser", lambda domain="de": FakeParser())
    monkeypatch.setattr("scheduler.get_active_watches", fake_get_active_watches)
    monkeypatch.setattr("scheduler.access.get_user", lambda chat_id, db_path: SimpleNamespace(active=True))

    config = make_config(tmp_path)
    config = Config(
        **{
            **config.__dict__,
            "db_path": str(tmp_path / "items.db"),
        }
    )
    scheduler = Scheduler(config)

    await scheduler.sync_watches()
    await asyncio.wait_for(fetch_started.wait(), timeout=1)
    await scheduler.close()

    assert len(scheduler._tasks) == 1
    assert fetched_params == [
        {"keywords": ["omega"], "price_min": 10, "category_ids": "31387"}
    ]


@pytest.mark.asyncio
async def test_scheduler_dedupe_flow(monkeypatch, tmp_path):
    new_item = make_item(platform="ebay", item_id="new")
    old_item = make_item(platform="ebay", item_id="old")

    class FakeParser:
        async def fetch(self, **params):
            return [new_item, old_item]

    class FakeDedupe:
        async def init_db(self):
            pass

        async def is_new(self, item):
            return item.item_id == "new"

        mark_posted = AsyncMock()

    post_item_mock = AsyncMock(return_value=True)

    monkeypatch.setattr("scheduler.EbayParser", lambda app_id, app_secret, marketplace="de": FakeParser())
    monkeypatch.setattr("scheduler.VintedParser", lambda domain="de": FakeParser())
    monkeypatch.setattr("scheduler.post_item", post_item_mock)
    monkeypatch.setattr("scheduler.access.get_user", lambda chat_id, db_path: SimpleNamespace(active=True))

    scheduler = Scheduler(make_config(tmp_path))
    scheduler.dedupe = FakeDedupe()
    watch = Watch(
        id=1,
        platform="ebay",
        url="https://www.ebay.de/sch/i.html?_nkw=omega",
        params_json=json.dumps({"keywords": ["omega"]}),
        tag="omega",
        active=True,
        owner_chat_id=333,
        created_at="2026-08-12 00:00:00",
    )

    await scheduler._run_watch(watch)

    post_item_mock.assert_awaited_once_with(
        new_item,
        "token",
        "333",
        tag="omega",
        message_thread_id=None,
        purchase_intents_db_path=ANY,
        enable_buy_button=ANY,
    )
    scheduler.dedupe.mark_posted.assert_awaited_once_with(new_item)


@pytest.mark.asyncio
async def test_scheduler_groups_identical_watches_but_posts_to_each_owner(monkeypatch, tmp_path):
    item = make_item(platform="ebay", item_id="grouped")
    fetch_count = 0

    class FakeParser:
        async def fetch(self, **params):
            nonlocal fetch_count
            fetch_count += 1
            return [item]

    class FakeDedupe:
        async def init_db(self):
            pass

        async def is_new(self, item):
            return True

        mark_posted = AsyncMock()

    post_item_mock = AsyncMock(return_value=True)

    monkeypatch.setattr("scheduler.post_item", post_item_mock)
    monkeypatch.setattr("scheduler.access.get_user", lambda chat_id, db_path: SimpleNamespace(active=True))

    scheduler = Scheduler(make_config(tmp_path))
    scheduler.parsers["ebay"] = FakeParser()
    scheduler.dedupe = FakeDedupe()
    params_json = json.dumps({"keywords": ["omega"], "marketplace": "de"})
    group = scheduler._group_watches(
        [
            Watch(1, "ebay", "", params_json, "omega", True, "2026-08-12 00:00:00", 333),
            Watch(2, "ebay", "", params_json, "omega", True, "2026-08-12 00:00:00", 444),
        ]
    )

    await scheduler._run_group(next(iter(group.values())))

    assert fetch_count == 1
    assert post_item_mock.await_count == 2
    post_item_mock.assert_any_await(
        item,
        "token",
        "333",
        tag="omega",
        message_thread_id=None,
        purchase_intents_db_path=ANY,
        enable_buy_button=ANY,
    )
    post_item_mock.assert_any_await(
        item,
        "token",
        "444",
        tag="omega",
        message_thread_id=None,
        purchase_intents_db_path=ANY,
        enable_buy_button=ANY,
    )
    scheduler.dedupe.mark_posted.assert_awaited_once_with(item)


@pytest.mark.asyncio
async def test_scheduler_posts_to_registered_group_topic(monkeypatch, tmp_path):
    item = make_item(platform="ebay", item_id="topic")

    class FakeParser:
        async def fetch(self, **params):
            return [item]

    class FakeDedupe:
        async def init_db(self):
            pass

        async def is_new(self, item):
            return True

        mark_posted = AsyncMock()

    post_item_mock = AsyncMock(return_value=True)

    monkeypatch.setattr("scheduler.post_item", post_item_mock)
    monkeypatch.setattr("scheduler.access.get_user", lambda chat_id, db_path: SimpleNamespace(active=True))

    config = make_config(tmp_path)
    group_topics.set_topic(
        owner_chat_id=333,
        topic_key="ebay",
        group_chat_id=-100123,
        message_thread_id=456,
        db_path=config.group_topics_db_path,
    )

    scheduler = Scheduler(config)
    scheduler.parsers["ebay"] = FakeParser()
    scheduler.dedupe = FakeDedupe()

    await scheduler._run_watch(
        Watch(
            1,
            "ebay",
            "",
            json.dumps({"keywords": ["omega"], "marketplace": "de"}),
            "omega",
            True,
            "2026-08-12 00:00:00",
            333,
        )
    )

    post_item_mock.assert_awaited_once_with(
        item,
        "token",
        "-100123",
        tag="omega",
        message_thread_id=456,
        purchase_intents_db_path=ANY,
        enable_buy_button=ANY,
    )
    scheduler.dedupe.mark_posted.assert_awaited_once_with(item)


@pytest.mark.asyncio
async def test_scheduler_skips_inactive_owner(monkeypatch, tmp_path):
    item = make_item(platform="ebay", item_id="inactive-owner")

    class FakeParser:
        async def fetch(self, **params):
            return [item]

    class FakeDedupe:
        async def init_db(self):
            pass

        async def is_new(self, item):
            return True

        mark_posted = AsyncMock()

    post_item_mock = AsyncMock(return_value=True)

    monkeypatch.setattr("scheduler.post_item", post_item_mock)
    monkeypatch.setattr("scheduler.access.get_user", lambda chat_id, db_path: SimpleNamespace(active=False))

    scheduler = Scheduler(make_config(tmp_path))
    scheduler.parsers["ebay"] = FakeParser()
    scheduler.dedupe = FakeDedupe()
    watch = Watch(
        1,
        "ebay",
        "",
        json.dumps({"keywords": ["omega"], "marketplace": "de"}),
        "omega",
        True,
        "2026-08-12 00:00:00",
        333,
    )

    await scheduler._run_watch(watch)

    post_item_mock.assert_not_awaited()
    scheduler.dedupe.mark_posted.assert_not_awaited()


def test_config_env_names(monkeypatch):
    expected = {
        "EBAY_CLIENT_ID",
        "EBAY_CLIENT_SECRET",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_CHAT_ID_FILTERED",
        "DB_PATH",
        "DEDUPE_DB_PATH",
        "ACCESS_DB_PATH",
        "STATS_DB_PATH",
        "OWNER_CHAT_ID",
        "OWNER_CLIENT_CHAT_ID",
        "EBAY_RU_NAME",
        "EBAY_OAUTH_SCOPE",
        "EBAY_ENVIRONMENT",
        "OAUTH_STATE_SECRET",
        "OAUTH_CALLBACK_PORT",
        "OAUTH_CALLBACK_BASE_URL",
        "ACCOUNTS_DB_PATH",
        "ACCOUNTS_ENCRYPTION_KEY",
        "EBAY_DAILY_BUDGET",
        "EBAY_POLL_SECONDS",
        "VINTED_POLL_SECONDS",
        "VINTED_USE_CURL_CFFI",
        "VINTED_CURL_IMPERSONATE",
        "KLEINANZEIGEN_POLL_SECONDS",
        "POLL_JITTER_SECONDS",
        "AI_FILTER_ENABLED",
        "AI_API_KEY",
        "AI_BASE_URL",
        "AI_MODEL",
        "AI_MODELS",
        "DEBUG_DUMP_DIR",
        "DEBUG_DUMP_ENABLED",
        "DEBUG_CLOUD_ALERTS",
        "DEBUG_CLOUD_MIN_LEVEL",
        "DEBUG_CLOUD_COOLDOWN_SECONDS",
        "BETTERSTACK_SOURCE_TOKEN",
        "BETTERSTACK_INGEST_HOST",
        "VINTED_SKIP_ZERO_FEEDBACK",
        "SELLER_MIN_ACCOUNT_AGE_ENABLED",
        "SELLER_MIN_ACCOUNT_AGE_DAYS",
        "DAY_START_HOUR",
        "NIGHT_START_HOUR",
        "DAY_TARGET_RPM",
        "TIMEZONE",
        "GROUP_TOPICS_DB_PATH",
        "PURCHASE_INTENTS_DB_PATH",
        "SNIPES_DB_PATH",
        "SNIPE_DEFAULT_FIRE_OFFSET_MS",
        "EBAY_SNIPER_PROVIDER",
        "BIDSLAMMER_API_KEY",
        "EBAY_SNIPER_MAX_BID_LIMIT",
        "ENABLE_BUY_BUTTON",
        "VINTED_PLAYWRIGHT_CATALOG",
        "VINTED_CHECKOUT_PREP",
        "STARTUP_SEED_DEDUPE",
        "ITEM_MAX_AGE_MINUTES",
    }
    env_example_keys = {
        line.split("=", 1)[0]
        for line in open(".env.example", encoding="utf-8")
        if line.strip() and not line.startswith("#")
    }

    values = {
            "EBAY_CLIENT_ID": "client-id",
            "EBAY_CLIENT_SECRET": "client-secret",
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHAT_ID": "chat",
            "TELEGRAM_CHAT_ID_FILTERED": "filtered",
            "DB_PATH": "data/watches.db",
            "DEDUPE_DB_PATH": "data/dedupe.db",
            "ACCESS_DB_PATH": "data/access.db",
            "STATS_DB_PATH": "data/stats.db",
            "OWNER_CHAT_ID": "111",
            "OWNER_CLIENT_CHAT_ID": "222",
            "EBAY_RU_NAME": "runame",
            "EBAY_OAUTH_SCOPE": "scope",
            "EBAY_ENVIRONMENT": "production",
            "OAUTH_STATE_SECRET": "secret",
            "OAUTH_CALLBACK_PORT": "8444",
            "OAUTH_CALLBACK_BASE_URL": "https://example.test",
            "ACCOUNTS_DB_PATH": "data/accounts.db",
            "ACCOUNTS_ENCRYPTION_KEY": "key",
            "EBAY_DAILY_BUDGET": "1234",
            "EBAY_POLL_SECONDS": "11",
            "VINTED_POLL_SECONDS": "22",
            "VINTED_USE_CURL_CFFI": "1",
            "VINTED_CURL_IMPERSONATE": "chrome131",
            "KLEINANZEIGEN_POLL_SECONDS": "33",
            "POLL_JITTER_SECONDS": "3",
            "AI_FILTER_ENABLED": "1",
            "AI_API_KEY": "omni-key",
            "AI_BASE_URL": "https://omnirouter.li/v1",
            "AI_MODEL": "auto",
            "AI_MODELS": "gemini/gemini-3.1-flash-lite,openrouter/google/gemini-3.1-flash-lite",
            "DEBUG_DUMP_DIR": "debug_dumps",
            "DEBUG_DUMP_ENABLED": "1",
            "DEBUG_CLOUD_ALERTS": "1",
            "DEBUG_CLOUD_MIN_LEVEL": "ERROR",
            "DEBUG_CLOUD_COOLDOWN_SECONDS": "60",
            "BETTERSTACK_SOURCE_TOKEN": "bs-token",
            "BETTERSTACK_INGEST_HOST": "s1.eu-nbg-2.betterstackdata.com",
            "VINTED_SKIP_ZERO_FEEDBACK": "1",
            "SELLER_MIN_ACCOUNT_AGE_ENABLED": "1",
            "SELLER_MIN_ACCOUNT_AGE_DAYS": "365",
            "DAY_START_HOUR": "7",
            "NIGHT_START_HOUR": "23",
            "DAY_TARGET_RPM": "1.5",
            "TIMEZONE": "Europe/Berlin",
            "GROUP_TOPICS_DB_PATH": "data/group_topics.db",
            "PURCHASE_INTENTS_DB_PATH": "data/purchase_intents.db",
            "SNIPES_DB_PATH": "data/snipes.db",
            "SNIPE_DEFAULT_FIRE_OFFSET_MS": "3000",
            "EBAY_SNIPER_PROVIDER": "bidslammer_api",
            "BIDSLAMMER_API_KEY": "test-key",
            "EBAY_SNIPER_MAX_BID_LIMIT": "100",
            "ENABLE_BUY_BUTTON": "1",
            "VINTED_PLAYWRIGHT_CATALOG": "1",
            "VINTED_CHECKOUT_PREP": "1",
            "STARTUP_SEED_DEDUPE": "1",
            "ITEM_MAX_AGE_MINUTES": "5",
        }
    for key in expected:
        monkeypatch.setenv(key, values[key])

    config = load_config()

    assert expected <= env_example_keys
    assert config.purchase_intents_db_path == "data/purchase_intents.db"
    assert config.startup_seed_dedupe is True
    assert config.item_max_age_minutes == 5
    assert config.snipes_db_path == "data/snipes.db"
    assert config.ebay_client_id == "client-id"
    assert config.ebay_client_secret == "client-secret"
    assert config.telegram_bot_token == "token"
    assert config.telegram_chat_id == "chat"
    assert config.telegram_chat_id_filtered == "filtered"
    assert config.db_path == "data/watches.db"
    assert config.dedupe_db_path == "data/dedupe.db"
    assert config.access_db_path == "data/access.db"
    assert config.stats_db_path == "data/stats.db"
    assert config.owner_chat_id == 111
    assert config.owner_client_chat_id == 222
    assert config.ebay_ru_name == "runame"
    assert config.ebay_oauth_scope == "scope"
    assert config.ebay_environment == "production"
    assert config.oauth_state_secret == "secret"
    assert config.oauth_callback_port == 8444
    assert config.oauth_callback_base_url == "https://example.test"
    assert config.accounts_db_path == "data/accounts.db"
    assert config.accounts_encryption_key == "key"
    assert config.ebay_daily_budget == 1234
    assert config.ebay_poll_seconds == 11
    assert config.vinted_poll_seconds == 22
    assert config.kleinanzeigen_poll_seconds == 33
    assert config.poll_jitter_seconds == 3
    assert config.ai_filter_enabled is True
    assert config.omnirouter_api_key == "omni-key"
    assert config.omnirouter_base_url == "https://omnirouter.li/v1"
    assert config.omnirouter_models == [
        "gemini/gemini-3.1-flash-lite",
        "openrouter/google/gemini-3.1-flash-lite",
    ]
    assert config.ai_model == "auto"
    assert config.day_start_hour == 7
    assert config.night_start_hour == 23
    assert config.day_target_rpm == 1.5
    assert config.timezone == "Europe/Berlin"
    assert config.group_topics_db_path == "data/group_topics.db"


def test_link_parsing_roundtrip():
    vinted_url = (
        "https://www.vinted.de/catalog?"
        "search_text=casio+watch&price_from=10&price_to=50&catalog[]=123&catalog[]=456"
    )
    ebay_url = (
        "https://www.ebay.de/sch/i.html?"
        "_nkw=omega+seamaster&_udlo=100&_udhi=500&_sacat=31387"
    )

    assert parse_vinted_link(vinted_url) == {
        "domain": "de",
        "keywords": ["casio", "watch"],
        "price_min": 10.0,
        "price_max": 50.0,
        "catalog_ids": "123,456",
    }
    assert parse_ebay_link(ebay_url) == {
        "marketplace": "de",
        "keywords": ["omega", "seamaster"],
        "price_min": 100.0,
        "price_max": 500.0,
        "category_ids": "31387",
    }
    assert parse_vinted_link(
        "https://www.vinted.es/catalog?search_text=nike"
    )["domain"] == "es"
    assert parse_vinted_link(
        "https://www.vinted.it/catalog?search_text=nike"
    )["domain"] == "it"
    assert parse_ebay_link(
        "https://www.ebay.es/sch/i.html?_nkw=omega"
    )["marketplace"] == "es"
    assert parse_ebay_link(
        "https://www.ebay.it/sch/i.html?_nkw=omega"
    )["marketplace"] == "it"
    assert parse_vinted_link(
        "https://www.vinted.pl/catalog?search_text=nike"
    )["domain"] == "pl"
    assert parse_ebay_link(
        "https://www.ebay.pl/sch/i.html?_nkw=omega"
    )["marketplace"] == "pl"


def test_db_watch_lifecycle(tmp_path):
    db_path = str(tmp_path / "items.db")
    watch_id = create_watch(
        platform="vinted",
        params_json=json.dumps({"keywords": ["casio"]}),
        owner_chat_id=123,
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
