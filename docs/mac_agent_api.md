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
