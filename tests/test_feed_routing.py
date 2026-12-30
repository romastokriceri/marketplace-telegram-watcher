from config import Config
from models import Watch
from scheduler import Scheduler


def _make_config(**overrides) -> Config:
    base = dict(
        ebay_client_id="",
        ebay_client_secret="",
        telegram_bot_token="main-token",
        telegram_chat_id="100",
        telegram_chat_id_filtered="100",
        db_path=":memory:",
        access_db_path=":memory:",
        stats_db_path=":memory:",
        dedupe_db_path=":memory:",
        owner_chat_id=100,
        owner_client_chat_id=None,
        ebay_ru_name="",
        ebay_oauth_scope="",
        ebay_environment="production",
        oauth_state_secret="",
        oauth_callback_port=8443,
        oauth_callback_url="",
        ebay_auction_to_owner_dm=False,
    )
    base.update(overrides)
    return Config(**base)


def _make_watch(owner_chat_id: int = 555) -> Watch:
    return Watch(
        id="w1",
        platform="vinted",
        query="test",
        owner_chat_id=owner_chat_id,
    )


def test_resolve_feed_target_main_mode():
    cfg = _make_config(
        feed_routing_mode="main",
        vinted_feed_bot_token="vinted-tok",
        ebay_feed_bot_token="ebay-tok",
    )
    sched = Scheduler(cfg)
    watch = _make_watch(owner_chat_id=555)

    token, chat_id, thread_id = sched._resolve_feed_target(watch, "vinted", True)
    assert token == "main-token"
    assert chat_id == "555"
    assert thread_id is None


def test_resolve_feed_target_split_bots_mode():
    cfg = _make_config(
        feed_routing_mode="split_bots",
        vinted_feed_bot_token="vinted-tok",
        ebay_feed_bot_token="ebay-tok",
        ebay_feed_chat_id="999",
    )
    sched = Scheduler(cfg)
    watch = _make_watch(owner_chat_id=555)

    v_token, v_chat, v_thread = sched._resolve_feed_target(watch, "vinted", True)
    assert (v_token, v_chat, v_thread) == ("vinted-tok", "555", None)

    e_token, e_chat, e_thread = sched._resolve_feed_target(watch, "ebay", True)
    assert (e_token, e_chat, e_thread) == ("ebay-tok", "999", None)
