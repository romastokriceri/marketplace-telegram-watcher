import json
import logging
from dataclasses import dataclass

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from config import Config, load_config
from db import Watch, create_watch, delete_watch, get_watches, set_active


logger = logging.getLogger(__name__)


HELP_TEXT = (
    "Commands:\n"
    "/watch <ebay|vinted> <keywords...> [price_min=10] [price_max=100] "
    "[category_ids=31387] [catalog_ids=123] [tag=name]\n"
    "/watches - list watches\n"
    "/pause <id> - pause a watch\n"
    "/resume <id> - resume a watch\n"
    "/delete <id> - delete a watch"
)


@dataclass(frozen=True)
class ParsedWatch:
    platform: str
    params_json: str
    tag: str = ""
    url: str = ""


def parse_watch_args(args: list[str]) -> ParsedWatch:
    if len(args) < 2:
        raise ValueError("Usage: /watch <ebay|vinted> <keywords...> [key=value...]")

    platform = args[0].lower()
    if platform not in {"ebay", "vinted"}:
        raise ValueError("Platform must be ebay or vinted")

    keywords: list[str] = []
    params: dict[str, object] = {}
    tag = ""
    url = ""

    for token in args[1:]:
        if "=" not in token:
            keywords.append(token)
            continue

        key, value = token.split("=", 1)
        key = key.strip().lower()
        value = value.strip()
        if not value:
            continue

        if key == "keywords":
            keywords.extend([part.strip() for part in value.split(",") if part.strip()])
        elif key in {"price_min", "price_max"}:
            params[key] = float(value)
        elif key == "tag":
            tag = value
        elif key == "url":
            url = value
        elif key == "category_ids" and platform == "ebay":
            params[key] = value
        elif key == "catalog_ids" and platform == "vinted":
            params[key] = value
        else:
            raise ValueError(f"Unsupported option for {platform}: {key}")

    if not keywords:
        raise ValueError("Add at least one keyword")

    params["keywords"] = keywords
    return ParsedWatch(
        platform=platform,
        params_json=json.dumps(params, ensure_ascii=False),
        tag=tag,
        url=url,
    )


def format_watch(watch: Watch) -> str:
    status = "active" if watch.active else "paused"
    try:
        params = json.loads(watch.params_json)
    except json.JSONDecodeError:
        params = {}
    keywords = " ".join(params.get("keywords", []))
    tag = f" tag={watch.tag}" if watch.tag else ""
    price_min = f" min={params['price_min']}" if "price_min" in params else ""
    price_max = f" max={params['price_max']}" if "price_max" in params else ""
    return f"#{watch.id} {watch.platform} [{status}] {keywords}{price_min}{price_max}{tag}"


def watches_keyboard(watches: list[Watch]) -> InlineKeyboardMarkup:
    rows = []
    for watch in watches:
        action = "pause" if watch.active else "resume"
        label = "Pause" if watch.active else "Resume"
        rows.append(
            [
                InlineKeyboardButton(label, callback_data=f"watch:{action}:{watch.id}"),
                InlineKeyboardButton("Delete", callback_data=f"watch:delete:{watch.id}"),
            ]
        )
    return InlineKeyboardMarkup(rows)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT)


async def watch_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db_path = context.application.bot_data["db_path"]
    try:
        parsed = parse_watch_args(context.args)
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc))
        return

    watch_id = create_watch(
        platform=parsed.platform,
        params_json=parsed.params_json,
        tag=parsed.tag,
        url=parsed.url,
        db_path=db_path,
    )
    await update.effective_message.reply_text(f"Watch #{watch_id} created")


async def watches_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db_path = context.application.bot_data["db_path"]
    watches = get_watches(db_path)
    if not watches:
        await update.effective_message.reply_text("No watches yet")
        return

    text = "\n".join(format_watch(watch) for watch in watches)
    await update.effective_message.reply_text(text, reply_markup=watches_keyboard(watches))


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_watch_active(update, context, active=False)


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_watch_active(update, context, active=True)


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    watch_id = _watch_id_from_args(context.args)
    if watch_id is None:
        await update.effective_message.reply_text("Usage: /delete <id>")
        return

    delete_watch(watch_id, context.application.bot_data["db_path"])
    await update.effective_message.reply_text(f"Watch #{watch_id} deleted")


async def watch_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    _, action, raw_watch_id = query.data.split(":", 2)
    watch_id = int(raw_watch_id)
    db_path = context.application.bot_data["db_path"]

    if action == "pause":
        set_active(watch_id, False, db_path)
        text = f"Watch #{watch_id} paused"
    elif action == "resume":
        set_active(watch_id, True, db_path)
        text = f"Watch #{watch_id} resumed"
    elif action == "delete":
        delete_watch(watch_id, db_path)
        text = f"Watch #{watch_id} deleted"
    else:
        text = "Unknown action"

    await query.edit_message_text(text)


async def _set_watch_active(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    active: bool,
) -> None:
    watch_id = _watch_id_from_args(context.args)
    command = "resume" if active else "pause"
    if watch_id is None:
        await update.effective_message.reply_text(f"Usage: /{command} <id>")
        return

    set_active(watch_id, active, context.application.bot_data["db_path"])
    state = "resumed" if active else "paused"
    await update.effective_message.reply_text(f"Watch #{watch_id} {state}")


def _watch_id_from_args(args: list[str]) -> int | None:
    if len(args) != 1:
        return None
    try:
        return int(args[0])
    except ValueError:
        return None


def build_application(config: Config) -> Application:
    application = Application.builder().token(config.telegram_bot_token).build()
    application.bot_data["db_path"] = config.db_path
    application.add_handler(CommandHandler(["start", "help"], start_command))
    application.add_handler(CommandHandler("watch", watch_command))
    application.add_handler(CommandHandler("watches", watches_command))
    application.add_handler(CommandHandler("pause", pause_command))
    application.add_handler(CommandHandler("resume", resume_command))
    application.add_handler(CommandHandler("delete", delete_command))
    application.add_handler(CallbackQueryHandler(watch_callback, pattern=r"^watch:"))
    return application


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    config = load_config()
    build_application(config).run_polling()


if __name__ == "__main__":
    main()
