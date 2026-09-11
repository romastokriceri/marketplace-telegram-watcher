# Marketplace Telegram Watcher

Async watcher for eBay, Vinted and Kleinanzeigen listings with SQLite dedupe,
multi-user access control, Telegram posting/management, eBay auction
sniping, and a self-diagnosing Vinted field extractor.

## Install

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

> Якщо `requirements.txt` ще не оновлений — додайте вручну нові залежності
> для OAuth-callback сервера: `pip install fastapi uvicorn cryptography httpx`
>
> Для експериментального скрипта напівавтоматичної купівлі на Vinted (див.
> [нижче](#vinted-напівавтоматична-купівля-wip)) додатково потрібен
> `playwright` (уже в `requirements.txt`) і одноразово
> `playwright install chromium`.

## Configure

Copy `.env.example` to `.env` and fill in the values:

```dotenv
EBAY_CLIENT_ID=
EBAY_CLIENT_SECRET=
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
TELEGRAM_CHAT_ID_FILTERED=

DB_PATH=data/watches.db
ACCESS_DB_PATH=data/access.db
STATS_DB_PATH=data/stats.db
DEDUPE_DB_PATH=data/dedupe.db

# власник бота і клієнт — отримують роль admin автоматично при кожному
# старті (незалежно від того, що в access.db); дізнатись свій chat_id — /whoami
OWNER_CHAT_ID=
OWNER_CLIENT_CHAT_ID=

# eBay OAuth (per-user) — щоб КЛІЄНТИ підключали СВОЇ акаунти для покупок,
# а не використовувався акаунт власника бота
EBAY_RU_NAME=
EBAY_ENVIRONMENT=production
EBAY_OAUTH_SCOPE=https://api.ebay.com/oauth/api_scope
OAUTH_STATE_SECRET=
OAUTH_CALLBACK_PORT=8443
OAUTH_CALLBACK_BASE_URL=
ACCOUNTS_DB_PATH=data/accounts.db
ACCOUNTS_ENCRYPTION_KEY=

# eBay: жорсткий офіційний ліміт Browse API — 5000 запитів/день (за замовчуванням,
# можна підняти через безкоштовний Application Growth Check в eBay Developer Program).
# EBAY_DAILY_BUDGET ділиться порівну між усіма активними eBay-watches і рахує
# інтервал автоматично — чим більше watches, тим довший інтервал на кожен.
EBAY_DAILY_BUDGET=4800
EBAY_POLL_SECONDS=300

# eBay auction sniping — окремий процес ebay_sniper.py, див. секцію нижче
SNIPES_DB_PATH=data/snipes.db
SNIPE_DEFAULT_FIRE_OFFSET_MS=3000

# Vinted/Kleinanzeigen: немає офіційної денної квоти (публічний скрапінг),
# працюють на фіксованому інтервалі — але, як і eBay, ТЕЖ сплять у нічне
# вікно (NIGHT_START_HOUR-DAY_START_HOUR), див. примітку внизу файлу.
# Занизький інтервал (близько 0) підвищує ризик бану по IP/fingerprint.
VINTED_POLL_SECONDS=5
KLEINANZEIGEN_POLL_SECONDS=60

POLL_JITTER_SECONDS=2

# AI-фільтр релевантності (другий, "курований" канал TELEGRAM_CHAT_ID_FILTERED)
# і той самий ключ використовується нічною діагностикою Vinted-екстракторів
# (див. нижче). OPENROUTER_MODELS — список моделей через кому, з ротацією і
# кулдауном на 429 (AiFilter сам перемикається на наступну модель). Порожньо —
# AiFilter бере вбудований DEFAULT_MODELS (актуальні :free vision-моделі).
AI_FILTER_ENABLED=0
OPENROUTER_API_KEY=
OPENROUTER_MODELS=nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,nvidia/nemotron-nano-12b-v2-vl:free,openrouter/free
# OPENROUTER_MODEL=meta-llama/llama-3.3-70b-instruct:free   # DEPRECATED: старе
#   поле для сумісності зі старими .env/тестами — AiFilter його вже не читає,
#   використовуйте OPENROUTER_MODELS (множина) вище.

# Персональний перемикач /ai_filter on|off (за замовчуванням — увімкнено для
# всіх): чи взагалі йдуть чиїсь watches через AI_FILTER_ENABLED. Не плутати з
# самим AI_FILTER_ENABLED — той лишається головним рубильником для всіх.
AI_FILTER_PREFS_DB_PATH=data/ai_filter_prefs.db

# нічна пауза (22:00-08:00 за замовчуванням) тепер стосується ЕБЕЙ, VINTED і
# KLEINANZEIGEN одночасно — усі три watch-цикли засинають до DAY_START_HOUR
DAY_START_HOUR=8
NIGHT_START_HOUR=22
TIMEZONE=Europe/Berlin
```

> ⚠️ `OWNER_CHAT_ID`/`OWNER_CLIENT_CHAT_ID` перевстановлюються при **кожному**
> старті процесу (`ensure_seed_user` в `access.py`) — навіть якщо ви вручну
> зміните роль цього chat_id в `access.db`, вона повернеться назад при
> наступному рестарті, поки значення лишається в `.env`. Змінюйте роль саме
> тут, а не напряму в БД.

### Ліміти eBay Browse API

За замовчуванням eBay дає 5000 запитів/день на застосунок. `EBAY_DAILY_BUDGET`
(4800 — із запасом) автоматично ділиться між активними eBay-watches: більше
watches → довший інтервал на кожен, щоб сумарно не вилізти за межу. Приклад:
5 watches, `DAY_START_HOUR=8`/`NIGHT_START_HOUR=22` (14 год активного поллінгу) →
~52с/watcher. Якщо треба швидше — подайте безкоштовний **Application Growth
Check** через кабінет розробника eBay.

### eBay OAuth: клієнти підключають свої акаунти

Щоб покупки йшли від імені конкретного клієнта (не власника бота), кожен
користувач авторизує **свій** eBay-акаунт через кнопку **🔐 Мої акаунти →
Підключити eBay** в боті. Технічно це окремий OAuth-флоу (Authorization Code
Grant), відмінний від `client_credentials`, який зараз використовує пошук.
Той самий підключений акаунт і його токен (з авторефрешем через `ebay_token.py`)
використовується і для снайпінгу — див. нижче.

Одноразове налаштування:

1. У [eBay Developer Program](https://developer.ebay.com/my/keys) → ваш
   застосунок → **User Tokens** → зареєструйте **RuName** (redirect URL),
   вкажіть туди публічний HTTPS-адрес вашого callback-сервера, наприклад
   `https://ваш-домен.com/ebay/callback`. У `.env` у `EBAY_RU_NAME` запишіть
   **сам RuName** (рядок на кшталт `YourApp-PRD-...`), не цей URL — інакше
   eBay відповідає `invalid_request` / HTTP 400.
2. **Callback-сервер потребує публічної HTTPS-адреси** — eBay не редіректить
   на `localhost`. Для розробки можна тимчасово прокинути тунель (наприклад
   ngrok) і вписати видану ним адресу і в кабінет eBay, і в
   `OAUTH_CALLBACK_BASE_URL` (для продакшену — реальний домен + reverse proxy
   з TLS, наприклад через nginx/Caddy перед `oauth_server.py`).
3. Згенеруйте власні секрети (не використовуйте приклади з коду):
   ```powershell
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
   Перше — в `ACCOUNTS_ENCRYPTION_KEY` (шифрування токенів у БД), друге — в
   `OAUTH_STATE_SECRET` (підпис state-параметра проти підробки посилань).
4. `buy.order` **не** додавайте в `EBAY_OAUTH_SCOPE` і не вмикайте, поки
   eBay не видасть Limited Release. У consent цей scope дає той самий
   HTTP 400 `invalid_request`. Коли видадуть: `EBAY_OAUTH_ALLOW_BUY_ORDER=1`
   і допишіть scope. Снайпінг цей scope не потребує.
5. Спершу протестуйте на `EBAY_ENVIRONMENT=sandbox` із тестовим
   sandbox-акаунтом покупця, перш ніж перемикатись на `production`.

Запустіть callback-сервер окремим процесом поруч зі scheduler і ботом:

```powershell
.\venv\Scripts\Activate.ps1
python oauth_server.py
```

## Run

Найпростіший спосіб — єдина точка входу `run.py`, яка піднімає Telegram-бот
(polling), scheduler і нічний планувальник діагностики екстракторів разом,
в одному event loop:

```powershell
.\venv\Scripts\Activate.ps1
python run.py
```

Альтернатива — запустити бот і scheduler окремими процесами (напр. якщо
хочете рестартувати їх незалежно один від одного):

```powershell
.\venv\Scripts\Activate.ps1
python scheduler.py
```

```powershell
.\venv\Scripts\Activate.ps1
python telegram_bot.py
```

eBay-снайпінг — **окремий процес**, не входить у `run.py` навмисно (час-критичний
код ізольовано від решти навантаження):

```powershell
.\venv\Scripts\Activate.ps1
python ebay_sniper.py
```

### Через Docker / Podman

```powershell
docker compose up -d
```

Назва **сервіса** в `docker-compose.yml` (для `docker compose restart <service>`,
`docker compose logs <service>` тощо) може відрізнятись від назви **контейнера**,
яку Docker Compose формує сам за шаблоном `<проєкт>-<сервіс>-<номер>`. Перевірити:

```powershell
docker compose ps --services
```

Для доступу до файлів усередині контейнера (БД, код):

```powershell
docker exec -it <ім'я_контейнера> ls
```

Утиліти `sqlite3` в образі може не бути — для разових запитів до SQLite
використовуйте вбудований Python-модуль:

```powershell
docker exec -it <ім'я_контейнера> python -c "import sqlite3; c=sqlite3.connect('data/watches.db'); [print(r) for r in c.execute('SELECT owner_chat_id, COUNT(*) FROM watches GROUP BY owner_chat_id')]"
```

### Автозапуск на Windows-сервері (без Docker)

`run.py` не тримає процес живим сам по собі — закриється термінал, зупиниться
і бот. Для продакшену на Windows-сервері використовуйте один з варіантів:

- **NSSM** (Non-Sucking Service Manager) — обгортає `python run.py` (і, за
  потреби, окремо `python ebay_sniper.py`) у Windows-службу з авторестартом
  при падінні та автозапуском при старті ОС;
- Планувальник завдань Windows з тригером «під час запуску системи»;
- WSL + `systemd`/`screen`/`tmux`, якщо доступний.

Логи пишуться і в консоль, і у файл (`run.log` для `run.py`, `ebay_sniper.log`
для сніпера) у поточній робочій директорії — переконайтесь, що служба/скрипт
запускається саме з теки проєкту.

## Telegram Bot

Доступ до бота відкривається автоматично для будь-кого, хто написав `/start`
(multi-user, кожен бачить лише свої підписки). Власник і клієнт з `.env`
(`OWNER_CHAT_ID` / `OWNER_CLIENT_CHAT_ID`) отримують адмін-права незалежно від
стану БД.

### Команди

```text
/start [код_запрошення]  — реєстрація; з кодом клонує чужі активні підписки
/whoami                  — показати свій chat_id (для .env або запрошень)
/list                    — список своїх watches
/pause <id>              — призупинити watch
/resume <id>             — активувати watch
/pause_tag <назва>       — призупинити всі watches з тегом
/remove <id>             — видалити watch
/stats                   — статистика активності бота: запити/хв по платформах,
                            знайдені/опубліковані/відфільтровані AI лоти за
                            останні 24 год, підсумок по снайпах (fired/failed/
                            cancelled) — див. секцію "Статистика" нижче
/require_pets <id>       — персональний перемикач для Kleinanzeigen-watch:
                            постити лише оголошення, де в описі згадано, що
                            господар не проти домашніх тварин. Впливає лише
                            на watch того, хто викликав команду — навіть якщо
                            інші юзери склонували собі той самий watch за
                            інвайтом, у них свій незалежний прапорець.
/ai_filter [on|off]      — персональний перемикач AI-фільтра релевантності:
                            на відміну від /require_pets, діє одразу на ВСІ
                            watches того, хто викликав команду (не на один
                            watch). За замовчуванням — увімкнено. Без
                            аргументів показує поточний стан. Ніяких
                            admin-обмежень — кожен вмикає/вимикає собі сам.
                            Не плутати з AI_FILTER_ENABLED у .env — той
                            лишається головним рубильником для всіх разом;
                            цей перемикач лише звужує коло тих, кого
                            фільтрують, коли головний рубильник увімкнено.
/snipe <лінк_або_id> <ставка> [валюта]
                          — запланувати автоматичну ставку на eBay-аукціон в
                            останні секунди (див. секцію eBay Auction Sniping)
/snipes                  — список своїх запланованих/виконаних снайпів
/cancel_snipe <id>       — скасувати ще не виконаний снайп
```

> ⚠️ `/ai_filter` визначає "свій" chat_id як `update.effective_chat.id` —
> у приватному чаті з ботом це і є ваш особистий chat_id, але якщо колись
> дозволите цю команду в групових чатах/темах, вона перемкне налаштування
> для chat_id ГРУПИ, а не того, хто написав команду. Наразі команда
> зареєстрована глобально (як і решта) — тримайте це на увазі, якщо бот
> взаємодіє з груповими чатами.

Новий watch також можна створити просто вставивши посилання на пошук
(Vinted / eBay / Kleinanzeigen) в чат — бот розпізнає платформу, спитає тег і
почне стежити.

Меню **🔐 Мої акаунти** дозволяє кожному користувачу підключити свій
eBay-акаунт через OAuth (бот не бачить пароль — авторизація відбувається на
сайті eBay). Потрібен запущений `oauth_server.py`, див. вище. Той самий
акаунт потрібен і для `/snipe`.

Адмінам (`owner`/`owner_client`) доступне меню **👥 Користувачі**: запрошення
нових користувачів, список, деактивація/реактивація доступу, статистика
запитів/хв по платформах. Через UI не можна прибрати доступ іншому адміну —
для зміни ролі власника/клієнта редагуйте `.env` (див. примітку в
[Configure](#configure)).

## Статистика (stats.py)

`stats.py` пише в `STATS_DB_PATH` дві категорії подій:

- **`requests`** (як і раніше) — один рядок на кожен реальний мережевий
  запит до платформи (eBay/Vinted/Kleinanzeigen); звідси рахується
  запити/хв для адмін-меню (`requests_per_minute`).
- **`events`** (нове, поверх того, що вже було — стара таблиця й функції не
  чіпались) — генеричний журнал подій `event_type`/`platform`/`detail`, і
  зручні функції-обгортки над ним:
  - `record_item_found(platform)` / `record_item_posted(platform)` /
    `record_item_ai_filtered(platform)` — скільки лотів знайшли,
    опублікували, і скільки відсіяв AI-фільтр, по кожній платформі
  - `record_snipe_outcome(status)` (`fired`/`failed`/`cancelled`) — **вже
    підключено і реально пише дані**: `ebay_sniper.py` викликає це при
    кожному пострілі/провалі, `snipe_handlers.py` — при `/cancel_snipe`
  - `record_error(source, detail)` — загальний лічильник помилок по джерелу
    (напр. `"ebay_parser"`, `"vinted_session_bootstrap"`)

`stats.daily_summary()` збирає все в один словник (req/min по платформах +
items found/posted/ai_filtered за 24 год + snipe outcomes за 24 год) — саме
його варто використовувати для тексту `/stats`, а не збирати кожну цифру
вручну окремими запитами.

> ⚠️ **Частково підключено.** `record_snipe_outcome` вже реально працює
> (сніпер і `/cancel_snipe` його викликають). А от
> `record_item_found`/`record_item_posted`/`record_item_ai_filtered` — це
> готові й самі по собі робочі функції, але їх ще ніде не викликано з
> `scheduler.py`, бо в мене немає його поточної повної версії (лише фрагменти
> з попереднього мержу). Скиньте актуальний `scheduler.py` — довиправлю три
> виклики в потрібних місцях (де він отримує `items` від парсера, де
> публікує лот, і де AI-фільтр повертає "нерелевантно").

## eBay Auction Sniping

Окремий процес `ebay_sniper.py` виконує повністю автоматичну ставку в останні
секунди аукціону через легасі Trading API (`PlaceOffer`), авторизований тим
самим OAuth-токеном юзера, що й у `accounts.db`.

- `/snipe <лінк_або_id> <максимальна_ставка> [валюта=EUR]` — перевіряє лот
  (`GetItemStatus`) і зберігає завдання в `snipes.db`
- Постріл — за `SNIPE_DEFAULT_FIRE_OFFSET_MS` (типово 3с) до `item_end_time`;
  незадовго до пострілу звіряється, чи продавець не продовжив лістинг
- `PlaceOffer` підтверджує лише "ставку прийнято", **не** "ти виграв" —
  результат (won/lost) наразі не визначається автоматично, перевіряйте
  вручну на eBay після завершення лоту
- **Маркетплейс визначається автоматично** з домену посилання, яке юзер
  вставляє в `/snipe` (`ebay.de` → `de`, `ebay.co.uk` → `uk`, і т.д. — див.
  `EBAY_DOMAIN_TO_MARKETPLACE` у `snipe_handlers.py`) і зберігається разом
  зі снайпом у `snipes.db` (колонка `marketplace`), звідки `ebay_sniper.py`
  бере правильний Trading API SiteID (`SITE_IDS_BY_MARKETPLACE` у
  `ebay_trading.py`) для `GetItemStatus`/`PlaceOffer`. ~~Раніше SiteID був
  захардкоджений на Germany (77) для будь-якого маркетплейсу~~ — виправлено.
  ⚠️ Якщо юзер вставляє **голий item_id без посилання**, маркетплейс
  визначити нізвідки — використовується дефолт `de`.
- **Будь-яка помилка трейдингу** (немає токена, `PlaceOffer` відхилено,
  внутрішня помилка, лот перестав бути активним, провал попередньої звірки
  перед пострілом) шле повідомлення і власнику снайпу, і окремо — в
  особистий чат адміна (`OWNER_CHAT_ID`), з міткою `[admin]`, щоб адмін не
  дізнавався про провалені ставки постфактум від юзера
- Кожен постріл/провал/скасування пишеться в `stats.py`
  (`record_snipe_outcome`) — видно в `/stats`
- Запускати окремим процесом/службою від `run.py`/`scheduler.py`

## Vinted: надійність і self-healing

- `vinted_parser.py` — на `requests.Session` (по одній сесії на регіон),
  виконується через `asyncio.to_thread` (не блокує event loop, хоч це і не
  async-native клієнт)
- **401/403**: одна автоматична спроба форс-рефрешу сесії (повторний GET
  головної сторінки) і повторний запит; якщо це не допомогло — цикл поллінгу
  просто повертає порожній список цього тику (⚠️ немає зростаючої паузи чи
  лічильника підряд-невдач для 403 — кожен наступний тик пробує знову з тим
  самим інтервалом; якщо 403 стає хронічним, варто додати escalating backoff,
  аналогічний до 429 нижче)
- **429 (Too Many Requests)**: per-domain кулдаун — перед кожним запитом
  парсер перевіряє, чи домен ще не "охолоджується" від попереднього 429, і
  якщо так, пропускає мережевий виклик узагалі. При отриманні 429 читає
  заголовок `Retry-After` (якщо є) і виставляє кулдаун саме на цей час,
  інакше — 30с за замовчуванням. Оскільки сесії/кулдауни зберігаються
  per-domain (не per-watch), усі watches, що діляться одним `VintedParser` і
  доменом, автоматично перестають бити цей хост на час кулдауну — а не
  кожен окремо ловить свій власний 429 на наступному тику
- `vinted_extractors.py` + `nightly_extractors.py` — нічна (23:05 за
  `TIMEZONE`) AI-діагностика полів, що перестали видобуватись
  (`FIELD_STRATEGIES` для `photo`/`description`/`price`/`location`):
  пропозиція нового шляху перевіряється на реальних зразках
  (`verify_proposed_path`) і йде на затвердження людині, а не застосовується
  автоматично
  - Діагностика раз на ніч агрегує зразки з усіх активних Vinted-watches
    (до 5) ПЕРЕД перевіркою кожного поля — тобто максимум одна AI-діагностика
    і одна pending-пропозиція на поле за ніч, а не по одній на кожен watch,
    де trapped fail_sample
  - Дедуплікація + TTL (24 год): якщо для поля вже висить незатверджена
    пропозиція молодша за TTL — нова діагностика для цього поля цієї ночі
    пропускається; прострочені pending-записи самі підчищаються при кожному
    створенні нової пропозиції
  - Алерт про нову пропозицію йде адмінам (`OWNER_CHAT_ID`/
    `OWNER_CLIENT_CHAT_ID`) — не власнику того watch, на чиїх даних випадково
    спрацював fail_sample: затвердження — це зміна коду (спільний
    `FIELD_STRATEGIES`), а не персональне налаштування, і лише адміни можуть
    його виконати
  - `/approve_extractor <id>` — зареєстрована команда, обмежена ролями
    `owner`/`owner_client`; неадмін отримує явну відповідь "Ця команда
    доступна лише адмінам" замість мовчазного ігнорування
  - ⚠️ Наразі покриває лише 4 поля — `title`/`url`/`id`/`currency` досі без
    fallback у `vinted_parser._parse_item`
  - ⚠️ Затверджені шляхи (як і pending-пропозиції) живуть лише в пам'яті
    процесу — рестарт відкочує все до дефолтів з коду

### Vinted: напівавтоматична купівля (WIP)

Довгостроковий план — кнопка "Buy / open item" (вже є в `build_keyboard`) →
тап відкриває чекаут з заповненими даними вашого акаунту → форма
підтвердження в Telegram перед фінальною оплатою. Це вимагає логіну в реальний
Vinted-акаунт через контрольований браузер (Playwright), збереження сесії і
дійти до внутрішнього checkout — Vinted не має публічного API для цього.

Перший, найризикованіший крок перевіряється окремим **ізольованим
експериментальним скриптом** `vinted_login_experiment.py` — НЕ частиною
бота, не підключений нікуди в `run.py`/`scheduler.py`:

```powershell
pip install playwright   # вже в requirements.txt
playwright install chromium

python vinted_login_experiment.py login   # видимий браузер, логін вручну
python vinted_login_experiment.py check   # чи сесія досі жива без релогіну
```

Зберігає сесію у `vinted_session.json` (plaintext, НЕ комітити, додати в
`.gitignore`) — для реальної інтеграції в бот знадобиться шифрування (Fernet),
за зразком `accounts_db.py`, і окрема таблиця під сесію-блоб (не OAuth-схема
`access_token`/`refresh_token`, бо Vinted-сесія — суцільний `storage_state`
JSON без єдиного `expires_at`, якому можна довіряти).

⚠️ Свідомо НЕ автоматизуємо проходження капчі/2FA — скрипт лише чекає, поки
ви самі залогінитесь у видимому браузері.

## Telegram: надійність постингу

- Per-chat throttle (~1.1с між викликами Telegram API в один і той самий
  `chat_id`, серіалізовано через lock) — усуває корінь flood control: пачка
  постів з різними лотами більше не летить одночасно в один чат
- При `RetryAfter` (flood control, HTTP 429 від Telegram) чекає РЕАЛЬНИЙ час
  з відповіді Telegram (`retry_after`, з обмеженням зверху 30с), а не
  фіксований бекофф
- Якщо `send_photo` впав через flood control — більше НЕ тисне одразу
  fallback на `send_message` в той самий чат (це подвоювало навантаження
  саме під час активного ліміту); fallback лишається тільки для інших
  помилок (напр. битий `image_url`)
- `MAX_RETRIES=5` (було 2) — реальні вікна очікування Telegram (10-12с)
  вимагають більше спроб, ніж фіксований `2×attempt`-бекофф міг покрити
- ⚠️ Throttle діє в межах ОДНОГО процесу/event loop — якщо кілька окремих
  процесів пишуть в один `chat_id` одночасно, лок їх не бачить один одного

## Utility scripts

- `cleanup_user.py <chat_id> [--yes|--dry-run]` — безпечне повне видалення
  користувача (прев'ю + бекап `.bak` + підтвердження) з `access.db`,
  `watches.db`, `accounts.db`, `snipes.db`. `group_topics.db` не чіпає
  автоматично — перевіряйте вручну
- `get_ka.py` — разова діагностика вилучення фото з Kleinanzeigen-сторінки
  (og:image → gallery → JSON-LD), не частина основного пайплайну
- `vinted_login_experiment.py` — ізольований (не частина бота) тест
  Playwright-логіну в Vinted, див.
  [Vinted: напівавтоматична купівля (WIP)](#vinted-напівавтоматична-купівля-wip)
- `dump_context.py` — генерує `context_dump.md`: збирає повний контекст
  (конкретні файли/фрагменти + відомий діагноз) під конкретну задачу
  діагностики/фіксу, щоб кидати одним шматком іншому агенту без ручного
  копіювання файлів. Написаний під конкретну одноразову задачу (Vinted
  403-шторм + `/approve_extractor`, вже вирішено) — перед повторним
  використанням під нову задачу оновіть `KNOWN_ISSUES`/маркери під неї,
  див. "Session log" на початку файлу

## Test

```powershell
.\venv\Scripts\Activate.ps1
pytest tests/ -v
```
