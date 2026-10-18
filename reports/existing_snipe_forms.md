# Розвідка наявних eBay-снайп-форм

Стан до реалізації: перевірено `*.py`, назви файлів, таблицю `snipes`, реєстрацію Telegram handlers,
картку лота та launch path. У робочій копії `.env` немає.

| Файл | Функція / компонент | Що робить | Поточний стан |
|---|---|---|---|
| `snipe_handlers.py` | `snipe_ask_callback` | Callback `snipe:ask:<item>:<market>` збирає ліміт і показує форму | Реалізований, але `register()` ніде не викликається в `telegram_bot.py`; callback не активний |
| `snipe_handlers.py` | `snipe_amount_reply` | Приймає суму, одразу створює старий eBay PlaceOffer снайп через `_schedule_snipe_for_user` | Не має потрібної валідації/підтвердження; непридатний без заміни backend виклику на Gixen |
| `snipe_handlers.py` | `snipe_command`, `snipes_list_command`, `cancel_snipe_command` | Старі команди прямої eBay ставки та перегляду/скасування | Модуль існує, але його handlers не зареєстровані |
| `telegram_poster.py` | `build_action_button`, `build_keyboard` | Генерує дії на картках | eBay кнопка навмисно вимкнена; треба повернути кнопку лише для аукціону за Gixen mode і загальним прапорцем |
| `snipes_db.py` | `snipes`, `create_snipe`, `get_snipes_for_owner`, `cancel_snipe` | Зберігає старі PlaceOffer заявки з `pending` та іншими legacy статусами | Схема є, але item_id не unique, Gixen status/error_code відсутні; не можна писати Gixen рядки як legacy `pending`, бо старий снайпер може їх інтерпретувати |
| `ebay_sniper.py` | `_schedule`, `_fire_trend_bid` | Стежить за legacy `pending` та надсилає eBay PlaceOffer | Не змінювати/не викликати в Gixen-потоці |
| `snipe/gixen_adapter.py` | — | Очікуваний Gixen adapter | Файл відсутній у цій копії |
| `config.py` / `.env.example` | `Config`, `load_config()` | Завантажує старі налаштування снайпа; приклад містить тільки SNIPES_DB_PATH та offset | GIXEN_MODE/limit немає в config і прикладі; локального `.env` немає |

Тести `tests/test_ebay_snipe_item_id.py` покривають парсер item ID і перевіряють,
що auction action button лишається вимкненим. Форма для повторного використання
є, але її потрібно доповнити та від'єднати від PlaceOffer перед реєстрацією.

## Після реалізації

Форму `snipe_handlers.py` перевикористано: max bid проходить Decimal-валідацію
і явне підтвердження до виклику адаптера. `telegram_bot.build_application()`
реєструє callbacks і передає текст Gixen-діалогу до форми лише під час очікування
max bid. Кнопка картки відновлена у `telegram_poster.py` під GIXEN_MODE та
ENABLE_BUY_BUTTON. Gixen-рядки мають окреме джерело, щоб legacy PlaceOffer
планувальник їх не вибирав.
