import sqlite3

DEFAULT_DB_PATH = "group_topics.db"

TOPIC_KEYS = ("vinted", "ebay", "kleinanzeigen", "ai_rejected")


def _connect(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS group_topics (
                owner_chat_id INTEGER NOT NULL,
                topic_key TEXT NOT NULL,
                group_chat_id INTEGER NOT NULL,
                message_thread_id INTEGER NOT NULL,
                PRIMARY KEY (owner_chat_id, topic_key)
            )
            """
        )
        conn.commit()


def set_topic(
    owner_chat_id: int,
    topic_key: str,
    group_chat_id: int,
    message_thread_id: int,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO group_topics (owner_chat_id, topic_key, group_chat_id, message_thread_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(owner_chat_id, topic_key) DO UPDATE SET
                group_chat_id = excluded.group_chat_id,
                message_thread_id = excluded.message_thread_id
            """,
            (owner_chat_id, topic_key, group_chat_id, message_thread_id),
        )
        conn.commit()


def get_destination(
    owner_chat_id: int, topic_key: str, db_path: str = DEFAULT_DB_PATH
) -> tuple[int, int] | None:
    """Повертає (group_chat_id, message_thread_id), якщо для цього owner
    налаштована група/тема; None — якщо ще нема (тоді пост іде в приватку,
    як і зараз, без жодних змін поведінки)."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT group_chat_id, message_thread_id FROM group_topics WHERE owner_chat_id = ? AND topic_key = ?",
            (owner_chat_id, topic_key),
        ).fetchone()
    if row is None:
        return None
    return int(row["group_chat_id"]), int(row["message_thread_id"])


def list_topics(owner_chat_id: int, db_path: str = DEFAULT_DB_PATH) -> dict[str, tuple[int, int]]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT topic_key, group_chat_id, message_thread_id FROM group_topics WHERE owner_chat_id = ?",
            (owner_chat_id,),
        ).fetchall()
    return {row["topic_key"]: (int(row["group_chat_id"]), int(row["message_thread_id"])) for row in rows}