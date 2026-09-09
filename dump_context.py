# dump_context.py — кидай в корінь проєкту (там, де run.py / telegram_bot.py / .env)
# Збирає Project Dump під ДВІ задачі одразу:
#   (a) /approve_extractor — нова адмін-команда в telegram_bot.py
#   (b) fix Vinted 403-шторму (Datadome bootstrap loop) у vinted_parser.py/scheduler.py
# Логіка: спершу пробуємо ВІДОМІ з traceback'у назви файлів (/app/vinted_parser.py,
# /app/scheduler.py), і лише якщо їх нема — фолбек на пошук за вмістом (проєкт міг
# лежати в іншому місці, напр. E:\My_projects\TEMP, зі своєю структурою).
#
# ── Session log (додавай сюди новий запис щоразу, коли переорієнтовуєш дамп
#    під нову задачу — щоб наступний, хто це читає, знав, що вже неактуальне) ──
#   2026-09-01..09: (a)+(b) вище — ВИРІШЕНО. Vinted 403-шторм і команда
#     /approve_extractor вже в проді (є в git log: nightly_extractors.py,
#     vinted_extractors.py, telegram_bot.py). Секції нижче (KNOWN_ISSUES,
#     VINTED_*, SCHEDULER_*) лишені як історичний приклад формату дампу, а
#     НЕ як актуальний опис поточних багів — не сприймай їх як живий баг-репорт.
#   2026-09-09: окрема сесія (не в цьому дампі) закрила: захардкоджений
#     SiteID=77 в ebay_trading.py (тепер параметризовано через marketplace,
#     див. SITE_IDS_BY_MARKETPLACE), мовчазні провали снайпів без сповіщень
#     (ebay_sniper.py тепер шле і власнику, і адміну через
#     _notify_owner_and_admin), і додала реальні метрики в stats.py
#     (record_item_found/posted/ai_filtered, record_snipe_outcome, record_error,
#     daily_summary). Якщо наступна задача — про снайпер/статистику, онови
#     KNOWN_ISSUES/маркери нижче під НЕЇ, а не залишай стосунок до Vinted 403.

import re
from pathlib import Path
from datetime import datetime

# ── Корінь проєкту ────────────────────────────────────────────────────────────
# Якщо запускаєш не з кореня — виправ тут.
PROJECT_ROOT = Path(".")

IGNORE_DIRS = {
    "__pycache__", ".git", "venv", ".venv", "node_modules",
    "data", ".idea", "build",
}

# ── ЩО НЕ ЧІПАТИ: файли з попереднього забракованого патчу ─────────────────────
# Додай сюди імена/шляхи файлів, які агент вже "зіпсував" — щоб не потрапили
# в дамп як зразок і не переписались по колу тим самим кривим кодом.
EXCLUDE_FILES = {
    # "watchers/vinted_extractor_v2.py",
    # "patches/approve_extractor_broken.py",
}

# ── Відомі з traceback'у назви файлів (пробуємо в першу чергу) ─────────────────
# У логах: File "/app/vinted_parser.py", line 113, in fetch / line 122, in _fetch_sync
#          File "/app/scheduler.py", line 205, in _run_group
VINTED_KNOWN_CANDIDATES = ["vinted_parser.py", "watchers/vinted_parser.py", "watchers/vinted.py"]
SCHEDULER_KNOWN_CANDIDATES = ["scheduler.py"]

# Нове (сесія 2026-09-09, снайпер+статистика) — той самий підхід "точний
# шлях з кореня проєкту", але для файлів, які тепер у фокусі активної роботи.
EBAY_SNIPER_KNOWN_CANDIDATES = ["ebay_sniper.py"]
STATS_KNOWN_CANDIDATES = ["stats.py"]

# ── Ознаки потрібних файлів (фолбек — шукаємо по вмісту, не по назві) ──────────
# Vinted-парсер+фетчер: за логами це ОДИН файл (fetch → _fetch_sync → session
# bootstrap → parse), тому шукаємо одним набором маркерів, а не двома окремими.
VINTED_MARKERS = ["vinted", "photo", "description", "price", "location",
                   "requests.get", "httpx", "session bootstrap"]

# scheduler: там, де запускаються group-джоби (звідки await parser.fetch(...))
SCHEDULER_MARKERS = ["_run_group", "parser.fetch", "asyncio"]

# ebay_sniper: сам час-критичний код пострілу/планування ставки
EBAY_SNIPER_MARKERS = ["place_bid", "get_item_status", "fire_offset_ms", "_schedule"]

# stats: генеричний журнал подій + зручні обгортки над ним
STATS_MARKERS = ["record_event", "record_snipe_outcome", "daily_summary"]

# .env — беремо лише ці НАЗВИ (без значень!)
ENV_KEYS_TO_LIST = [
    "TIMEZONE", "OPENROUTER_MODEL", "OPENROUTER_MODELS", "OPENROUTER_API_KEY",
    "OWNER_CHAT_ID", "OWNER_CLIENT_CHAT_ID",
    "VINTED_POLL_SECONDS", "KLEINANZEIGEN_POLL_SECONDS",
    "SNIPES_DB_PATH", "SNIPE_DEFAULT_FIRE_OFFSET_MS", "STATS_DB_PATH",
]

# telegram_bot.py — фрагмент реєстрації адмінських команд
ADMIN_CMD_ANCHOR_MARKERS = ["pause_tag", "owner_client"]

# OpenRouter-виклик — шукаємо функцію, що реально б'є в OpenRouter
OPENROUTER_MARKERS = ["AI_FILTER_ENABLED", "OPENROUTER"]

# ── Діагноз із логів autopost-1 (2026-09-01 21:35–21:44) ───────────────────────
# ⚠️ ІСТОРИЧНИЙ приклад формату дампу — це вже ВИРІШЕНО (див. Session log
# вище). Лишено як зразок того, як писати KNOWN_ISSUES для НОВОЇ задачі, а
# не як актуальний баг-репорт. Онови цей список під поточну задачу перед
# використанням дампу.
KNOWN_ISSUES = [
    "[ВИРІШЕНО, історичний приклад] Vinted 403-шторм: ~9 хв суцільних "
    "`WARNING Vinted API returned 403; refreshing session once` → `ERROR "
    "Vinted session bootstrap failed ... 403 Forbidden for url: "
    "https://www.vinted.fr/`, потім саме минулося. Це Datadome anti-bot бан "
    "по IP/fingerprint (Vinted навмисно блокує нелюдський трафік), а НЕ разова "
    "помилка коду.",
    "[ВИРІШЕНО, історичний приклад] Ймовірна причина ескалації: "
    "VINTED_POLL_SECONDS=5 (агресивний інтервал, про ризик якого прямо "
    "попереджає README) + КОЖЕН 403 одразу тригерить новий bootstrap-запит "
    "без backoff → retry-storm сам себе підживлює.",
    "[ВИРІШЕНО, історичний приклад] У логах видно кілька WARNING в одну й ту "
    "саму секунду з різних груп — схоже, що кілька watch-груп бутстраплять "
    "Vinted-сесію ПАРАЛЕЛЬНО, замість однієї спільної сесії на процес — це "
    "множить кількість запитів до vinted.fr і посилює бан.",
    "[ВИРІШЕНО, історичний приклад] Fix мав бути: exponential backoff+jitter "
    "на повторні 403 (не миттєвий один retry щоразу), лічильник послідовних "
    "403 з тимчасовим 'сном' vinted-групи, і asyncio.Lock навколо "
    "bootstrap-сесії, щоб паралельні групи чекали на спільну сесію, а не "
    "плодили власні bootstrap-запити.",
    "НЕ чіпати kleinanzeigen_parser і VINTED_POLL_SECONDS без окремого запиту — "
    "0 ads по kleinanzeigen схоже на нормальну поведінку (не в скоупі задачі), "
    "а зміна інтервалу — свідомий trade-off швидкість/ризик бану, не баг.",
]


SELF_PATH = Path(__file__).resolve()


def iter_py_files(root: Path):
    for p in root.rglob("*.py"):
        if p.resolve() == SELF_PATH:
            continue  # не скануємо самого себе — інакше false-match на власні маркери
        if any(part in IGNORE_DIRS for part in p.parts):
            continue
        rel = str(p.relative_to(root)).replace("\\", "/")
        if rel in EXCLUDE_FILES or p.name in EXCLUDE_FILES:
            continue
        yield p


def score_file(path: Path, markers: list[str]) -> int:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
    except Exception:
        return 0
    return sum(text.count(m.lower()) for m in markers)


def find_best_match(root: Path, markers: list[str], exclude: set[Path] = frozenset()) -> Path | None:
    """Повертає файл з найбільшою кількістю збігів по markers (>0)."""
    best, best_score = None, 0
    for p in iter_py_files(root):
        if p in exclude:
            continue
        s = score_file(p, markers)
        if s > best_score:
            best, best_score = p, s
    return best


def read_full(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except Exception as e:
        return f"[READ ERROR: {e}]"


def extract_block_around(path: Path, markers: list[str], context_lines: int = 25) -> str:
    """Витягує фрагмент коду навколо перших рядків, що містять ВСІ markers
    (кожен марker хоч десь у вікні), а не весь файл. Для великих файлів,
    де треба лише один шматок логіки (напр. реєстрація команд)."""
    if not path.exists():
        return f"[FILE NOT FOUND: {path}]"
    lines = path.read_text(encoding="utf-8").splitlines()
    lower_markers = [m.lower() for m in markers]
    hit_lines = [
        i for i, line in enumerate(lines)
        if any(m in line.lower() for m in lower_markers)
    ]
    if not hit_lines:
        return f"[MARKERS NOT FOUND in {path}]"
    start = max(0, min(hit_lines) - context_lines)
    end = min(len(lines), max(hit_lines) + context_lines)
    snippet = lines[start:end]
    header = f"# ...рядки {start+1}-{end} з {len(lines)}..." if (start > 0 or end < len(lines)) else ""
    body = "\n".join(snippet)
    return f"{header}\n{body}" if header else body


def extract_function_containing(path: Path, markers: list[str]) -> str:
    """Витягує ЦІЛУ функцію (def...до наступного def на тому ж рівні відступу),
    у тілі якої зустрічається хоч один з markers. Для 'той самий client/функцію
    OpenRouter, а не новий httpx-виклик з нуля'."""
    if not path.exists():
        return f"[FILE NOT FOUND: {path}]"
    text = path.read_text(encoding="utf-8")
    lower_markers = [m.lower() for m in markers]

    func_pattern = re.compile(
        r'^((?:async\s+)?def\s+\w+\([^)]*\)[^\n:]*:\n(?:(?:[ \t].*\n?)|(?:\n))*)',
        re.MULTILINE,
    )
    matches = []
    for m in func_pattern.finditer(text):
        block = m.group(1)
        if any(mk in block.lower() for mk in lower_markers):
            matches.append(block.rstrip())
    if not matches:
        return f"[NO FUNCTION MATCHING {markers} in {path}]"
    return "\n\n# ---\n\n".join(matches)


def find_known_or_best(root: Path, known_candidates: list[str], markers: list[str],
                        exclude: set = frozenset()) -> Path | None:
    """Спершу пробує точні шляхи з traceback'у (найнадійніше — ми знаємо, що
    саме там впав процес). Якщо жодного нема на диску — фолбек на пошук
    за вмістом, бо реальна структура проєкту на диску може відрізнятись
    від того, що видно всередині Docker-контейнера (/app/...)."""
    for cand in known_candidates:
        p = root / cand
        if p.exists() and p not in exclude:
            return p
    return find_best_match(root, markers, exclude=exclude)


def env_var_names_only(env_path: Path, keys: list[str]) -> list[str]:
    """Тільки назви змінних, які РЕАЛЬНО є в .env — без значень."""
    if not env_path.exists():
        return [f"[.env NOT FOUND at {env_path}]"]
    text = env_path.read_text(encoding="utf-8")
    present = []
    for key in keys:
        if re.search(rf'^{re.escape(key)}\s*=', text, re.MULTILINE):
            present.append(key)
        else:
            present.append(f"{key}  (⚠ не знайдено в .env)")
    return present


# ── Збираємо вихід ──────────────────────────────────────────────────────────
output: list[str] = []
output.append("# PROJECT DUMP — Marketplace Telegram Watcher")
output.append("<!-- Задача: /approve_extractor + Vinted-екстрактор (історичний приклад — ВИРІШЕНО, див. Session log) -->")
output.append(f"<!-- Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')} -->\n")

output.append("## Agent Instructions")
output.append(
    "- Не вигадуй шляхи/сигнатури — усе, що треба, вже нижче, повністю або фрагментом.\n"
    "- ⚠️ Секції 1-4 нижче (Vinted 403-шторм + /approve_extractor) — ІСТОРИЧНИЙ "
    "приклад формату дампу, задача вже вирішена (див. Session log на початку "
    "файлу). Секції 5-6 (ebay_sniper.py, stats.py) — актуальний фокус.\n"
    "- Якщо працюєш над НОВОЮ задачею — онови KNOWN_ISSUES і "
    "candidates/markers під неї, перш ніж генерувати дамп повторно.\n"
    "- Файли з попереднього забракованого патчу свідомо ВИКЛЮЧЕНІ (EXCLUDE_FILES) "
    "— не бери їх за зразок.\n"
)

# 0. Відомий діагноз проблеми — щоб агент не гадав причину з нуля
output.append("## Known Issues (діагноз з логів autopost-1, 2026-09-01 21:35–21:44 — ІСТОРИЧНИЙ ПРИКЛАД, вирішено)")
for issue in KNOWN_ISSUES:
    output.append(f"- {issue}")
output.append("")

used_files: set[Path] = set()

# 1. Vinted parser+fetcher — за логами це ОДИН файл (fetch/_fetch_sync/bootstrap/parse)
vinted_file = find_known_or_best(PROJECT_ROOT, VINTED_KNOWN_CANDIDATES, VINTED_MARKERS)

output.append("## 1. Vinted — парсинг + фетч + session bootstrap (файл з traceback'у, історичний приклад)")
if vinted_file:
    output.append(f"### {vinted_file.relative_to(PROJECT_ROOT)}")
    output.append(f"```python\n{read_full(vinted_file)}\n```\n")
    used_files.add(vinted_file)
else:
    output.append("[НЕ ЗНАЙДЕНО автоматично — встав вручну vinted_parser.py "
                   "(з traceback'у: /app/vinted_parser.py, методи fetch/_fetch_sync/"
                   "session bootstrap) або watchers/vinted.py]\n")

# 1b. scheduler.py — де стартують group-джоби (звідки await parser.fetch(...));
# потрібен, щоб перевірити, чи Vinted-групи діляться однією сесією парсера,
# чи кожна створює свою (і тим множить паралельні bootstrap-запити).
output.append("## 1b. scheduler.py — фрагмент навколо _run_group (де тригериться fetch, історичний приклад)")
scheduler_file = find_known_or_best(PROJECT_ROOT, SCHEDULER_KNOWN_CANDIDATES, SCHEDULER_MARKERS)
if scheduler_file:
    output.append(f"### {scheduler_file.relative_to(PROJECT_ROOT)}")
    output.append(f"```python\n{extract_block_around(scheduler_file, ['_run_group'], context_lines=40)}\n```\n")
    used_files.add(scheduler_file)
else:
    output.append("[НЕ ЗНАЙДЕНО автоматично — встав вручну scheduler.py "
                   "(з traceback'у: /app/scheduler.py, рядок ~205, _run_group)]\n")

# 2. run.py — повністю
output.append("## 2. run.py (event loop, де стартують scheduler + bot)")
run_py = PROJECT_ROOT / "run.py"
if run_py.exists():
    output.append(f"```python\n{read_full(run_py)}\n```\n")
else:
    output.append("[run.py не знайдено в корені проєкту]\n")

# 3. telegram_bot.py — тільки фрагмент реєстрації адмінських команд
output.append("## 3. telegram_bot.py — фрагмент реєстрації адмін-команд "
               "(зразок для /approve_extractor, історичний приклад)")
bot_py = PROJECT_ROOT / "telegram_bot.py"
if bot_py.exists():
    output.append(f"```python\n{extract_block_around(bot_py, ADMIN_CMD_ANCHOR_MARKERS)}\n```\n")
else:
    output.append("[telegram_bot.py не знайдено в корені проєкту]\n")

# 4. .env — тільки назви змінних (без значень) + де реально викликається OpenRouter
output.append("## 4. .env — тільки назви змінних (без значень)")
env_path = PROJECT_ROOT / ".env"
names = env_var_names_only(env_path, ENV_KEYS_TO_LIST)
output.append("```\n" + "\n".join(names) + "\n```\n")

output.append("## 4b. Існуючий OpenRouter-клієнт/функція "
               "(де це вже робить AI_FILTER_ENABLED) — переюзати, не писати заново")
openrouter_file = find_best_match(PROJECT_ROOT, OPENROUTER_MARKERS, exclude=used_files)
if openrouter_file:
    output.append(f"### {openrouter_file.relative_to(PROJECT_ROOT)}")
    output.append(f"```python\n{extract_function_containing(openrouter_file, OPENROUTER_MARKERS)}\n```\n")
else:
    output.append("[Файл з викликом OpenRouter не знайдено автоматично — встав вручну]\n")

# 5. ebay_sniper.py — актуальний фокус (сесія 2026-09-09): marketplace-роутинг
# Trading API і сповіщення власнику+адміну про будь-яку помилку трейдингу.
output.append("## 5. ebay_sniper.py — час-критичний код пострілу/планування ставки (актуально)")
sniper_file = find_known_or_best(PROJECT_ROOT, EBAY_SNIPER_KNOWN_CANDIDATES, EBAY_SNIPER_MARKERS, exclude=used_files)
if sniper_file:
    output.append(f"### {sniper_file.relative_to(PROJECT_ROOT)}")
    output.append(f"```python\n{read_full(sniper_file)}\n```\n")
    used_files.add(sniper_file)
else:
    output.append("[НЕ ЗНАЙДЕНО автоматично — встав вручну ebay_sniper.py]\n")

# 6. stats.py — актуальний фокус (сесія 2026-09-09): генеричний журнал подій
# + зручні обгортки (record_item_found/posted/ai_filtered/snipe_outcome/error)
# + daily_summary() для /stats. scheduler.py ще НЕ викликає item_found/posted/
# ai_filtered — це відомий, задокументований у README пробіл, не забудь про
# нього, якщо задача саме про доведення статистики до кінця.
output.append("## 6. stats.py — журнал подій і агрегація для /stats (актуально)")
stats_file = find_known_or_best(PROJECT_ROOT, STATS_KNOWN_CANDIDATES, STATS_MARKERS, exclude=used_files)
if stats_file:
    output.append(f"### {stats_file.relative_to(PROJECT_ROOT)}")
    output.append(f"```python\n{read_full(stats_file)}\n```\n")
    used_files.add(stats_file)
else:
    output.append("[НЕ ЗНАЙДЕНО автоматично — встав вручну stats.py]\n")

# 7. Виключені файли — явно показуємо агенту, що НЕ братимемо за зразок
if EXCLUDE_FILES:
    output.append("## Виключено з дампу (забракований патч — не зразок)")
    output.append("```")
    output.extend(sorted(EXCLUDE_FILES))
    output.append("```\n")

# ── Зберігаємо ──────────────────────────────────────────────────────────────
out_file = PROJECT_ROOT / "context_dump.md"
result = "\n".join(output)
out_file.write_text(result, encoding="utf-8")

size_kb = out_file.stat().st_size // 1024
print(f"✓ {out_file}  ({size_kb}KB)")
print("\nЗнайдено автоматично:")
print(f"  vinted (parser+fetch+bootstrap) : {vinted_file}")
print(f"  scheduler.py (_run_group)       : {scheduler_file}")
print(f"  run.py                          : {'OK' if run_py.exists() else 'НЕ ЗНАЙДЕНО'}")
print(f"  telegram_bot.py                 : {'OK' if bot_py.exists() else 'НЕ ЗНАЙДЕНО'}")
print(f"  .env                            : {'OK' if env_path.exists() else 'НЕ ЗНАЙДЕНО'}")
print(f"  OpenRouter-функція               : {openrouter_file}")
print(f"  ebay_sniper.py                   : {sniper_file}")
print(f"  stats.py                         : {stats_file}")
print("\n⚠ Перевір секції з [НЕ ЗНАЙДЕНО] вручну перед тим, як кидати дамп агенту.")
