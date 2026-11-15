# Mac-агент: API

## Стадії входу і перевірка сесії (A3)

### GET /v1/login/status/{account_id}

Повертає `{stage, since, detail}`. Без lock, тому відповідає, поки йде вхід.
`stage`: `idle`, `opening`, `gates`, `switching`, `email_form`, `typing`, `submitted`,
`waiting_human`, `verifying`, `done`. `since` — unix-секунди початку поточної стадії
(0 = ще не було). `detail` — фіксований короткий рядок без персональних даних
(наприклад `captcha`, `form_not_opened`, `bad_credentials`). Стадії живуть у пам'яті
агента 6 годин; після перезапуску агента все `idle`.

### POST /v1/session/check

Запит `account_id, domain`. Відповідь `ok, code, message, logged_in, token_fresh`.
Коди: `ok`, `login_required`, `blocked`, `profile_busy`, `datadome_challenge`,
`bad_domain`, `bad_account`, `browser_error`. Відкриває головну, закриває cookie і
вибір країни, читає cookie `access_token_web` і наявність кнопки входу. Інших кліків
немає, вікно закривається. Якщо діє cooldown після блокування, Chrome не відкривається.

**Увага про `token_fresh`.** Vinted видає гостю власний `access_token_web`, тому на порожньому
профілі `token_fresh` може бути `true` при `login_required`. Ознака входу це свіжий токен
разом з відсутністю кнопки входу (`logged_in`), а не токен сам по собі.

### POST /v1/login: код bad_credentials

Повертається, лише якщо після submit URL лишився `/member/login` і на формі видно
елемент із відомих селекторів помилки. Поки список селекторів порожній, невірні
дані завершуються як `login_timeout`: код ніколи не вгадується.

Зняття селектора (один навмисний хибний вхід на `test1`, не більше):

1. Запустити агента з `MAC_AGENT_DEBUG=1`.
2. Відправити вхід на `test1` з хибним паролем і дочекатися 5 секунд після submit.
3. У логу агента рядки `[login][debug] error-candidate ...` покажуть тег, `data-testid`,
   `role` і початок тексту кандидатів. Текст із `@` приховується.
4. Записати знайдений селектор у `_LOGIN_ERROR_SEL` у `checkout/mac_agent.py`
   (тимчасово можна через `MAC_AGENT_LOGIN_ERROR_SEL`) і внести його в цей розділ.

Знятий селектор: _ще не знято_.

### Змінні середовища

| Змінна | Типово | Призначення |
| --- | --- | --- |
| `MAC_AGENT_DEBUG` | `0` | Діагностичні рядки кандидатів на помилку входу |
| `MAC_AGENT_LOGIN_ERROR_SEL` | порожньо | Додатковий селектор помилки входу (CSS) |

## Prepare: summary, cooldown і паузи (A4)

`POST /v1/prepare` додає у відповідь `summary` (або `null`):
`{total_cents, currency, shipping_cents, address_present, card_present, card_last4}`.
`None` у полі означає «не прочитано», а не нуль. `address_present` і `card_present` визначаються за
відсутністю маркерів порожнього стану (`empty-shipping-address-details`, `payment-card-add-button`);
при `checkout_incomplete` вони показують, чого саме бракує. `total_cents`, `shipping_cents`, `card_last4`
читаються з селекторів нижче; суми в центах (`int`), `card_last4` рядок із 4 цифр.

Коди prepare: до відомих додано `blocked`. Він повертається одразу, без відкриття Chrome, якщо діє
cooldown (глобальний або цього акаунта), і так само, якщо під час кроків з'явилась сторінка
«доступ тимчасово обмежено».

### Cooldown-стан

Файл `~/.vinted_agent_state.json`: `{"global_until": <unix>, "accounts": {"<account_id>": <unix>}}`.
При блокуванні cooldown (3 години) ставиться для всього Mac і для акаунта, на якому його помічено.
Старий файл `~/.vinted_agent_block_until` при старті агента переноситься, якщо cooldown ще діє.
Видаляти `~/.vinted_agent_state.json` вручну не можна, поки блокування реальне.

### Паузи між кроками

0,5–2 с перед кліком Buy й після кроку «continue». `MAC_AGENT_STEP_PAUSE_MAX_MS=0` вимикає (три паузи по 0,5–2 с, тобто до 6 с у сумі).

### Зняття селекторів summary

1. Додайте в акаунті `test1` адресу й картку (власник), запустіть агента з `MAC_AGENT_DEBUG=1`.
2. Зробіть prepare лота. У логу рядки `[dbg:summary] testid=... amounts=[...] masked_card=...`:
   тільки `data-testid`, тег і самі суми, без імен чи адрес.
3. Оберіть листовий елемент (найменше `children`) для суми, доставки й картки. Швидка перевірка без
   правки коду: `MAC_AGENT_SUMMARY_SEL_TOTAL`, `MAC_AGENT_SUMMARY_SEL_SHIPPING`,
   `MAC_AGENT_SUMMARY_SEL_CARD` (один CSS-селектор кожна). Потім впишіть їх у `_SUMMARY_SEL`.

Знято на `vinted.fr` (акаунт `test1`): сума до сплати `single-checkout-order-summary-total-to-pay-price`, доставка `checkout-order-summary-v2-price-shipping-price`, картка `payment-details` (останні 4 цифри з тексту на кшталт «termine par 1234»). Для інших доменів не перевірено.

| Змінна | Типово | Призначення |
| --- | --- | --- |
| `MAC_AGENT_STEP_PAUSE_MAX_MS` | `2000` | Верхня межа паузи між кроками; `0` вимикає |
| `MAC_AGENT_SUMMARY_SEL_TOTAL`, `_SHIPPING`, `_CARD` | порожньо | Селектор тексту з сумою, доставкою, карткою |

Дампи кнопок (`[dbg:...]`) тепер друкуються лише при `MAC_AGENT_DEBUG=1` (раніше за замовчуванням були увімкнені). У дампі кнопок текст адреси, оплати й контактів замінюється на `<hidden>`.

## Pay (A5)

`POST /v1/pay/{checkout_id}` з тілом `{expected_total_cents, currency}`. Відповідь:
`{ok, code, message, checkout_id, total_cents, currency, url_path}` (`url_path` без query).

**Прапори.** Без `MAC_AGENT_ALLOW_PAY=1` завжди `pay_disabled`, нічого не перевіряється й не натискається.
Із `ALLOW_PAY=1`, але без явного `MAC_AGENT_PAY_DRY=0`, це dry-run: усі перевірки виконуються, у лог іде
`[pay] DRY: would click Pay`, відповідь `would_click` (`ok=false`, гроші не списано). Справжній клік лише при
`ALLOW_PAY=1` **і** `PAY_DRY=0`. Режим друкується при старті агента.

**Коди.** `order_confirmed` (`ok=true`), `pay_clicked_unverified`, `three_ds_required`, `amount_mismatch`,
`not_ready`, `already_paid`, `pay_error`, `pay_disabled`, а також `would_click` (лише dry-run, додано до
контракту; сервер має трактувати його як «не оплачено»).

**Перед кліком** (інакше нічого не натискається): `checkout_id` збігається з припаркованим; вікно відкрите;
адреса сторінки на домені цього checkout і шлях починається з `/checkout`; немає сторінки блокування;
немає маркерів порожньої адреси чи картки; кнопка `single-checkout-order-summary-purchase-button` видима й
активна; сума на сторінці дорівнює `expected_total_cents`, а валюта (якщо прочитана) збігається, інакше
`amount_mismatch`. Сума, яку не вдалося прочитати, дає `not_ready`.

**Рівно один клік.** `checkout_id` позначається як оплачений ДО кліку. Повторний виклик (також паралельний,
також після невдалого кліку) дає `already_paid`; для нової спроби потрібен новий prepare. Після кліку вікно
лишається відкритим (таймер парковки запускається заново), щоб людина могла завершити 3DS.

**Після кліку.** Агент розпізнає 3DS і підтвердження лише за правилами `_PAY_3DS_RE` / `_PAY_CONFIRM_RE`
(або `MAC_AGENT_PAY_3DS_RE` / `MAC_AGENT_PAY_CONFIRM_RE`, регулярка проти `host+path`). **Правил поки немає:**
URL 3DS і підтвердження невідомі. Тому будь-який клік закінчується `pay_clicked_unverified` після короткого
спостереження (`MAC_AGENT_PAY_OBSERVE_S`, 5 с). Щоб їх дізнатись, власник першу справжню оплату робить сам
вручну з `MAC_AGENT_DEBUG=1`: рядок `[dbg:pay] path=... frame_hosts=[...]` покаже шлях і хости iframe без query.

Перша справжня оплата через агента не робиться, доки правила не знято й не перевірено на тестовій покупці.

| Змінна | Типово | Призначення |
| --- | --- | --- |
| `MAC_AGENT_ALLOW_PAY` | `0` | Дозвіл на ендпоінт: без `1` завжди `pay_disabled` |
| `MAC_AGENT_PAY_DRY` | `1` (якщо не задано) | `0` вмикає справжній клік |
| `MAC_AGENT_PAY_OBSERVE_S` | `5` | Спостереження після кліку, коли правил немає |
| `MAC_AGENT_PAY_WAIT_S` | `90` | Очікування після кліку, коли правила задано |
| `MAC_AGENT_PAY_3DS_RE`, `MAC_AGENT_PAY_CONFIRM_RE` | порожньо | Регулярка для 3DS і підтвердження |

## Keepalive (A6)

Щоб сесії жили, агент сам раз на `MAC_AGENT_KEEPALIVE_H` годин (типово 6; `0` вимикає) робить `session/check`
для кожного каталогу профілю `acct-<account_id>-<domain>`, по черзі, з паузою 30–90 с між профілями. Перший
прогін через `MAC_AGENT_KEEPALIVE_FIRST_S` (типово 300 с) після старту. Інших кліків немає (лише закриття
cookie й вибору країни, як у `session/check`). У логу тільки назва профілю й код.

Прогін зупиняється одразу, якщо діє cooldown, або якщо профіль повернув `blocked` чи `datadome_challenge`.
Профіль, зайнятий іншою операцією або з припаркованим checkout, дає `profile_busy` й пропускається.

* `POST /v1/keepalive`: запустити прогін зараз у фоні. Відповідь `{started, running, profiles}`
  (`started=false`, якщо прогін уже триває).
* `GET /v1/keepalive/status`: `{running, started_at, finished_at, results: [{profile, code}]}`.
  `profile` це `acct-...`, `*` означає «усе зупинено» (cooldown), `code` це код `session/check` або `error`.

| Змінна | Типово | Призначення |
| --- | --- | --- |
| `MAC_AGENT_KEEPALIVE_H` | `6` | Інтервал у годинах; `0` вимикає планувальник |
| `MAC_AGENT_KEEPALIVE_FIRST_S` | `300` | Затримка першого прогону після старту |
| `MAC_AGENT_KEEPALIVE_PAUSE_MIN_S`, `_MAX_S` | `30`, `90` | Пауза між профілями |

## Автозапуск агента (A6)

`scripts/install_launchd.sh install` ставить LaunchAgent `com.marketplace.mac-vinted-agent`: агент стартує при
вході в систему, перезапускається після збою (`KeepAlive` лише при ненульовому виході), не дає Mac заснути
від живлення мережі (`caffeinate -s`), працює у видимій сесії (потрібно для Chrome). Лог:
`~/Library/Logs/mac_vinted_agent.log` (ротації немає: зупиніть агента й обнуліть файл, якщо він розрісся).

Тунель має власний LaunchAgent `com.marketplace.mac-home-proxy`, його ставить і знімає
`./scripts/mac_home_proxy.sh install-launchagent` / `uninstall-launchagent`. Інсталятор агента його не чіпає.
Щоб сервер бачив агента, у `scripts/mac_proxy.env` мають бути задані `AGENT_LOCAL_PORT` і `AGENT_REMOTE_PORT`
(типово обидва `43128`); інакше тунель пробросить лише проксі.

Команди: `install`, `uninstall`, `stop` (вивантажити, plist лишається), `start`, `status`; `--dry-run` лише
показує, що було б зроблено (нічого не пишеться й `launchctl` не викликається).

**Оплата в автозапуску вимкнена завжди.** Plist не задає прапорів оплати, а `install` відмовляється, якщо
`mac_proxy.env` вмикає `MAC_AGENT_ALLOW_PAY` або вимикає `MAC_AGENT_PAY_DRY`. Режим видно в логу (`[pay] ALLOW_PAY=0 DRY=1`)
і в `status`. Перевірка робиться лише в момент `install`: якщо пізніше хтось додасть такий рядок в env-файл,
агент підніме його при наступному старті, тому після будь-яких тестів прапори оплати в файлі не лишають.

**Ручний запуск з прапорами.** Поки LaunchAgent працює, порт зайнятий. Спершу `scripts/install_launchd.sh stop`,
потім звичайний запуск `MAC_AGENT_ALLOW_PAY=1 ./scripts/mac_vinted_agent.sh`, після тесту `start`.

**Після перезавантаження Mac.** LaunchAgent стартує лише після входу користувача. Щоб усе піднялось без вашої
участі, потрібен автоматичний вхід (Системні налаштування, Користувачі й групи); він недоступний при увімкненому
FileVault, і це компроміс безпеки: на Mac лишаються відкриті сесії Vinted. Приймання: після перезавантаження
`./scripts/install_launchd.sh status` показує «завантажено» й «/health: відповідає», а тунель
`./scripts/mac_home_proxy.sh status` показує `Overall: UP`.

## Видалення профілю (A8)

`POST /v1/profile/delete` з тілом `{account_id, domain}`. Відповідь `{ok, code, message, deleted}`.

* `ok`, `deleted=true`: каталог профілю видалено.
* `ok`, `deleted=false`: профілю не було, нічого не змінено.
* `profile_busy`: профіль зайнятий, відкритий у Chrome або має припаркований checkout. **Нічого не видаляється.**
  Спершу закрийте вікно або дочекайтесь завершення операції.
* `bad_account`, `bad_domain`, `delete_error`: нічого не видалено.

Видалення не торкається інших профілів і не чіпає cooldown-стан. Сесія цього акаунта після видалення
потребує нового входу (капча й пароль за потреби).
