import logging

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError

from base import Item


logger = logging.getLogger(__name__)


def build_caption(item: Item) -> str:
    price = f"{item.price:.2f} {item.currency}".strip()
    return (
        f"New {item.platform.upper()} item\n"
        f"{item.title}\n"
        f"Price: {price}"
    )


async def post_item(item: Item, bot_token: str, chat_id: str) -> bool:
    bot = Bot(token=bot_token)
    reply_markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton(text="Open item", url=item.url)]]
    )
    try:
        if item.image_url:
            await bot.send_photo(
                chat_id=chat_id,
                photo=item.image_url,
                caption=build_caption(item),
                reply_markup=reply_markup,
            )
        else:
            await bot.send_message(
                chat_id=chat_id,
                text=build_caption(item),
                reply_markup=reply_markup,
            )
        logger.info("Posted %s:%s to Telegram", item.platform, item.item_id)
        return True
    except TelegramError as exc:
        logger.error("Failed to post %s:%s: %s", item.platform, item.item_id, exc)
        return False
