# Серверний шлях Vinted через Mac-агента

Єдине джерело правди про те, як сервер входить в акаунти й купує через Mac. Таблиці кодів нижче згенеровано з коду (`vinted_accounts_db.py`, `vinted_login_flow.py`, `vinted_checkout_codes.py`); тест `tests/test_server_flow_doc.py` падає, якщо код з'явився, а документ ні.

## Схема

```
клієнт ── Connect (email, пароль) ──► oauth_server ──► vinted_login_flow.run_login
                                          │  пароль: pending_credentials (Fernet, 24 год)
                                          ▼
                          mac_client ──(SSH-тунель, loopback)──► Mac-агент ──► Chrome-профіль acct-<id>-<домен>
                                          │  /v1/login, /v1/login/status, /v1/session/check,
                                          │  /v1/prepare, /v1/pay, /v1/cancel, /v1/profile/delete
                                          ▼
   vinted_accounts (статус) ◄── apply_agent_code ──► user_sessions (сумісність: active, blob порожній)

Купівля: «Придбати» → prepare (Mac зупиняється перед Pay) → «Підтвердити оплату» → pay (один раз)
```

Сесія Vinted живе лише в профілі Chrome на Mac. Сервер не зберігає cookies; він зберігає статус акаунта й тимчасовий пароль для повтору входу.

## Акаунти

- `account_id` клієнта: `c<chat_id>`; тестового акаунта: `test1`. Ключ рядка: `(account_id, domain)`, `domain` у формі `vinted.fr`.
- У `user_sessions` регіон короткий (`fr`, `uk`, `us`); після успішного входу там `active` із порожнім `blob_enc`.

### Статуси акаунта

| Статус | Що означає |
| --- | --- |
| `awaiting_login` | потрібен вхід (немає входу, сесія застаріла, Mac був недоступний) |
| `logging_in` | вхід виконується зараз (lock; застарілим вважається через 15 хв) |
| `needs_human` | Vinted просить капчу, 2FA чи код: людина завершує на Mac |
| `logged_in` | підключено |
| `blocked` | Vinted обмежив доступ: пауза 3 год, нових викликів до Mac немає |
| `error` | помилка входу (невірні дані, збій, помилка налаштування) |

### Код відповіді агента → статус акаунта

| Код | Статус |
| --- | --- |
| `ok` | `logged_in` |
| `login_timeout` | `needs_human` |
| `datadome_challenge` | `needs_human` |
| `blocked` | `blocked` |
| `profile_busy` | `awaiting_login` |
| `agent_unreachable` | `awaiting_login` |
| `login_required` | `awaiting_login` |
| `bad_credentials` | `error` |
| `login_error` | `error` |
| `agent_auth` | `error` |
| `agent_unconfigured` | `error` |

Невідомий код → `error`. Перевірка сесії (`session_check`) і prepare змінюють статус лише за кодами `blocked`, `datadome_challenge`, `login_required`, `ok`; `profile_busy`, недоступність Mac чи помилка секрету «не знаємо» і статус не чіпають.

## Вхід: повідомлення клієнтові

| Код | Заголовок | Повідомлення | Наступний крок |
| --- | --- | --- | --- |
| `ok` | ✅ Готово | Акаунт Vinted підключено. | Закрийте вкладку й поверніться в Telegram. |
| `login_timeout` | Потрібне підтвердження | Vinted просить підтвердження: капчу, 2FA або код з пошти. | Оператор завершить його у вікні Chrome на Mac. Після цього натисніть «Повторити вхід на Mac» у меню «Мої акаунти». |
| `datadome_challenge` | Потрібне підтвердження | Vinted показав перевірку на робота. | Оператор пройде її на Mac. Після цього натисніть «Повторити вхід на Mac». |
| `blocked` | Vinted обмежив доступ | Vinted тимчасово обмежив доступ для цього акаунта. | Повторні спроби протягом 3 годин не допоможуть і можуть погіршити ситуацію. Спробуйте пізніше. |
| `blocked_cooldown` | Vinted обмежив доступ | Після обмеження від Vinted ще триває пауза. | Повторіть вхід після її завершення. |
| `profile_busy` | Mac зайнятий | Mac зараз виконує іншу операцію з цим акаунтом. | Повторіть вхід за хвилину. |
| `login_busy` | Вхід уже виконується | Вхід для цього акаунта вже запущено. | Зачекайте кілька хвилин і перевірте стан у «Мої акаунти». |
| `agent_unreachable` | Mac недоступний | Mac тимчасово недоступний. | Спробуйте, коли він буде онлайн: кнопка «Повторити вхід на Mac». |
| `bad_credentials` | Невірний email або пароль | Vinted не прийняв email або пароль. | Відкрийте нове посилання Connect і введіть дані ще раз. |
| `login_required` | Сесія застаріла | Сесія на Mac більше не діє. | Повторіть вхід. |
| `login_error` | Не вдалось | Внутрішня помилка входу. | Повторіть вхід або напишіть оператору. |
| `agent_auth` | Помилка налаштування | Mac відхилив секретний ключ сервера. | Напишіть оператору: потрібно звірити MAC_AGENT_SECRET. |
| `agent_unconfigured` | Помилка налаштування | Не налаштовано зв'язок із Mac або ключ шифрування. | Напишіть оператору. |
| `credentials_missing` | Немає збереженого пароля | Тимчасовий пароль уже видалено або минув термін зберігання. | Відкрийте нове посилання Connect і введіть дані ще раз. |

## Підготовка покупки (`/v1/prepare`)

| Код | Повідомлення | Intent після помилки | Кнопка |
| --- | --- | --- | --- |
| `checkout_ready` | Checkout відкрито на Mac. | `confirmed` | «Підтвердити оплату» (якщо Mac повернув суму) |
| `login_required` | Сесія Vinted на Mac застаріла. Повторіть вхід в акаунт. | `awaiting_confirm` (можна повторити) | «🔁 Повторити вхід на Mac» (лише в особистому чаті) |
| `account_missing` | Акаунт Vinted для цього регіону не підключено. | `awaiting_confirm` (можна повторити) | немає |
| `checkout_incomplete` | У Vinted-акаунті бракує адреси або картки. | `awaiting_confirm` (можна повторити) | немає |
| `item_unavailable` | Лот уже недоступний (проданий або прихований). | `failed` | немає |
| `buy_not_found` | На сторінці лота не знайдено кнопку «Купити». | `failed` | немає |
| `datadome_challenge` | Vinted показав перевірку на робота. Її має пройти людина у Chrome на Mac. | `awaiting_confirm` (можна повторити) | «Перевірити після ручної перевірки» і «Скасувати» |
| `blocked` | Vinted тимчасово обмежив доступ. Повторні спроби протягом 3 годин не допоможуть. | `awaiting_confirm` (можна повторити) | немає |
| `blocked_cooldown` | Триває пауза після обмеження від Vinted. Повторіть пізніше. | `awaiting_confirm` (можна повторити) | немає |
| `profile_busy` | Mac зайнятий іншою операцією з цим акаунтом. | `awaiting_confirm` (можна повторити) | немає |
| `pay_screen_not_found` | Не знайдено екран оплати у checkout. | `failed` | немає |
| `browser_error` | Помилка браузера на Mac. | `failed` | немає |
| `agent_unreachable` | Mac недоступний. Перевірте, що він увімкнений і тунель працює. | `awaiting_confirm` (можна повторити) | немає |
| `agent_auth` | Mac відхилив секретний ключ сервера (MAC_AGENT_SECRET). | `failed` | немає |
| `agent_unconfigured` | Не налаштовано зв'язок із Mac (MAC_CHECKOUT_URL / MAC_AGENT_SECRET). | `failed` | немає |
| `agent_error` | Mac повернув некоректну відповідь. | `failed` | немає |
| `bad_request` | Некоректні дані запиту до Mac. | `failed` | немає |

Перед викликом Mac сервер перевіряє акаунт: немає рядка → `account_missing`; пауза після блокування → `blocked_cooldown`; статус не `logged_in` → `login_required`. Усі три без виклику Mac. `profile_busy` повторюється один раз через 30 с.

## Оплата (`/v1/pay/{checkout_id}`)

Кнопка «Підтвердити оплату» працює лише при `VINTED_PAY_ON_CONFIRM=1`. Сума береться з `summary` підготовленого checkout і зберігається в `purchase_intents` (`expected_total_cents`, `expected_currency`). Рівно одна спроба на intent: `claim_pay` атомарно ставить `pay_attempted_at`.

| Код | Повідомлення | Статус intent | Спробу повернуто |
| --- | --- | --- | --- |
| `order_confirmed` | ✅ Vinted підтвердив замовлення. | `paid` | ні |
| `already_paid` | Це замовлення вже оплачено. | `paid` | ні |
| `pay_clicked_unverified` | ⚠️ Pay натиснуто, але Vinted не підтвердив замовлення. Перевірте акаунт Vinted і не оплачуйте вдруге. | `pay_unverified` | ні |
| `three_ds_required` | 🔐 Потрібне підтвердження в банку (3-D Secure). Завершіть його у Chrome на Mac або в застосунку банку. | `three_ds_required` | ні |
| `pay_error` | ⚠️ Помилка під час оплати: невідомо, чи вона пройшла. Перевірте акаунт Vinted і не оплачуйте вдруге. | `pay_unverified` | ні |
| `amount_mismatch` | Сума в checkout змінилась і не збігається з підтвердженою. Оплату не виконано. Нічого не списано. | `confirmed` | так |
| `not_ready` | Checkout уже не готовий (закрито або застарів). Оплату не виконано. Нічого не списано. | `awaiting_confirm` | так |
| `pay_disabled` | Оплата вимкнена на Mac. Нічого не списано. | `confirmed` | так |
| `would_click` | Пробний режим Mac (PAY_DRY=1): Pay не натиснуто. Нічого не списано. | `confirmed` | так |
| `agent_auth` | Mac відхилив секретний ключ сервера. Нічого не списано. | `confirmed` | так |
| `agent_unconfigured` | Не налаштовано зв'язок із Mac. Нічого не списано. | `confirmed` | так |
| `bad_request` | Некоректний запит до Mac. Нічого не списано. | `confirmed` | так |
| `agent_unreachable` / `agent_error` | «Mac недоступний» (з'єднання відхилено до відправки) | `confirmed` | так |
| `agent_unreachable` / `agent_error` | «Немає відповіді Mac під час оплати» (таймаут чи обрив після відправки) | `pay_unverified` | ні |
| невідомий код, `ok` без коду | «Невідома відповідь Mac на оплату» | `pay_unverified` | ні |

Усе, про що не відомо напевно, що клік не виконувався, не повторюється: `pay_unverified` просить перевірити акаунт Vinted і не оплачувати вдруге. Скасувати checkout після запуску оплати не можна.

## Де лежать дані

| Дані | Таблиця (БД) | Захист | Коли стирається |
| --- | --- | --- | --- |
| Тимчасовий email і пароль | `pending_credentials` (`ACCOUNTS_DB_PATH`) | Fernet, TTL 24 год | успішний вхід, `bad_credentials`, видалення акаунта, прострочення (при читанні й старті) |
| Статус акаунта | `vinted_accounts` | без секретів | видалення акаунта |
| Сумісність меню | `user_sessions` | `blob_enc` порожній для Mac-акаунтів | видалення акаунта |
| Архів старих blob | `user_sessions_archive` | Fernet | лише видаленням акаунта користувачем (службові скрипти не чіпають) |
| Дані доставки (застарілі) | `checkout_prefs` (`CHECKOUT_PREFS_DB_PATH`) | Fernet | видалення акаунта, `cleanup_user.py` |
| Тестовий акаунт | `test_account` | Fernet, без терміну | видалення на сторінці тестового акаунта |
| Checkout і сума | `purchase_intents` (`checkout_id`, `expected_total_cents`, `expected_currency`, `pay_attempted_at`, `pay_code`) | без секретів | `cleanup_user.py` |

Усі видалення йдуть з `PRAGMA secure_delete=ON`. Пароль не потрапляє в логи, тексти винятків, `status_detail` і повідомлення (перевірено тестами); у логах лише імена типів помилок.

## Змінні середовища

| Змінна | Призначення |
| --- | --- |
| `ACCOUNTS_ENCRYPTION_KEY` | Fernet-ключ для паролів і архіву |
| `MAC_CHECKOUT_URL` | адреса агента; лише loopback (SSH-тунель), інакше `agent_unconfigured` |
| `MAC_AGENT_SECRET` | секрет, який сервер шле в `X-Mac-Agent-Secret` |
| `MAC_AGENT_ALLOW_REMOTE` | `1` дозволяє не-loopback адресу (лише для лабораторії) |
| `CHECKOUT_MODE` | `local_playwright` вмикає шлях через Mac |
| `VINTED_PAY_ON_CONFIRM` | `1` вмикає кнопку «Підтвердити оплату» (за замовчуванням `0`) |
| `VINTED_BUYER_CHAT_ID` | явний покупець, якщо власників кілька |
| `OWNER_CHAT_ID` | власник: отримує сповіщення про `blocked` і про профілі, які не вдалось видалити на Mac |
| `CHECKOUT_PREFS_DB_PATH` | БД застарілих даних доставки |

`MAC_AGENT_USER_SESSIONS` більше не читається: сервер не передає на Mac cookies.

## Команди оператора

```
python vinted_account_ctl.py status [chat_id [domain]]      # статуси, спроби, пауза, чи є тимчасовий пароль
python vinted_account_ctl.py retry <chat_id> <domain>       # повторити вхід з тимчасового пароля
python vinted_account_ctl.py check <chat_id> <domain>       # session_check на Mac
python vinted_account_ctl.py deactivate-legacy [chat_id] [--yes]   # старі blob-сесії -> revoked (нічого не видаляє)
python cleanup_user.py <chat_id> [--dry-run|--yes]          # повне видалення користувача з усіх БД
```

Після `cleanup_user.py` профіль Chrome на Mac видаліть вручну: `rm -rf "$HOME/Library/Application Support/marketplace-vinted/acct-c<chat_id>-*"`.

## Видалення акаунта з Telegram

Кнопки «Відключити», «Видалити Vinted <регіон>» і «Почати з нуля» спершу показують підтвердження, яке прямо називає профіль Chrome на Mac. Після «Так» сервер викликає `/v1/profile/delete`, потім стирає рядки в БД. Недоступний Mac не блокує видалення на сервері: оператор отримує повідомлення з командою `rm -rf` для ручного видалення профілю.

## Відомі обмеження

- Назви стадій входу (`login_status`) узято з плану; звірте з `docs/mac_agent_api.md`.
- Глобальної черги входів між акаунтами немає; перепідключайте акаунти по одному. Пауза 3 год після `blocked` діє на рівні акаунта.
- `account_callback` перевіряє доступ за chat_id чату, тому кнопки меню працюють лише в особистому чаті.


## Додаткові коди

- `account_login_required`: акаунт Vinted не залогінений, потрібен вхід. Сервер не купує й просить користувача увійти.
- `delivery_not_set`: Mac-агент не зміг обрати «Ship to home», тому checkout не паркується і Pay не натискається.
