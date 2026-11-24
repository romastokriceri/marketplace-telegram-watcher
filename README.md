# Marketplace Telegram Watcher

Асинхронний watcher оголошень **eBay**, **Vinted** і **Kleinanzeigen** з
дедупом у SQLite, multi-user доступом, постингом у Telegram (топіки
супергруп), AI-фільтром релевантності, eBay-снайпінгом і custodial-моделлю
акаунтів для майбутньої напівавтоматичної купівлі.

Мова інтерфейсу бота — українська. Код — Python 3.11+.

---

## Статус (висновки)

Оновлено: **2026-09-12**.

### Зроблено

| Область | Що саме |
|--------|---------|
| Полінг | eBay Browse API, Vinted catalog scrape, Kleinanzeigen HTML |
| Нічна пауза | `NIGHT_START_HOUR`–`DAY_START_HOUR` для **усіх трьох** платформ (`NIGHT_PAUSE_PLATFORMS`) |
| Telegram | меню, watches, інвайти, адмінка, топіки супергруп |
| AI-фільтр | глобальний `.env` + персональний `/ai_filter` і кнопка **AI-фільтр** у меню + `/ai_filter_tags` |
| `/stats` | живі RPM за останню хвилину + summary за 24 год (`stats.daily_summary`) |
| eBay OAuth | per-user токени в `accounts.db` (Fernet); RuName ≠ URL; `buy.order` за замовчуванням **не** в consent |
| eBay | Лот відкривається вручну; sniping та автопокупка вимкнені |
| Vinted session store | `sessions_db` + **Vinted Connect** (`/vinted/connect`); check/checkout у `vinted_actor.py` |
| Vinted checkout | `purchase_intents` + **Придбати** → persistent Playwright Buy/Pay; окреме підтвердження в Telegram |
| Actions | **Придбати** лише для Vinted checkout; eBay відкриває лот, Kleinanzeigen відкриває контакт |
| Діагностика | `debug_dumps/` (WARNING/ERROR + JSONL); `vinted_latency.jsonl` (published_at vs seen_at) |
| Тести | OAuth scope/RuName, sessions, night pause, Trading mock/sandbox URL, buy buttons, intents |

### Не зроблено / свідомо відкладено

| Область | Чому |
|--------|------|
| Реальна оплата Vinted без сесії клієнта | Немає публічного buy API; шлях — Connect + `vinted_actor` (не reverse private HTTP) |
| Мовчазна автооплата без Confirm у Telegram | Заборонена; Pay лише після «Придбати» / Confirm |
| Фільтр віку акаунта (Vinted/KA) | **ON**: `< SELLER_MIN_ACCOUNT_AGE_DAYS` (365) → скіп; немає дати → пост |
| `VINTED_SKIP_ZERO_FEEDBACK` | **ON**: 0 відгуків → скіп; немає поля → пост |
| Живий eBay sandbox end-to-end | Потрібні sandbox buyer + тестовий лот; unit/mocks уже є |
| Операційна перевірка нічних логів на сервері | Код готовий — треба `git pull` + рестарт і подивитись `Night pause … for vinted` |
| Реєстрація RuName / eBay RU у кабінеті | Адмін-дія раз у `.env` (не клієнт) |
| Vinted Connect E2E на живому Vinted | Залежить від UI/капчі/2FA на сервері |

**Архітектурне рішення (зафіксовано):** бот — **custodial-агент** (тримає
зашифровані credentials клієнта). Fernet захищає вкрадений файл БД без
`.env`; оператор із доступом до хоста може розшифрувати все. Це суперечить
ToS eBay/Vinted для session-replay / checkout-автоматизації.

**Обхід відсутності buy API (лише для оплати після Confirm):** рекомендовано
Playwright з уже збереженою сесією (шлях B), **не** реверс приватних HTTP API
сайту (шлях C). Деталі — у секції [Купівля](#купівля-custodial--confirm-to-pay).

---

## Install

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium
```

`playwright` потрібен для `vinted_login_experiment.py` і `vinted_actor`
(перевірка сесії). Без Chromium кнопка «Перевірити Vinted-сесію» повідомить
про відсутність браузера.

## Configure

```powershell
copy .env.example .env
```

Заповніть секрети. Повний актуальний список змінних — у **`.env.example`**.
Ключові групи:

- Telegram + `OWNER_CHAT_ID` / `OWNER_CLIENT_CHAT_ID`
- eBay app keys, **`EBAY_RU_NAME` = RuName (не URL callback)**, OAuth secrets
- шляхи БД (`data/…`)
- інтервали поллінгу, нічне вікно, AI / OmniRouter
- `ACCOUNTS_ENCRYPTION_KEY`, `ENABLE_BUY_BUTTON`, `DEBUG_DUMP_*`
- `PURCHASE_INTENTS_DB_PATH`, `SNIPES_DB_PATH`

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_hex(32))"
```

> `OWNER_*` перезаписуються в `access.db` **при кожному** старті
> (`ensure_seed_user`). Роль власника змінюйте в `.env`, не вручну в БД.

### eBay OAuth (коротко)

1. У Developer Program створіть RuName з Auth Accepted URL =
   `https://ваш-домен/ebay/callback`.
2. У `.env`: `EBAY_RU_NAME=<RuName>`, не `https://…`.
3. Окремий процес: `python oauth_server.py` (публічний HTTPS).
4. Не додавайте `buy.order` у scope, поки eBay не видасть Limited Release
   (`EBAY_OAUTH_ALLOW_BUY_ORDER=1` + scope). Інакше consent дає
   `invalid_request` / HTTP 400.
5. Снайпінг працює без `buy.order` (Trading API + user token).

### Ліміти eBay Browse

`EBAY_DAILY_BUDGET` ділиться між активними eBay-watches у межах денного вікна
(до нічної паузи). За замовчуванням ~5000 req/день на застосунок.

## Run

Windows (рекомендовано): подвійний клік / cmd:

```bat
run.bat
```

Бат сам знаходить `venv\Scripts\python.exe` або лаунчер `py -3`
(не треба, щоб `python` був у PATH). Якщо бачиш
`'python' is not recognized` — саме це: запускай `run.bat` або
`py run.py`, не голий `python`.

```powershell
.\venv\Scripts\Activate.ps1
python run.py
```

Піднімає бот + scheduler + нічну діагностику екстракторів в одному loop.
`run.bat` також відкриває окреме вікно з `oauth_server.py` (eBay OAuth +
Vinted Connect).

Окремо (за потреби):

```powershell
python oauth_server.py    # вже стартує з run.bat; можна й вручну
```

Логи: `run.log`, плюс `debug_dumps/` (якщо
`DEBUG_DUMP_ENABLED=1`).

**Хмарний доступ до помилок** (без SSH): при `DEBUG_CLOUD_ALERTS=1` (дефолт)
ERROR+ йдуть у **Better Stack** (`BETTERSTACK_SOURCE_TOKEN` +
`BETTERSTACK_INGEST_HOST` з Sources → HTTP). Live tail / пошу / алерти —
у кабінеті Better Stack. Опційно: `DEBUG_CLOUD_TELEGRAM=1` (OWNER_CHAT_ID)
або `DEBUG_CLOUD_WEBHOOK_URL`. Кулдаун `DEBUG_CLOUD_COOLDOWN_SECONDS` ріже
шторм дублікатів. Для WARNING теж: `DEBUG_CLOUD_MIN_LEVEL=WARNING`.

Docker/Podman і NSSM — як і раніше: `docker compose up -d` (локальні
compose-файли в `.gitignore`); на Windows-сервері — NSSM / Task Scheduler.

---

## Telegram Bot

`/start` реєструє користувача. Кожен бачить лише свої watches. Адміни з
`.env` — меню **Користувачі**.

### Команди

```text
/start [інвайт]     реєстрація; з кодом — клон активних watches інвайтера
/help               показати стартове меню та довідку
/whoami             chat_id
/list               мої активні та призупинені підписки
/pause <id>         призупинити свою підписку
/resume <id>        відновити свою підписку
/pause_tag <назва>  призупинити всі свої підписки з тегом
/remove <id>        видалити свою підписку
/stats              RPM зараз + found/posted/AI за 24 год
/ai_filter [on|off] персональний AI (кнопка «AI-фільтр» у меню теж)
/ai_filter_tags     AI по окремих тегах
/require_pets <id>  Kleinanzeigen: лише «тварини дозволені»
/snipes             історичні/збережені eBay auction intents; нові ставки UI не створює

# Лише owner / owner_client
/checkout_stats [години]  Vinted checkout: медіана/p95, CAPTCHA, повільні етапи; типово 24 год
/vinted_proxies           стан ручного Vinted proxy pool
/vinted_proxies test      HTTPS-перевірка кожного IP
/vinted_proxies upload    очікувати .txt з host:port:user:pass
/vinted_proxies clear     стерти ручний список
/vinted_proxies cancel    скасувати очікування .txt
/diagnose_extractors      одразу запустити діагностику Vinted + Kleinanzeigen
/nightly                  аліас /diagnose_extractors
/silence_check            примусова перевірка тиші постингу
/approve_extractor <id>   затвердити запропонований extractor/selector
/register_topic <тип> <owner_chat_id>  прив’язати тему супергрупи
```

Watch також створюється вставкою URL пошуку (Vinted / eBay / Kleinanzeigen).

### Меню акаунтів

- **eBay** — OAuth (пароль бот не бачить).
- **Vinted** — custodial-сесія: згода → імпорт `vinted_session.json` →
  перевірка → unlink. Текст у меню прямо каже, що оператор може
  розшифрувати сесію.

### Кнопки під постом лота

| Кнопка | Коли |
|--------|------|
| Open item | завжди, якщо URL валідний |
| Придбати зараз | Vinted; eBay лише `FIXED_PRICE` (не auction) |
| Написати продавцю | лише Kleinanzeigen (немає checkout) |
| Buy (confirm) | створює `purchase_intent`; оплати ще немає |

Вимкнути deep-link дії: `ENABLE_BUY_BUTTON=0`.

**Tap-count (після тапу в Telegram, орієнтовно):**

- Vinted item page → Buy → checkout: **~2** тапи; фінальний Pay підтверджує людина.
- eBay: відкривається сторінка лота, ставка та оплата виконуються вручну.
- Kleinanzeigen: **~2** до форми повідомлення (не оплата).

---

## Купівля (custodial + confirm-to-pay)

### Що вже є

1. `sessions_db` — Fernet(`storage_state`), згода, статус, unlink.
2. **Vinted Connect** — `oauth_server.py` → `/vinted/connect`: клієнт
   відкриває лінк з бота, вводить email/пароль; Playwright знімає
   `storage_state` **через Mac/residential проксі**, бот шифрує в БД.
3. `vinted_actor.check_session` / `prepare_checkout` — той самий проксі;
   після «Придбати» Buy → checkout у постійному браузері; окреме підтвердження
   в Telegram запускає Pay. 3DS/банківське підтвердження лишається людині.
4. `purchase_intents` + Telegram Confirm / Cancel.

### Локальний Mac checkout і таймінги

Якщо `CHECKOUT_MODE=local_playwright`, сервер надсилає до Mac-agent лише
URL лота та не передає cookies, адресу чи карткові дані. Agent відкриває
видимий **Google Chrome** автоматично лише після натискання `Придбати` в
Telegram. Це не фонове відкриття браузера від звичайного Vinted-полінгу.

Для цього одночасно потрібні `scripts/mac_home_proxy.sh start` і
`scripts/mac_vinted_agent.sh`; перший тримає reverse proxy та agent tunnel,
другий слухає тільки `127.0.0.1:43128` на Mac. CAPTCHA/Datadome не
розв’язується ботом: Chrome лишається відкритим, людина проходить перевірку
в ньому, а потім вручну тисне Telegram-кнопку повторної перевірки.

#### Перший запуск Mac checkout-agent

У `scripts/mac_proxy.env` на Mac мають бути однакові із серверним `.env`
`MAC_AGENT_SECRET` та порти нижче. Це окремо від `VINTED_HTTP_PROXY`: тунель
проксі може працювати, коли агент checkout ще не запущений.

```bash
# scripts/mac_proxy.env (на Mac; не комітити)
REMOTE=Administrator@139.28.36.57
MAC_AGENT_SECRET=вставити_той_самий_секрет_що_на_сервері
MAC_AGENT_PORT=43128
AGENT_LOCAL_PORT=43128
AGENT_REMOTE_PORT=43128
CAFFEINATE=1
```

З кореня репозиторію на **розблокованому Mac у вашій user-сесії**:

```bash
chmod +x scripts/mac_home_proxy.sh scripts/mac_vinted_agent.sh scripts/install_launchd.sh
./scripts/mac_home_proxy.sh install-launchagent
./scripts/install_launchd.sh install
./scripts/mac_home_proxy.sh status
./scripts/install_launchd.sh status
```

`sudo` і Full Disk Access для цього не потрібні: це два user LaunchAgent-и.
Обидва статуси мають показати tunnel/`/health` як UP. Після перезапуску Mac
вони стартують після входу в цей macOS-акаунт. Агент з автозапуску безпечний:
він відкриває Chrome лише після кнопки «Придбати», а фінальний Pay/3DS не
вмикається цими командами.

#### Стійкість Vinted-сесії

Вхід зберігається не в оперативній пам'яті агента, а в окремому сталому
Chrome-профілі на Mac:

```text
~/Library/Application Support/marketplace-vinted/acct-c<TELEGRAM_CHAT_ID>-vinted.fr
```

Тому вимкнення Mac, перезапуск агента чи оновлення репозиторію самі по собі
не повинні вилогінювати Vinted. Не змінюйте `MAC_VINTED_PROFILE_DIR` і не
видаляйте цей каталог. Якщо Vinted відкликав web-сесію, пароль навмисно не
зберігається після успішного Connect — автоматично ввійти заново без пароля,
2FA або CAPTCHA система не може.

Щоб не виявляти прострочення тільки під час покупки, можна ввімкнути один
обережний keepalive на добу для конкретного профілю в `scripts/mac_proxy.env`:

```env
MAC_AGENT_KEEPALIVE_ACCOUNTS=c654441326
MAC_AGENT_KEEPALIVE_H=24
MAC_AGENT_KEEPALIVE_FIRST_S=900
```

Це лише відкриває домашню сторінку Vinted і перевіряє, чи є вхід: Buy, Pay,
паролі та cookies не передаються і не натискаються. Після зміни env один раз
перезапустіть агент. Якщо сесія вже втрачена, при `login_required` Chrome
лишається відкритим у тому самому профілі: оператор може увійти там вручну,
після чого в Telegram натиснути «Мої акаунти» → «Перевірити». Якщо ручний
вхід неможливий, потрібен новий Connect від власниці.

З сервера точна неінвазивна перевірка одного профілю:

```powershell
.\venv\Scripts\python.exe vinted_account_ctl.py status 654441326 fr
.\venv\Scripts\python.exe vinted_account_ctl.py check 654441326 fr
```

`status` не відкриває Vinted. `check` відкриває лише домашню сторінку в уже
наявному Mac-профілі та покаже одне з: сесія жива, потрібен вхід, challenge,
або агент/тунель недоступний.

З Windows-сервера перевірити обидві сторони без відкриття Vinted чи браузера:

```powershell
.\venv\Scripts\python.exe scripts\diagnostics\server_healthcheck.py
```

#### Final Pay після Telegram-підтвердження

Після `Придбати` бот створює checkout у тому самому профілі Chrome на Mac і
показує: регіон Vinted, суму разом, вартість доставки, наявність адреси та
останні чотири цифри картки. `💳 Оплатити …` з'являється **лише** коли:

1. Mac прочитав суму й припаркував саме цей checkout;
2. сервер має `VINTED_PAY_ON_CONFIRM=1`;
3. Mac-agent запущений з `MAC_AGENT_ALLOW_PAY=1` і `MAC_AGENT_PAY_DRY=0`;
4. сума не перевищує `VINTED_PAY_MAX_CENTS` (або ліміт дорівнює `0`).

Кнопка `💳 Оплатити …` надсилає один запит до вже відкритої сесії, ще раз
звіряє суму на сторінці та натискає Pay один раз. Поки кнопку не натиснули,
`❌ Скасувати checkout` закриває припарковане вікно й нічого не списує. Після
відправлення Pay скасування через бот навмисно блокується: результат може
бути невідомим, тому перевіряйте Vinted, а не повторюйте оплату.

На **сервері** в `.env`:

```env
VINTED_PAY_ON_CONFIRM=1
VINTED_PAY_MAX_CENTS=0
```

На **Mac** у `scripts/mac_proxy.env`:

```env
MAC_AGENT_ALLOW_PAY=1
MAC_AGENT_PAY_DRY=0
```

Потім встановити/перезапустити агент тільки явною командою:

```bash
./scripts/install_launchd.sh install --allow-live-pay
# якщо LaunchAgent вже є:
./scripts/install_launchd.sh start --allow-live-pay
./scripts/install_launchd.sh status
```

Не існує технічно чесних «100%»: Vinted може продати лот іншому, змінити суму,
показати challenge або банк може вимагати 3DS. У цих випадках агент не робить
другого кліку; Chrome лишається відкритим для 3DS, а бот повідомляє результат.

Кожна спроба checkout вимірює `browser_context`, `item_navigation`,
`consent_gate`, `buy_click`, `checkout_continue`, `pay_screen_wait` та
server-to-Mac roundtrip. Агрегати без URL, cookies, карток, адрес і вмісту
сторінок зберігаються на сервері у `CHECKOUT_METRICS_DB_PATH` і доступні
власникам командою `/checkout_stats [години]`.

Безпечна разова перевірка реального шляху браузера без Buy/Pay:

```powershell
.\venv\Scripts\python.exe scripts\diagnostics\vinted_mac_checkout_probe.py
```

Вона вибирає випадковий недавній Vinted intent із власної БД, лише відкриває
його в Chrome та повертає JSON-таймінги. Щоб явно вказати лот:

```powershell
.\venv\Scripts\python.exe scripts\diagnostics\vinted_mac_checkout_probe.py --item-url https://www.vinted.de/items/...
```

### Відомі проблеми

#### Vinted просить підтвердити номер телефону (2026-11-18)

**Що спостерігали.** Під час тесту «Тест покупки (до Buy)» через Telegram
(`mac_test.py`) одна спроба дійшла до екрана оплати (`checkout_ready`),
інша завершилась `buy_not_found` («Не знайдено кнопку Buy»). У вікні Chrome
на Mac у цей момент з'явився банер Vinted із проханням підтвердити номер
телефону. Раніше, 2026-11-16, у профілі `acct-test2-vinted.fr` одразу після
логіну був cookie `mandatory_verification_required` (термін до 17.11);
схоже, це та сама вимога верифікації.

**Чого не знаємо.** Чи банер справді був причиною `buy_not_found`: зв'язок
не доведений. Також не з'ясовано, на якому акаунті й на якому лоті це
сталось, і чи зникає банер після підтвердження номера.

**Чому поки не блокує.** Акаунти власниці підтверджені, тож для них
верифікація не очікується. Ризик стосується нових, тестових і клієнтських
акаунтів без підтвердженого телефону.

**Чим небезпечно.** Код `buy_not_found` вводить в оману («лот зник або
змінився UI»), хоча причина в акаунті. Агент не розв'язує такі перевірки
сам: вікно лишається відкритим до TTL, далі потрібна людина.

**Якщо повториться.**

1. Подивитись скриншот невдалої спроби на Mac:
   `~/Library/Logs/marketplace-vinted/shots` (найновіший файл).
2. Перевірити в Chrome, який відкрився, чи є банер або модальне вікно
   верифікації до натискання Buy.
3. Підтвердити номер вручну в цьому акаунті, не закриваючи вікно агента
   раніше за відповідь, і повторити `prepare` один раз.
4. Для деталей запускати агента з `MAC_AGENT_DEBUG=1` і дивитись рядки
   `[dbg:after_buy]` та `[dbg:challenge]` у `~/Library/Logs/mac_vinted_agent.log`.

**Ідея на майбутнє (не реалізовано).** Розпізнавати вікно верифікації в
`prepare` і повертати окремий код (наприклад `verification_required`) з
повідомленням «підтвердіть номер у Vinted», а не `buy_not_found`. Банер
автоматично не закривати.

### Як підключити Vinted (для клієнта)

```text
1. Оператор: живий residential-проксі в пулі (/vinted_proxies) + oauth_server.py
2. Telegram: Мої акаунти → Підключити Vinted → згода → Connect
3. Email + пароль на сторінці → сесія в БД
4. На лоті: «Придбати» → бот сесією клієнта відкриває checkout/Pay
5. Людина натискає фінальний Pay у своєму Vinted-акаунті
```

Імпорт cookies вручну — лише ops-fallback, не для звичайних юзерів.

---

## eBay Auction Sniping

Підтриманий провайдер — **BidSlammer через його документований API**. Це не
eBay Offer API і не browser/reverse-engineering: сам BidSlammer виконує
останню ставку зі своєї інфраструктури.

1. Зареєструйся та прив'яжи eBay **безпосередньо** в BidSlammer.
2. Для API потрібен їхній Power Pack; скопіюй ключ із `Preferences → API`.
3. У серверному `.env` встанови:

```env
EBAY_SNIPER_PROVIDER=bidslammer_api
BIDSLAMMER_API_KEY=<secret>
EBAY_SNIPER_MAX_BID_LIMIT=100
SNIPE_DEFAULT_FIRE_OFFSET_MS=7000
```

Після рестарту під eBay AUCTION з'явиться `🎯 Снайпити`. Бот попросить max
bid і окремо попросить підтвердити його. Лише після `✅ Так` викликається
`addBid`; `/snipes` показує активні записи, а `Скасувати` викликає
`deleteBid`. Зміна ліміту — це delete + add, тому бот чітко повідомляє, якщо
стару ставку видалено, але нову сервіс не прийняв.

Не внось пароль eBay, пароль BidSlammer або API key у Telegram. Ключ зберігай
лише в локальному `.env` сервера.

## Vinted: парсер і self-healing

- HTTP через `curl_cffi` (Chrome JA3); ставити в **venv**, не в system Python.
- Анонімний session per-region — **не** змішувати з user `storage_state`.
- 401/403: один bootstrap-retry; далі circuit-break ~5–30 хв. API 404/не-JSON
  → warm `/catalog` → кілька API URL → HTML fallback:
  1. **Embedded JSON** у SSR (`__NEXT_DATA__` / `"items":[…]`) — майже як API
     (`user`, `created_at_ts`)
  2. **ItemBox DOM** — id/title/price/photo (+ relative time, якщо є)
  3. **`VINTED_HTML_ENRICH=1`** (дефолт) — для нових лотів легка деталка
     (`/api/v2/items/{id}/details` або HTML `/items/{id}`) → `published_at` /
     `seller_meta`
  4. Playwright catalog (`VINTED_PLAYWRIGHT_CATALOG=1`) якщо SSR порожній
- 429: per-domain cooldown (`Retry-After`). Опційно `VINTED_HTTP_PROXY`.
- Нічна діагностика о **23:05** (або вручну `/diagnose_extractors` / `/nightly`):
  1. **Transport probe** (API vs HTML) → алерт адміну при `html_fallback` /
     `markup_drift` / `broken` або зміні mode. **Автоперепис ендпоінта немає** —
     для цього потрібен агент/людина.
  2. **FIELD_STRATEGIES** (JSON-шляхи `photo`/`price`/…) → pending →
     `/approve_extractor`. Лише на API/embedded-shaped raw (html_itembox stubs
     скіпаються, щоб не плодити шумні AI-пропозиції).
- Silence/health probe стукає **усі домени** активних Vinted-watches (не лише de).
- Після рестарту: `STARTUP_SEED_DEDUPE=1` (дефолт) — перший фетч watch лише
  сідить dedupe, без спаму backlog. Перший фетч після night pause — теж seed.
  `ITEM_MAX_AGE_MINUTES=5`: після enrich ріже лоти старші за N хв; для Vinted
  без `published_at_ts` після enrich — теж skip (fail-closed).
- Опційно: `VINTED_LATENCY_LOG`. `VINTED_SKIP_ZERO_FEEDBACK=1` (дефолт):
  0 відгуків → скіп; немає поля → пост. HTML-itembox без `user.*` після
  enrich можуть отримати seller_meta з деталки.
## Надійність Telegram-постингу

Per-chat throttle (~3.1 с), реальний `retry_after` при flood control,
`MAX_RETRIES=5`, без подвійного fallback `send_photo`→`send_message` під
429. Throttle — у межах одного процесу.

---

## Utility

| Скрипт | Призначення |
|--------|-------------|
| `cleanup_user.py` | видалення юзера з відомих БД (+ `user_sessions`, intents) |
| `vinted_login_experiment.py` | ручний логін / check сесії |
| `debug_dump.py` | handlers WARNING/ERROR → `debug_dumps/` |
| `scripts/diagnostics/*` | разові діагностики KA / context dump |

## Test

```powershell
.\venv\Scripts\Activate.ps1
pytest tests/ -v
```

---

## Roadmap (коротко)

1. Деплой + перевірка OAuth (RuName) і нічних логів Vinted.
2. Читати `debug_dumps/vinted_latency.jsonl` кілька днів.
3. `vinted_actor.prepare_checkout` (+ Pay після Confirm) · eBay: заявка на `buy.order`.
4. Не вмикати silent auto-pay без Confirm у Telegram.
