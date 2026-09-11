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
        # Персональні винятки по тегах, поверх глобального перемикача вище.
        # Відсутність рядка = "фільтр на цьому тегу працює як завжди"
        # (успадковує глобальний стан), рядок з enabled=0 = "для цього тегу
        # AI-фільтр вимкнено конкретно юзером", незалежно від решти його тегів.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_filter_tag_prefs (
                owner_chat_id INTEGER NOT NULL,
                tag TEXT NOT NULL,
                enabled INTEGER NOT NULL,
                PRIMARY KEY (owner_chat_id, tag)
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


# ── Персональні винятки AI-фільтра по тегах (поверх /ai_filter вище) ────────

def is_tag_enabled(owner_chat_id: int, tag: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    """Чи діє AI-фільтр релевантності саме на цьому тегу цього юзера.

    Глобальний перемикач (/ai_filter, is_enabled вище) має пріоритет: якщо
    він вимкнений — фільтр вимкнений для ВСІХ тегів, незалежно від їхнього
    власного стану. Якщо глобально увімкнено — дивимось окремий рядок для
    (owner_chat_id, tag): відсутність рядка означає "як завжди" (увімкнено),
    рядок enabled=0 — юзер явно вимкнув фільтр саме для цього тегу.
    """
    if not is_enabled(owner_chat_id, db_path):
        return False
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT enabled FROM ai_filter_tag_prefs WHERE owner_chat_id = ? AND tag = ?",
            (owner_chat_id, tag),
        ).fetchone()
    if row is None:
        return True
    return bool(row[0])


def set_tag_enabled(
    owner_chat_id: int, tag: str, enabled: bool, db_path: str = DEFAULT_DB_PATH
) -> None:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO ai_filter_tag_prefs (owner_chat_id, tag, enabled)
            VALUES (?, ?, ?)
            ON CONFLICT(owner_chat_id, tag) DO UPDATE SET enabled = excluded.enabled
            """,
            (owner_chat_id, tag, int(enabled)),
        )
        conn.commit()


def clear_tag_overrides(owner_chat_id: int, db_path: str = DEFAULT_DB_PATH) -> None:
    """Прибирає всі персональні винятки по тегах цього юзера — викликається
    кнопкою "на все одразу", після якої стан визначає лише глобальний
    /ai_filter (set_enabled), а не залишки старих тег-виключень."""
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM ai_filter_tag_prefs WHERE owner_chat_id = ?", (owner_chat_id,)
        )
        conn.commit()
