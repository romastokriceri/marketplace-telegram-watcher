import asyncio
import html
import logging
import time
from typing import Any

import uvicorn
from fastapi import FastAPI, Form, Query
from fastapi.responses import HTMLResponse, JSONResponse
from telegram import Bot
from telegram.error import TelegramError

import accounts_db
import sessions_db
from config import load_config
from ebay_oauth import EbayOAuthError, exchange_code_for_token, verify_state
from vinted_connect import DOMAIN_HOSTS, verify_token
from vinted_session_capture import capture_with_credentials

logger = logging.getLogger(__name__)

config = load_config()
accounts_db.init_db(config.accounts_db_path)
sessions_db.init_db(config.accounts_db_path)

app = FastAPI(title="Marketplace Watcher OAuth + Vinted Connect")

# token -> job status (in-memory; достатньо для single-process uvicorn)
_connect_jobs: dict[str, dict[str, Any]] = {}


async def _notify(chat_id: int, text: str) -> None:
    bot = Bot(token=config.telegram_bot_token)
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except TelegramError:
        logger.exception("Could not notify chat_id=%s", chat_id)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    doc = f"""<!DOCTYPE html>
<html lang="uk"><head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:420px;margin:2rem auto;padding:0 1rem;line-height:1.45}}
label{{display:block;margin:.75rem 0 .25rem;font-weight:600}}
input,select,button{{width:100%;padding:.65rem;font-size:1rem;box-sizing:border-box}}
button{{margin-top:1rem;background:#09b1ba;color:#fff;border:0;border-radius:8px;cursor:pointer}}
.hint{{color:#555;font-size:.9rem}}
.err{{color:#b00020}}
.ok{{color:#0a7}}
.stage{{font-size:1.05rem;font-weight:600;min-height:1.5em;margin:1rem 0}}
.pulse{{animation:pulse 1.2s ease-in-out infinite}}
@keyframes pulse{{0%,100%{{opacity:1}}50%{{opacity:.45}}}}
</style></head><body>{body}</body></html>"""
    return HTMLResponse(doc, status_code=status)


def _waiting_page(token: str) -> HTMLResponse:
    # token у JS лише через json.dumps — без XSS із спецсимволів
    import json

    token_js = json.dumps(token)
    body = f"""
<h1>Підключення Vinted…</h1>
<p id="stage" class="stage pulse">Старт…</p>
<p class="hint">Не закривайте вкладку. Зазвичай 30–90 секунд
(cookies, країна, логін).</p>
<script>
(function() {{
  var token = {token_js};
  var stageEl = document.getElementById('stage');
  function showDone(ok, msg) {{
    stageEl.classList.remove('pulse');
    document.body.innerHTML = '';
    var h = document.createElement('h1');
    h.className = ok ? 'ok' : 'err';
    h.textContent = ok ? '✅ Готово' : 'Не вдалось';
    var p = document.createElement('p');
    p.textContent = msg || '';
    var hint = document.createElement('p');
    hint.className = 'hint';
    hint.textContent = ok
      ? 'Закрийте вкладку і поверніться в Telegram.'
      : 'Поверніться в Telegram і спробуйте нове посилання.';
    document.body.appendChild(h);
    document.body.appendChild(p);
    document.body.appendChild(hint);
  }}
  async function tick() {{
    try {{
      var r = await fetch('/vinted/connect/status?token=' + encodeURIComponent(token), {{
        cache: 'no-store'
      }});
      var j = await r.json();
      var job = (j && j.job) || {{}};
      if (job.stage) stageEl.textContent = job.stage;
      if (job.status === 'ok') {{
        showDone(true, 'Vinted ' + (job.message || '') + ' збережено зашифровано.');
        return;
      }}
      if (job.status === 'error') {{
        showDone(false, job.message || 'Помилка Connect');
        return;
      }}
    }} catch (e) {{
      stageEl.textContent = 'Оновлення статусу…';
    }}
    setTimeout(tick, 1000);
  }}
  tick();
}})();
</script>
"""
    return _page("Підключення…", body)


@app.get("/ebay/callback", response_class=HTMLResponse)
async def ebay_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    if error:
        logger.warning("eBay OAuth callback returned error=%s", error)
        await _maybe_notify_declined(state, error)
        return _page(
            "Скасовано",
            f"<h1>eBay: {html.escape(error)}</h1>"
            "<p>Поверніться в Telegram → Мої акаунти → Підключити eBay.</p>",
            400,
        )

    if not code or not state:
        return _page("Помилка", "<h1>Некоректний запит.</h1>", 400)

    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв).</h1>"
            "<p>У Telegram знову: Мої акаунти → Підключити eBay.</p>",
            400,
        )

    from ebay_oauth import user_facing_oauth_error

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
        msg = user_facing_oauth_error(exc)
        await _notify(chat_id, f"❌ Не вдалось підключити eBay.\n{msg}")
        return _page(
            "Помилка",
            f"<h1 class='err'>Помилка підключення eBay</h1>"
            f"<p>{html.escape(msg)}</p>"
            "<p>Поверніться в Telegram.</p>",
            502,
        )
    except Exception as exc:
        logger.exception("eBay token exchange failed for chat_id=%s", chat_id)
        msg = user_facing_oauth_error(exc)
        await _notify(chat_id, f"❌ Не вдалось підключити eBay.\n{msg}")
        return _page(
            "Помилка",
            "<h1 class='err'>Помилка підключення</h1>"
            "<p>Поверніться в Telegram і спробуйте ще раз.</p>",
            502,
        )

    try:
        access = token_data["access_token"]
    except KeyError:
        await _notify(
            chat_id,
            "❌ eBay відповів без access_token. Спробуйте Підключити eBay ще раз.",
        )
        return _page(
            "Помилка",
            "<h1 class='err'>Неповна відповідь eBay</h1>"
            "<p>Поверніться в Telegram і спробуйте ще раз.</p>",
            502,
        )

    try:
        accounts_db.save_account(
            chat_id=chat_id,
            platform="ebay",
            access_token=access,
            refresh_token=token_data.get("refresh_token"),
            expires_at=time.time() + float(token_data.get("expires_in") or 0),
            encryption_key=config.accounts_encryption_key,
            db_path=config.accounts_db_path,
        )
    except Exception as exc:
        logger.exception("eBay save_account failed chat_id=%s", chat_id)
        await _notify(
            chat_id,
            "❌ eBay логін пройшов, але токен не збережено на сервері. "
            "Напишіть оператору (ключ шифрування / БД акаунтів).\n"
            f"Деталі: {exc}",
        )
        return _page(
            "Помилка збереження",
            "<h1 class='err'>Логін ok, збереження ні</h1>"
            "<p>Повідомлення вже в Telegram. Оператор має перевірити "
            "ключ шифрування і шлях до БД.</p>",
            500,
        )

    await _notify(chat_id, "✅ eBay-акаунт підключено! Тепер повертайтесь у бота.")
    return _page(
        "Готово",
        "<h1 class='ok'>✅ Готово</h1>"
        "<p>Можете закрити цю вкладку і повернутись у Telegram.</p>",
    )


@app.get("/ebay/declined", response_class=HTMLResponse)
async def ebay_declined(
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    await _maybe_notify_declined(state, error or "access_denied")
    return _page(
        "Скасовано",
        "<h1>Підключення eBay скасовано</h1>"
        "<p>Якщо передумаєте — у Telegram: Мої акаунти → Підключити eBay.</p>",
    )


async def _maybe_notify_declined(state: str | None, error: str) -> None:
    if not state:
        return
    chat_id = verify_state(state, config.oauth_state_secret)
    if chat_id is None:
        return
    await _notify(
        chat_id,
        f"ℹ️ Підключення eBay скасовано ({error}). "
        "Можна спробувати знову в «Мої акаунти».",
    )


@app.get("/vinted/connect", response_class=HTMLResponse)
async def vinted_connect_page(
    token: str | None = Query(default=None),
    mode: str = Query(default="login"),
) -> HTMLResponse:
    if not token:
        return _page("Помилка", "<h1>Немає токена</h1><p>Відкрийте посилання з Telegram.</p>", 400)
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Посилання протухло",
            "<h1>Посилання недійсне або протухло (30 хв)</h1>"
            "<p>У Telegram: Мої акаунти → Підключити Vinted → нове посилання.</p>",
            400,
        )

    mode_norm = (mode or "login").strip().lower()
    if mode_norm not in {"login", "register"}:
        mode_norm = "login"

    # Реєстрація через Playwright прибрана — лише лінк на офіційний сайт.
    if mode_norm == "register":
        from vinted_connect import signup_urls

        links = "".join(
            f'<li><a href="{html.escape(su)}">Vinted {html.escape(code.upper())}</a></li>'
            for code, su in signup_urls()
        )
        return _page(
            "Реєстрація на сайті Vinted",
            "<h1>Створіть акаунт у браузері</h1>"
            "<p class='hint'>Реєстрація через бота (Playwright) вимкнена "
            "через Datadome. Оберіть регіон, зареєструйтесь на сайті, "
            "потім у Telegram: <b>Мої акаунти → Увійти (Connect)</b>.</p>"
            f"<ul>{links}</ul>",
        )

    proxy_ok = False
    try:
        from vinted_proxy_pool import resolve_browser_proxy

        proxy_ok = bool(resolve_browser_proxy())
    except Exception:
        proxy_ok = False
    if not proxy_ok:
        return _page(
            "Немає проксі",
            "<h1 class='err'>Немає живого residential проксі</h1>"
            "<p>Mac вимкнений — потрібен ручний residential-пул "
            "(<code>/vinted_proxies</code> → ready ≥ 1).</p>"
            "<p>Завантаж 2 нові IP через /vinted_proxies upload, потім нове Connect.</p>",
            503,
        )

    options = "\n".join(
        f'<option value="{html.escape(code)}">{html.escape(host)}</option>'
        for code, host in DOMAIN_HOSTS.items()
    )
    title = "Підключити Vinted"
    hint = (
        "Увійдіть акаунтом, з якого будете <b>купувати</b> "
        "(buyer-ак власниці / клієнта). Пароль на диск не зберігається — "
        "лише зашифрована сесія браузера. "
        "Немає акаунта? Зареєструйтесь на сайті Vinted у браузері, "
        "потім поверніться сюди."
    )
    btn = "Увійти і зберегти сесію"
    body = f"""
<h1>{html.escape(title)}</h1>
<p class="hint">{hint}</p>
<form method="post" action="/vinted/connect/login" id="f">
  <input type="hidden" name="token" value="{html.escape(token)}"/>
  <input type="hidden" name="mode" value="login"/>
  <label>Регіон Vinted</label>
  <select name="domain">{options}</select>
  <label>Email</label>
  <input name="email" type="email" autocomplete="username" required/>
  <label>Пароль</label>
  <input name="password" type="password" autocomplete="current-password" required/>
  <button type="submit" id="go">{html.escape(btn)}</button>
</form>
<p class="hint">Якщо є 2FA/капча — напишіть оператору. Потрібен residential проксі (пул).</p>
<script>
document.getElementById('f').addEventListener('submit', function() {{
  var b = document.getElementById('go');
  b.disabled = true; b.textContent = 'Зачекайте — покажемо етапи…';
}});
</script>
"""
    return _page(title, body)


@app.post("/vinted/connect/login", response_class=HTMLResponse)
async def vinted_connect_login(
    token: str = Form(...),
    domain: str = Form("de"),
    email: str = Form(...),
    password: str = Form(...),
    mode: str = Form("login"),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return _page(
            "Помилка",
            "<h1>Посилання протухло</h1><p>Згенеруйте нове в Telegram.</p>",
            400,
        )

    mode_norm = (mode or "login").strip().lower()
    if mode_norm != "login":
        return _page(
            "Лише логін",
            "<h1>Connect лише для входу</h1>"
            "<p>Реєстрація — на сайті Vinted. У Telegram: Увійти (Connect).</p>",
            400,
        )

    job_id = token[:24]
    existing = _connect_jobs.get(job_id)
    if existing and existing.get("status") == "running":
        return _waiting_page(token)

    domain_norm = domain.strip().lower()
    email_v = (email or "").strip()
    password_v = password

    _connect_jobs[job_id] = {
        "status": "running",
        "chat_id": chat_id,
        "stage": "Старт…",
        "message": "",
        "updated_at": time.time(),
    }

    async def _on_progress(msg: str) -> None:
        job = _connect_jobs.get(job_id)
        if job is not None:
            job["stage"] = msg
            job["updated_at"] = time.time()

    async def _runner() -> None:
        nonlocal password_v
        try:
            result = await capture_with_credentials(
                domain=domain_norm,
                email=email_v,
                password=password_v,
                mode="login",
                on_progress=_on_progress,
            )
            password_v = ""
            if not result.ok or not result.storage_state:
                _connect_jobs[job_id] = {
                    "status": "error",
                    "chat_id": chat_id,
                    "stage": "Помилка",
                    "message": result.message,
                    "updated_at": time.time(),
                }
                await _notify(
                    chat_id, f"❌ Vinted Connect не вдалась: {result.message}"
                )
                return

            await _on_progress("Збереження в Telegram…")
            try:
                saved_domain = sessions_db.import_storage_state_dict(
                    chat_id,
                    config.accounts_encryption_key,
                    result.storage_state,
                    db_path=config.accounts_db_path,
                    preferred_domain=result.domain,
                )
            except (sessions_db.SessionImportError, ValueError) as exc:
                _connect_jobs[job_id] = {
                    "status": "error",
                    "chat_id": chat_id,
                    "stage": "Помилка",
                    "message": str(exc),
                    "updated_at": time.time(),
                }
                await _notify(chat_id, f"❌ Vinted: не збережено сесію: {exc}")
                return

            _connect_jobs[job_id] = {
                "status": "ok",
                "chat_id": chat_id,
                "stage": "Готово",
                "message": saved_domain,
                "updated_at": time.time(),
            }
            await _notify(
                chat_id,
                f"✅ Vinted ({saved_domain}) підключено через Connect. "
                "Можете перевірити сесію в «Мої акаунти».",
            )
        except Exception as exc:
            logger.exception("Vinted connect job failed")
            password_v = ""
            _connect_jobs[job_id] = {
                "status": "error",
                "chat_id": chat_id,
                "stage": "Помилка",
                "message": f"Внутрішня помилка: {exc}",
                "updated_at": time.time(),
            }
            await _notify(chat_id, f"❌ Vinted Connect: {exc}")

    asyncio.create_task(_runner())
    return _waiting_page(token)


import html as _html
import mac_test


@app.get("/vinted/mac-connect", response_class=HTMLResponse)
async def mac_connect_page(token: str = Query(...)) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None or chat_id not in mac_test.owner_ids():
        return _page("Помилка", "<h1>Посилання протухло</h1><p>Згенеруйте нове в Telegram.</p>", 400)
    t = _html.escape(token, quote=True)
    return _page(
        "Тест-акаунт Vinted (Mac)",
        "<h1>Тест-акаунт Vinted (Mac)</h1>"
        '<form method="post" action="/vinted/mac-connect/login">'
        f'<input type="hidden" name="token" value="{t}">'
        '<p><input name="label" placeholder="Назва (латиниця/цифри), напр. test2" required></p>'
        '<p><input name="domain" value="vinted.fr" required></p>'
        '<p><input name="email" type="email" placeholder="Email" required></p>'
        '<p><input name="password" type="password" placeholder="Пароль" required></p>'
        '<p><button type="submit">Увійти на Mac</button></p></form>',
    )


@app.post("/vinted/mac-connect/login", response_class=HTMLResponse)
async def mac_connect_login(
    token: str = Form(...),
    label: str = Form(...),
    domain: str = Form("vinted.fr"),
    email: str = Form(...),
    password: str = Form(...),
) -> HTMLResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None or chat_id not in mac_test.owner_ids():
        return _page("Помилка", "<h1>Посилання протухло</h1>", 400)
    domain_norm = domain.strip().lower()
    if not mac_test.valid_domain(domain_norm):
        return _page("Помилка", "<h1>Домен має вигляд vinted.fr</h1>", 400)

    job_id = token[:24]
    existing = _connect_jobs.get(job_id)
    if existing and existing.get("status") == "running":
        return _waiting_page(token)

    account_id = mac_test.make_account_id(chat_id, label)
    email_v = email.strip()
    _connect_jobs[job_id] = {
        "status": "running", "chat_id": chat_id, "stage": "Вхід на Mac…",
        "message": "", "updated_at": time.time(),
    }

    async def _runner(pw: str) -> None:
        try:
            res = await mac_test.mac_login(account_id, domain_norm, email_v, pw)
            if res.get("ok"):
                mac_test.save_account(config.accounts_db_path, chat_id, account_id, domain_norm, label.strip())
                _connect_jobs[job_id] = {
                    "status": "ok", "chat_id": chat_id, "stage": "Готово",
                    "message": account_id, "updated_at": time.time(),
                }
                await _notify(chat_id, f"✅ Тест-акаунт {label.strip()} ({domain_norm}) залогінено на Mac.")
            else:
                msg = str(res.get("message", ""))[:200]
                _connect_jobs[job_id] = {
                    "status": "error", "chat_id": chat_id, "stage": "Помилка",
                    "message": msg, "updated_at": time.time(),
                }
                await _notify(chat_id, f"❌ Mac login: {res.get('code')}: {msg}")
        except Exception as exc:
            logger.exception("mac connect failed")
            _connect_jobs[job_id] = {
                "status": "error", "chat_id": chat_id, "stage": "Помилка",
                "message": f"Внутрішня помилка: {type(exc).__name__}", "updated_at": time.time(),
            }

    asyncio.create_task(_runner(password))
    return _waiting_page(token)


@app.get("/vinted/connect/status")
async def vinted_connect_status(token: str = Query(...)) -> JSONResponse:
    chat_id = verify_token(token, config.oauth_state_secret)
    if chat_id is None:
        return JSONResponse({"ok": False, "error": "invalid token"}, status_code=400)
    job = _connect_jobs.get(token[:24], {})
    return JSONResponse({"ok": True, "job": job})


@app.get("/")
async def root() -> HTMLResponse:
    # Не редіректити на зовнішній t.me: cloudflared/CF інколи йдуть за 302
    # і ловлять 524, якщо зовнішній хост з UA повільний.
    return _page(
        "OAuth OK",
        "<h1>OAuth server OK</h1>"
        "<p>eBay: <code>/ebay/callback</code> · Vinted: <code>/vinted/connect</code></p>",
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from debug_dump import install_debug_logging

    install_debug_logging()
    logger.info(
        "OAuth+Connect on port %s (base=%s)",
        config.oauth_callback_port,
        config.oauth_callback_base_url or "(unset)",
    )
    uvicorn.run(app, host="0.0.0.0", port=config.oauth_callback_port)


if __name__ == "__main__":
    main()
