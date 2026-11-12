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
