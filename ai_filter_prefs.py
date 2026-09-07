import sqlite3

DEFAULT_DB_PATH = "data/ai_filter_prefs.db"


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_filter_prefs (
                owner_chat_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL
            )
            """
        )
        conn.commit()


def is_enabled(owner_chat_id: int, db_path: str = DEFAULT_DB_PATH) -> bool:
    """За замовчуванням (поки немає явного запису) — УВІМКНЕНО. Юзер сам
    вимикає собі через /ai_filter off; відсутність запису означає
    'ще не чіпав перемикач', а не 'вимкнено'."""
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT enabled FROM ai_filter_prefs WHERE owner_chat_id = ?",
            (owner_chat_id,),
        ).fetchone()
    if row is None:
        return True
    return bool(row[0])


def set_enabled(owner_chat_id: int, enabled: bool, db_path: str = DEFAULT_DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO ai_filter_prefs (owner_chat_id, enabled)
            VALUES (?, ?)
            ON CONFLICT(owner_chat_id) DO UPDATE SET enabled = excluded.enabled
            """,
            (owner_chat_id, int(enabled)),
        )
        conn.commit()
