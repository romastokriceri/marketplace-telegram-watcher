import sqlite3
import asyncio
from datetime import datetime, timedelta, timezone


DEFAULT_STATS_DB_PATH = "stats.db"


def init_stats_db(db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def record_request(platform: str, db_path: str = DEFAULT_STATS_DB_PATH) -> None:
    init_stats_db(db_path)
    with sqlite3.connect(db_path) as conn:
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
