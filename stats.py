import sqlite3
import asyncio
from datetime import datetime, timedelta, timezone


DEFAULT_STATS_DB_PATH = "stats.db"

# ── event_type константи для таблиці events (нижче) ─────────────────────────
# Навмисно рядки, а не enum — так простіше додавати нові типи подій, не
# зачіпаючи схему БД.
EVENT_ITEM_FOUND = "item_found"
EVENT_ITEM_POSTED = "item_posted"
EVENT_ITEM_AI_FILTERED = "item_ai_filtered"
EVENT_ITEM_FILTERED = "item_filtered"  # detail: age|feedback|rating|account_age|text|photo|ai
EVENT_SNIPE_OUTCOME = "snipe_outcome"
EVENT_ERROR = "error"

# Дозволені значення detail для EVENT_SNIPE_OUTCOME — тримаємо тут одним
# місцем, щоб record_snipe_outcome і daily_summary завжди рахували ті самі
# статуси (won/lost навмисно НЕ тут: вони наразі не визначаються
# автоматично, див. README → eBay Auction Sniping).
SNIPE_OUTCOMES = ("fired", "failed", "cancelled")


def init_stats_db(db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Генеричний журнал подій поверх requests (яку не чіпаємо, щоб не
        # зламати вже наявні виклики record_request/requests_per_minute).
        # platform і detail можуть бути порожніми — не всі події прив'язані
        # до платформи (напр. record_error("sniper", ...)).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_type_created "
            "ON events(event_type, created_at)"
        )
        conn.commit()


def record_request(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    init_stats_db(db_path)
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("INSERT INTO requests (platform) VALUES (?)", (platform,))
        conn.commit()


async def record_request_async(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    await asyncio.to_thread(record_request, platform, db_path)


def requests_per_minute(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> int:
    init_stats_db(db_path)
    since = datetime.now(timezone.utc) - timedelta(minutes=1)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)
            FROM requests
            WHERE platform = ? AND datetime(created_at) >= datetime(?)
            """,
            (platform, since.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()
    return int(row[0])


def requests_in_window(
    platform: str,
    *,
    minutes: float = 60.0,
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> int:
    """Скільки fetch-запитів за останні `minutes` хвилин."""
    init_stats_db(db_path)
    since = datetime.now(timezone.utc) - timedelta(minutes=max(0.1, minutes))
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)
            FROM requests
            WHERE platform = ? AND datetime(created_at) >= datetime(?)
            """,
            (platform, since.strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()
    return int(row[0])


def avg_requests_per_minute(
    platform: str,
    *,
    minutes: float = 60.0,
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> float:
    """Середня швидкість запитів/хв за вікно (не «остання хвилина», яка часто 0)."""
    window = max(1.0, float(minutes))
    return requests_in_window(platform, minutes=window, db_path=db_path) / window


# ── Генеричний журнал подій (нове) ───────────────────────────────────────────

def record_event(
    event_type: str,
    platform: str = "",
    detail: str = "",
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> None:
    init_stats_db(db_path)
    with sqlite3.connect(db_path, timeout=30) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute(
            "INSERT INTO events (event_type, platform, detail) VALUES (?, ?, ?)",
            (event_type, platform, detail),
        )
        conn.commit()


async def record_event_async(
    event_type: str,
    platform: str = "",
    detail: str = "",
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> None:
    await asyncio.to_thread(record_event, event_type, platform, detail, db_path)


# ── Зручні обгортки під конкретні події (щоб виклики в коді читались, а не
# розшифровувались) ──────────────────────────────────────────────────────────

def record_item_found(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    record_event(EVENT_ITEM_FOUND, platform=platform, db_path=db_path)


async def record_item_found_async(
    platform: str, db_path: str = DEFAULT_STATS_DB_PATH
) -> None:
    await record_event_async(EVENT_ITEM_FOUND, platform=platform, db_path=db_path)


def record_item_posted(
    platform: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    detail: str = "",
) -> None:
    record_event(EVENT_ITEM_POSTED, platform=platform, detail=detail, db_path=db_path)


async def record_item_posted_async(
    platform: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    detail: str = "",
) -> None:
    await record_event_async(
        EVENT_ITEM_POSTED, platform=platform, detail=detail, db_path=db_path
    )


def record_item_ai_filtered(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    record_item_filtered(platform, "ai", db_path=db_path)


async def record_item_ai_filtered_async(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    await record_item_filtered_async(platform, "ai", db_path=db_path)


def record_item_filtered(
    platform: str,
    reason: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> None:
    """reason: seller | text | photo | ai | age"""
    record_event(EVENT_ITEM_FILTERED, platform=platform, detail=reason, db_path=db_path)
    if reason == "ai":
        record_event(EVENT_ITEM_AI_FILTERED, platform=platform, db_path=db_path)


async def record_item_filtered_async(
    platform: str,
    reason: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
) -> None:
    await record_event_async(
        EVENT_ITEM_FILTERED, platform=platform, detail=reason, db_path=db_path
    )
    if reason == "ai":
        await record_event_async(EVENT_ITEM_AI_FILTERED, platform=platform, db_path=db_path)


def record_snipe_outcome(status: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    """status: 'fired' | 'failed' | 'cancelled' (див. SNIPE_OUTCOMES).
    'won'/'lost' навмисно не приймаються тут — вони не визначаються
    автоматично (див. README), тож рахувати їх звідси було б оманливо."""
    if status not in SNIPE_OUTCOMES:
        raise ValueError(f"Невідомий snipe outcome {status!r}, очікувалось одне з {SNIPE_OUTCOMES}")
    record_event(EVENT_SNIPE_OUTCOME, platform="ebay", detail=status, db_path=db_path)


async def record_snipe_outcome_async(status: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    if status not in SNIPE_OUTCOMES:
        raise ValueError(f"Невідомий snipe outcome {status!r}, очікувалось одне з {SNIPE_OUTCOMES}")
    await record_event_async(EVENT_SNIPE_OUTCOME, platform="ebay", detail=status, db_path=db_path)


def record_error(source: str, detail: str = "", db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    record_event(EVENT_ERROR, platform=source, detail=detail, db_path=db_path)


async def record_error_async(source: str, detail: str = "", db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    await record_event_async(EVENT_ERROR, platform=source, detail=detail, db_path=db_path)


# ── Запити для відображення (напр. в /stats) ─────────────────────────────────

def _since_str(hours: float) -> str:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    return since.strftime("%Y-%m-%d %H:%M:%S")


def counts_per_platform(
    event_type: str,
    since_hours: float = 24.0,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    detail: str | None = None,
) -> dict[str, int]:
    """Скільки подій event_type за останні since_hours, згруповано по platform.

    detail=None — усі; detail="AUCTION" — лише з таким detail.
    """
    init_stats_db(db_path)
    if detail is None:
        sql = """
            SELECT platform, COUNT(*)
            FROM events
            WHERE event_type = ? AND datetime(created_at) >= datetime(?)
            GROUP BY platform
            """
        params: tuple = (event_type, _since_str(since_hours))
    else:
        sql = """
            SELECT platform, COUNT(*)
            FROM events
            WHERE event_type = ? AND detail = ?
              AND datetime(created_at) >= datetime(?)
            GROUP BY platform
            """
        params = (event_type, detail, _since_str(since_hours))
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {platform: int(count) for platform, count in rows}


def snipe_outcome_counts(
    since_hours: float = 24.0, db_path: str = DEFAULT_STATS_DB_PATH
) -> dict[str, int]:
    """{'fired': N, 'failed': N, 'cancelled': N} за останні since_hours —
    завжди повертає всі три ключі, навіть якщо якийсь = 0."""
    init_stats_db(db_path)
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT detail, COUNT(*)
            FROM events
            WHERE event_type = ? AND datetime(created_at) >= datetime(?)
            GROUP BY detail
            """,
            (EVENT_SNIPE_OUTCOME, _since_str(since_hours)),
        ).fetchall()
    counts = {status: 0 for status in SNIPE_OUTCOMES}
    for status, count in rows:
        if status in counts:
            counts[status] = int(count)
    return counts


def error_counts(
    since_hours: float = 24.0, db_path: str = DEFAULT_STATS_DB_PATH
) -> dict[str, int]:
    """{source: count} за останні since_hours."""
    init_stats_db(db_path)
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT platform, COUNT(*)
            FROM events
            WHERE event_type = ? AND datetime(created_at) >= datetime(?)
            GROUP BY platform
            """,
            (EVENT_ERROR, _since_str(since_hours)),
        ).fetchall()
    return {source: int(count) for source, count in rows}


def last_event_at(
    event_type: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    platform: str | None = None,
) -> datetime | None:
    """Час останньої події (UTC-naive, як у SQLite CURRENT_TIMESTAMP) або None."""
    init_stats_db(db_path)
    if platform is None:
        sql = """
            SELECT created_at FROM events
            WHERE event_type = ?
            ORDER BY id DESC LIMIT 1
            """
        params: tuple = (event_type,)
    else:
        sql = """
            SELECT created_at FROM events
            WHERE event_type = ? AND platform = ?
            ORDER BY id DESC LIMIT 1
            """
        params = (event_type, platform)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(sql, params).fetchone()
    if not row or not row[0]:
        return None
    raw = str(row[0])
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def last_item_posted_at(db_path: str = DEFAULT_STATS_DB_PATH) -> datetime | None:
    return last_event_at(EVENT_ITEM_POSTED, db_path)


def _local_midnight_utc_str(tz_name: str = "Europe/Berlin") -> str:
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    now_local = datetime.now(tz)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def counts_since_local_midnight(
    event_type: str,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    tz_name: str = "Europe/Berlin",
    detail: str | None = None,
) -> dict[str, int]:
    """Події з локальної півночі (календарний день)."""
    init_stats_db(db_path)
    start_utc = _local_midnight_utc_str(tz_name)
    if detail is None:
        sql = """
            SELECT platform, COUNT(*)
            FROM events
            WHERE event_type = ? AND datetime(created_at) >= datetime(?)
            GROUP BY platform
            """
        params: tuple = (event_type, start_utc)
    else:
        sql = """
            SELECT platform, COUNT(*)
            FROM events
            WHERE event_type = ? AND detail = ?
              AND datetime(created_at) >= datetime(?)
            GROUP BY platform
            """
        params = (event_type, detail, start_utc)
    with sqlite3.connect(db_path, timeout=30) as conn:
        rows = conn.execute(sql, params).fetchall()
    return {platform: int(count) for platform, count in rows}


def dedupe_counts_since_local_midnight(
    dedupe_db_path: str,
    *,
    tz_name: str = "Europe/Berlin",
    platforms: tuple[str, ...] = ("ebay", "vinted", "kleinanzeigen"),
) -> dict[str, int]:
    """Унікальні item_id у dedupe з локальної півночі — надійніше за events
    під високим RPM (events раніше губились без WAL/busy_timeout)."""
    start_utc = _local_midnight_utc_str(tz_name)
    out = {p: 0 for p in platforms}
    try:
        with sqlite3.connect(dedupe_db_path, timeout=30) as conn:
            rows = conn.execute(
                """
                SELECT platform, COUNT(*)
                FROM posted_items
                WHERE datetime(posted_at) >= datetime(?)
                GROUP BY platform
                """,
                (start_utc,),
            ).fetchall()
    except sqlite3.Error:
        return out
    for platform, count in rows:
        if platform in out:
            out[platform] = int(count)
    return out


def daily_summary(
    platforms: tuple[str, ...] = ("ebay", "vinted", "kleinanzeigen"),
    since_hours: float = 24.0,
    db_path: str = DEFAULT_STATS_DB_PATH,
    *,
    rate_window_minutes: float = 60.0,
    tz_name: str = "Europe/Berlin",
    dedupe_db_path: str | None = None,
    hide_kleinanzeigen: bool = True,
) -> dict:
    """Агрегати для /stats.

    hide_kleinanzeigen=True (дефолт): у відповіді KA завжди 0 і не світиться
    власниці як активна платформа.
    """
    found = counts_per_platform(EVENT_ITEM_FOUND, since_hours, db_path)
    posted = counts_per_platform(EVENT_ITEM_POSTED, since_hours, db_path)
    posted_hour = counts_per_platform(EVENT_ITEM_POSTED, 1.0, db_path)
    posted_today = counts_since_local_midnight(
        EVENT_ITEM_POSTED, db_path, tz_name=tz_name
    )
    ai_filtered = counts_per_platform(EVENT_ITEM_AI_FILTERED, since_hours, db_path)
    filtered_today = counts_since_local_midnight(
        EVENT_ITEM_FILTERED, db_path, tz_name=tz_name
    )
    # legacy AI-only rows without item_filtered
    ai_today = counts_since_local_midnight(
        EVENT_ITEM_AI_FILTERED, db_path, tz_name=tz_name
    )
    auctions = counts_per_platform(
        EVENT_ITEM_POSTED, since_hours, db_path, detail="AUCTION"
    )
    auctions_hour = counts_per_platform(
        EVENT_ITEM_POSTED, 1.0, db_path, detail="AUCTION"
    )
    auctions_today = counts_since_local_midnight(
        EVENT_ITEM_POSTED, db_path, tz_name=tz_name, detail="AUCTION"
    )
    window = max(1.0, float(rate_window_minutes))

    display_platforms = tuple(p for p in platforms if p != "kleinanzeigen")
    if not hide_kleinanzeigen:
        display_platforms = platforms

    def _fill(d: dict[str, int]) -> dict[str, int]:
        filled = {p: int(d.get(p, 0)) for p in platforms}
        if hide_kleinanzeigen:
            filled["kleinanzeigen"] = 0
        return filled

    filtered_merged: dict[str, int] = {}
    for p in platforms:
        if filtered_today.get(p, 0):
            filtered_merged[p] = filtered_today[p]
        else:
            filtered_merged[p] = ai_today.get(p, 0)

    dedupe_today = {p: 0 for p in platforms}
    if dedupe_db_path:
        dedupe_today = dedupe_counts_since_local_midnight(
            dedupe_db_path, tz_name=tz_name, platforms=platforms
        )
    # «Сьогодні» для власників: max(events posted, dedupe) — dedupe не губить
    # записи під навантаженням і включає те, що вже пішло в чат.
    today_best: dict[str, int] = {}
    for p in platforms:
        today_best[p] = max(int(posted_today.get(p, 0)), int(dedupe_today.get(p, 0)))

    result = {
        "requests_per_minute": {
            p: (0 if (hide_kleinanzeigen and p == "kleinanzeigen") else requests_per_minute(p, db_path))
            for p in platforms
        },
        "avg_rpm_hour": {
            p: (
                0.0
                if (hide_kleinanzeigen and p == "kleinanzeigen")
                else avg_requests_per_minute(p, minutes=window, db_path=db_path)
            )
            for p in platforms
        },
        "requests_last_hour": {
            p: (
                0
                if (hide_kleinanzeigen and p == "kleinanzeigen")
                else requests_in_window(p, minutes=window, db_path=db_path)
            )
            for p in platforms
        },
        "items_found": _fill(found),
        "items_posted": _fill(posted),
        "items_posted_hour": _fill(posted_hour),
        "items_posted_today": _fill(posted_today),
        "items_dedupe_today": _fill(dedupe_today),
        "items_today": _fill(today_best),
        "items_ai_filtered": _fill(ai_filtered),
        "items_filtered_today": _fill(filtered_merged),
        "ebay_auctions_posted": int(auctions.get("ebay", 0)),
        "ebay_auctions_hour": int(auctions_hour.get("ebay", 0)),
        "ebay_auctions_today": int(auctions_today.get("ebay", 0)),
        "snipe_outcomes": snipe_outcome_counts(since_hours, db_path),
        "errors": error_counts(since_hours, db_path),
        "rate_window_minutes": window,
        "stats_day_tz": tz_name,
        "display_platforms": display_platforms,
        "hide_kleinanzeigen": hide_kleinanzeigen,
    }
    return result
