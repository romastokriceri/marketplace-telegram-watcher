# Нотатки оператора

## Кнопка «Оновити з Vinted» прибрана, функціонал лишився

У меню «Оплата і доставка» (`telegram_bot.py`, клавіатура реквізитів регіону) більше немає
кнопки «🔄 Оновити з Vinted». Це рішення про інтерфейс, а не видалення можливості:

- обробник `_sync_checkout_from_vinted` і модуль `vinted_account_scrape.py` залишені;
- callback `account:checkout:sync:<domain>` досі обробляється (хто знає callback, може його викликати);
- callback `account:checkout:dom:<domain>` (вибір регіону) також викликає синхронізацію;
- `tests/test_vinted_account_scrape.py` перевіряє, що обробник існує.

Обмеження: скрейп залежить від збереженого blob-сесії, тому для акаунтів нової Mac-схеми
він не працює. Якщо кнопку треба повернути, достатньо додати рядок з
`callback_data=f"account:checkout:sync:{d}"` у клавіатуру.

## Сторінка тестового акаунта

Маршрут: `/vinted/test-account?token=<token>` (модуль `test_account_ui.py`,
реєструється в `oauth_server.py`).

- Посилання на неї **прибране з форми Connect** і клієнтам не показується.
- Сторінка працює лише за прямим URL з токеном; відкривайте її самі, не пересилайте клієнтам.

## Тести і середовище

- `tests/conftest.py` (autouse) очищає `VINTED_HTTP_PROXY*`, `VINTED_CONNECT_*`,
  `GIXEN_MODE`, спрямовує `VINTED_PROXY_LIST_PATH` на неіснуючий файл і скидає
  глобальний пул `vinted_proxy_pool._POOL`. Тести не залежать від справжнього `.env`.
- Перевірка в «серверних» умовах:
  `GIXEN_MODE=api VINTED_HTTP_PROXY=http://127.0.0.1:9 python -m pytest tests -q`
- На сервері не запускаємо: `test_gixen_adapter`, `test_compare_server`, `test_rotate_mac_secret`,
  `test_mac_agent_*`, `test_install_launchd` (потрібні лише на Mac).

## Операторські команди

- Акаунти Vinted: `python vinted_account_ctl.py status | retry | check | deactivate-legacy`.
- Mac-агент (LaunchAgent): `scripts/install_launchd.sh install|uninstall|start|stop|status [--dry-run]`;
  працює з основного репо, перевірка: `curl localhost:43128/health`.
- Чистка сміття: `python scripts/cleanup_junk.py` (dry-run), `--yes` переносить файли в
  `_junk_quarantine/<час>/`, `--env-backups` додає `.env.bak*`.
- Деплой на сервер (Windows) без scp: `COPYFILE_DISABLE=1 tar -cf - <файли> | ssh Administrator@139.28.36.57 'tar -xf - -C C:/apps/VintedParsWinDoc'`.
