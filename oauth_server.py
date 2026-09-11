import logging
import time
import html

import uvicorn
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from telegram import Bot
from telegram.error import TelegramError

import accounts_db
from config import load_config
from ebay_oauth import EbayOAuthError, exchange_code_for_token, verify_state

logger = logging.getLogger(__name__)

config = load_config()
accounts_db.init_db(config.accounts_db_path)

app = FastAPI(title="Marketplace Watcher OAuth callback")


async def _notify(chat_id: int, text: str) -> None:
    bot = Bot(token=config.telegram_bot_token)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except TelegramError:
        logger.exception("Could not notify chat_id=%s about oauth result", chat_id)


@app.get("/ebay/callback", response_class=HTMLResponse)
async def ebay_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        logger.warning("eBay OAuth callback returned error=%s", error)
        return HTMLResponse(
            f"<h1>eBay повернув помилку: {error}</h1><p>Поверніться в Telegram і спробуйте ще раз.</p>",
            status_code=400,
        )

    if not code or not state:
        return HTMLResponse("<h1>Некоректний запит.</h1>", status_code=400)

    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return HTMLResponse(
            "<h1>Посилання недійсне або протухло (15 хв).</h1>"
            "<p>Поверніться в Telegram і натисніть «Підключити eBay» ще раз.</p>",
            status_code=400,
        )

    try:
        token_data = await exchange_code_for_token(code, config)
    except EbayOAuthError as exc:
        logger.error(
            "eBay token exchange failed for chat_id=%s: %s", chat_id, exc.body or exc
        )
        try:
            from debug_dump import dump_event

            dump_event(
                "ebay_oauth_exchange_fail",
                {
                    "chat_id": chat_id,
                    "status_code": exc.status_code,
                    "body": (exc.body or str(exc))[:2000],
                },
            )
        except Exception:
            pass
        await _notify(
            chat_id,
            "❌ Не вдалось підключити eBay-акаунт.\n"
            f"{exc}\n"
            "Перевірте, що EBAY_RU_NAME — це RuName з кабінету, не URL, "
            "і що в scope немає buy.order без дозволу eBay.",
        )
        detail = html.escape(str(exc))
        return HTMLResponse(
            f"<h1>Помилка підключення eBay</h1><p>{detail}</p>"
            "<p>Поверніться в Telegram.</p>",
            status_code=502,
        )
    except Exception:
        logger.exception("eBay token exchange failed for chat_id=%s", chat_id)
        await _notify(chat_id, "❌ Не вдалось підключити eBay-акаунт. Спробуйте ще раз у боті.")
        return HTMLResponse("<h1>Помилка підключення.</h1><p>Поверніться в Telegram.</p>", status_code=502)

    accounts_db.save_account(
        chat_id=chat_id,
        platform="ebay",
        access_token=token_data["access_token"],
        refresh_token=token_data.get("refresh_token"),
        expires_at=time.time() + token_data.get("expires_in", 0),
        encryption_key=config.accounts_encryption_key,
        db_path=config.accounts_db_path,
    )

    await _notify(chat_id, "✅ eBay-акаунт підключено! Тепер повертайтесь у бота.")
    return HTMLResponse("<h1>✅ Готово</h1><p>Можете закрити цю вкладку і повернутись у Telegram.</p>")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from debug_dump import install_debug_logging

    install_debug_logging()
    uvicorn.run(app, host="0.0.0.0", port=config.oauth_callback_port)


if __name__ == "__main__":
    main()
