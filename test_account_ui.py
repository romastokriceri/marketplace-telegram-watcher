"""Сторінка «Тестовий акаунт» у Connect-порталі: зберегти, видалити, запустити вхід на Mac."""
from __future__ import annotations

import html
import threading
import time

from fastapi import Form, Query
from fastapi.responses import HTMLResponse, RedirectResponse

import mac_client
import test_account_db as tdb
import vinted_accounts_db as vdb
import vinted_login_flow as vlf

_jobs: dict[int, dict] = {}


def register(app, *, page, verify_token, config, domain_hosts: dict) -> None:
    base = "/vinted/test-account"

    def _chat(token: str):
        return verify_token(token, config.oauth_state_secret) if token else None

    def _bad():
        return page("Помилка", "<h1>Посилання недійсне або протухло</h1>"
                    "<p>Згенеруйте нове в Telegram.</p>", 400)

    def _render(token: str, chat_id: int, note: str = ""):
        t = html.escape(token)
        meta = tdb.get_meta(chat_id, config.accounts_encryption_key, config.accounts_db_path)
        job = _jobs.get(chat_id)
        running = bool(job and job["status"] == "running")
        refresh = f'<meta http-equiv="refresh" content="4"/>' if running else ""
        opts = "".join(
            f'<option value="{html.escape(h)}"{" selected" if meta and meta["domain"] == h else ""}>{html.escape(h)}</option>'
            for h in domain_hosts.values())
        status = ""
        if meta:
            status = (f"<p class='hint'>Збережено: <b>{html.escape(meta['email_masked'])}</b> · "
                      f"{html.escape(meta['domain'])} · адреса й картка у Vinted: "
                      f"<b>{'так' if meta['addr_card_ok'] else 'ні'}</b>"
                      + (f" · картка …{html.escape(meta['card_last4'])}" if meta["card_last4"] else "")
                      + "</p>")
        jobhtml = ""
        if job:
            jobhtml = (f"<p class='hint'>Вхід на Mac: <b>{html.escape(job['status'])}</b> "
                       f"{html.escape(job.get('message', ''))}</p>")
        actions = ""
        if meta:
            actions = f"""
<form method="post" action="{base}/login"><input type="hidden" name="token" value="{t}"/>
  <button type="submit"{" disabled" if running else ""}>Запустити вхід на Mac</button></form>
<form method="post" action="{base}/delete" onsubmit="return confirm('Видалити збережені дані?');">
  <input type="hidden" name="token" value="{t}"/><button type="submit">Видалити дані</button></form>
<p class="hint">Видалення стирає запис із бази. Профіль Chrome на Mac лишається: його видаляють командою
<code>rm -rf "$HOME/Library/Application Support/marketplace-vinted/acct-test1-vinted.fr"</code>.</p>"""
        body = f"""{refresh}
<h1>Тестовий акаунт Vinted</h1>
{f"<p class='hint'>{html.escape(note)}</p>" if note else ""}{status}{jobhtml}
<p class="hint">Зберігаються лише логін і пароль (зашифровано). Адресу, номер картки й CVV вводьте
<b>тільки на сайті Vinted</b> у вікні Chrome на Mac: тут їх немає й не буде.
Порожнє поле пароля залишає поточний.</p>
<form method="post" action="{base}/save">
  <input type="hidden" name="token" value="{t}"/>
  <label>Регіон Vinted</label><select name="domain">{opts}</select>
  <label>Email</label><input name="email" type="email" autocomplete="off" required/>
  <label>Пароль</label><input name="password" type="password" autocomplete="new-password"/>
  <label>Підпис (необов'язково)</label><input name="label" maxlength="60"/>
  <label><input type="checkbox" name="addr_card_ok" value="1"/> Адресу й картку додано у Vinted</label>
  <label>Останні 4 цифри картки (необов'язково)</label>
  <input name="card_last4" inputmode="numeric" pattern="\\d{{4}}" maxlength="4"/>
  <button type="submit">Зберегти</button>
</form>
{actions}"""
        return page("Тестовий акаунт", body)

    @app.get(base, response_class=HTMLResponse)
    async def ta_page(token: str | None = Query(default=None)):
        chat_id = _chat(token or "")
        return _bad() if chat_id is None else _render(token, chat_id)

    @app.post(base + "/save", response_class=HTMLResponse)
    async def ta_save(token: str = Form(...), domain: str = Form(...), email: str = Form(...),
                      password: str = Form(""), label: str = Form(""),
                      addr_card_ok: str = Form(""), card_last4: str = Form("")):
        chat_id = _chat(token)
        if chat_id is None:
            return _bad()
        if domain not in domain_hosts.values():
            return _render(token, chat_id, "Невірний регіон.")
        try:
            tdb.save(chat_id, config.accounts_encryption_key, domain=domain, email=email,
                     password=password, label=label, addr_card_ok=bool(addr_card_ok),
                     card_last4=card_last4, db_path=config.accounts_db_path)
        except ValueError as e:
            return _render(token, chat_id, f"Не збережено: {e}")
        return _render(token, chat_id, "Збережено.")

    @app.post(base + "/delete", response_class=HTMLResponse)
    async def ta_delete(token: str = Form(...)):
        chat_id = _chat(token)
        if chat_id is None:
            return _bad()
        meta = tdb.get_meta(chat_id, config.accounts_encryption_key, config.accounts_db_path)
        tdb.delete(chat_id, config.accounts_db_path)
        _jobs.pop(chat_id, None)
        note = "Дані видалено."
        if meta:
            host = meta["domain"]
            try:
                vdb.delete_account(chat_id, host, account_id="test1", db_path=config.accounts_db_path)
                res = mac_client.profile_delete("test1", host)
                note += (
                    " Профіль Chrome на Mac видалено."
                    if res.get("ok") is True
                    else " Профіль на Mac видалити не вдалось: видаліть його вручну."
                )
            except Exception as exc:  # noqa: BLE001 - лише ім'я типу
                note += f" Профіль на Mac не видалено ({type(exc).__name__})."
        return _render(token, chat_id, note)

    @app.post(base + "/login", response_class=HTMLResponse)
    async def ta_login(token: str = Form(...)):
        chat_id = _chat(token)
        if chat_id is None:
            return _bad()
        if (_jobs.get(chat_id) or {}).get("status") == "running":
            return _render(token, chat_id, "Вхід уже виконується.")
        creds = tdb.get_credentials(chat_id, config.accounts_encryption_key, config.accounts_db_path)
        if creds is None:
            return _render(token, chat_id, "Спершу збережіть акаунт.")
        _jobs[chat_id] = {"status": "running", "message": "", "at": time.time()}

        def work():
            def on_stage(text: str) -> None:
                job = _jobs.get(chat_id)
                if job is not None and job.get("status") == "running":
                    job["message"] = text[:200]

            try:
                out = vlf.run_login_blocking(
                    chat_id,
                    creds["domain"],
                    encryption_key=config.accounts_encryption_key,
                    db_path=config.accounts_db_path,
                    account_id="test1",
                    credentials={"email": creds["email"], "password": creds["password"]},
                    persist_credentials=False,
                    on_stage=on_stage,
                )
                _jobs[chat_id] = {"status": "ok" if out.ok else "error",
                                  "message": f"{out.message} {out.next_step}"[:300],
                                  "at": time.time()}
            except Exception as e:  # noqa: BLE001 - лише ім'я типу
                _jobs[chat_id] = {"status": "error", "message": f"{type(e).__name__}", "at": time.time()}

        threading.Thread(target=work, daemon=True).start()
        return RedirectResponse(f"{base}?token={token}", status_code=303)
