"""Per-user Vinted checkout prefs (адреса / доставка / картка last4).

PII шифрується Fernet через ACCOUNTS_ENCRYPTION_KEY.
Ключ рядка: (chat_id, domain) — як регіон FR/DE у Connect.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet

DEFAULT_DB_PATH = "data/checkout_prefs.db"

DELIVERY_HOME = "home"
DELIVERY_PICKUP = "pickup"
DELIVERY_METHODS = frozenset({DELIVERY_HOME, DELIVERY_PICKUP})

_FIELD_KEYS = (
    "recipient_name",
    "address_line",
    "postal_code",
    "city",
    "phone",
    "payment_last4",
    "delivery_method",
    "carrier_hint",
    "pickup_point_id",
    "pickup_point_hint",
)


@dataclass(frozen=True)
class CheckoutPrefs:
    chat_id: int
    domain: str
    recipient_name: str = ""
    address_line: str = ""
    postal_code: str = ""
    city: str = ""
    phone: str = ""
    payment_last4: str = ""
    delivery_method: str = ""
    carrier_hint: str = ""
    pickup_point_id: str = ""
    pickup_point_hint: str = ""
    updated_at: float = 0.0

    def is_empty(self) -> bool:
        return not any(
            (
                self.recipient_name.strip(),
                self.address_line.strip(),
                self.postal_code.strip(),
                self.city.strip(),
                self.phone.strip(),
                self.payment_last4.strip(),
                self.delivery_method.strip(),
                self.carrier_hint.strip(),
                self.pickup_point_id.strip(),
                self.pickup_point_hint.strip(),
            )
        )

    def has_shipping(self) -> bool:
        return bool(
            self.recipient_name.strip()
            and self.address_line.strip()
            and self.postal_code.strip()
            and self.city.strip()
        )

    def has_payment(self) -> bool:
        return bool(self.payment_last4.strip()) and self.payment_last4.strip().isdigit()


def _fernet(encryption_key: str) -> Fernet:
    if not encryption_key:
        raise ValueError(
            "ACCOUNTS_ENCRYPTION_KEY не заданий — без нього не зберігаємо checkout prefs."
        )
    return Fernet(encryption_key.encode())


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS checkout_prefs (
                chat_id INTEGER NOT NULL,
                domain TEXT NOT NULL,
                blob_enc TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (chat_id, domain)
            )
            """
        )
        conn.commit()


def _normalize_domain(domain: str) -> str:
    return (domain or "").strip().lower()


def _normalize_last4(raw: str) -> str:
    digits = "".join(c for c in (raw or "") if c.isdigit())
    return digits[-4:] if len(digits) >= 4 else digits


def _normalize_delivery(raw: str) -> str:
    v = (raw or "").strip().lower()
    if not v:
        return ""
    if v in DELIVERY_METHODS:
        return v
    if v in {"pickup point", "point", "relais", "locker"}:
        return DELIVERY_PICKUP
    return DELIVERY_HOME


def _payload_from_prefs(prefs: CheckoutPrefs) -> dict:
    return {k: getattr(prefs, k) for k in _FIELD_KEYS}


def _prefs_from_payload(
    chat_id: int, domain: str, payload: dict, updated_at: float
) -> CheckoutPrefs:
    data = {k: str(payload.get(k) or "") for k in _FIELD_KEYS}
    data["payment_last4"] = _normalize_last4(data["payment_last4"])
    data["delivery_method"] = _normalize_delivery(data["delivery_method"])
    return CheckoutPrefs(
        chat_id=chat_id,
        domain=domain,
        updated_at=updated_at,
        **data,
    )


def get_prefs(
    chat_id: int,
    domain: str,
    encryption_key: str,
    db_path: str = DEFAULT_DB_PATH,
) -> CheckoutPrefs | None:
    init_db(db_path)
    domain = _normalize_domain(domain)
    if not domain:
        return None
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT blob_enc, updated_at FROM checkout_prefs "
            "WHERE chat_id = ? AND domain = ?",
            (chat_id, domain),
        ).fetchone()
    if row is None:
        return None
    blob_enc, updated_at = row
    try:
        plaintext = _fernet(encryption_key).decrypt(blob_enc.encode()).decode()
        payload = json.loads(plaintext)
    except Exception:
        return None
    return _prefs_from_payload(chat_id, domain, payload, float(updated_at or 0))


def upsert_prefs(
    chat_id: int,
    domain: str,
    encryption_key: str,
    *,
    recipient_name: str | None = None,
    address_line: str | None = None,
    postal_code: str | None = None,
    city: str | None = None,
    phone: str | None = None,
    payment_last4: str | None = None,
    delivery_method: str | None = None,
    carrier_hint: str | None = None,
    pickup_point_id: str | None = None,
    pickup_point_hint: str | None = None,
    db_path: str = DEFAULT_DB_PATH,
) -> CheckoutPrefs:
    """Часткове оновлення: None = лишити попереднє (або порожнє)."""
    init_db(db_path)
    domain = _normalize_domain(domain)
    if not domain:
        raise ValueError("domain обов'язковий")

    current = get_prefs(chat_id, domain, encryption_key, db_path) or CheckoutPrefs(
        chat_id=chat_id, domain=domain
    )
    merged = {
        "recipient_name": current.recipient_name,
        "address_line": current.address_line,
        "postal_code": current.postal_code,
        "city": current.city,
        "phone": current.phone,
        "payment_last4": current.payment_last4,
        "delivery_method": current.delivery_method,
        "carrier_hint": current.carrier_hint,
        "pickup_point_id": current.pickup_point_id,
        "pickup_point_hint": current.pickup_point_hint,
    }
    updates = {
        "recipient_name": recipient_name,
        "address_line": address_line,
        "postal_code": postal_code,
        "city": city,
        "phone": phone,
        "payment_last4": payment_last4,
        "delivery_method": delivery_method,
        "carrier_hint": carrier_hint,
        "pickup_point_id": pickup_point_id,
        "pickup_point_hint": pickup_point_hint,
    }
    for key, value in updates.items():
        if value is None:
            continue
        if key == "payment_last4":
            merged[key] = _normalize_last4(value)
        elif key == "delivery_method":
            merged[key] = _normalize_delivery(value)
        else:
            merged[key] = str(value).strip()

    now = time.time()
    prefs = CheckoutPrefs(chat_id=chat_id, domain=domain, updated_at=now, **merged)
    blob = json.dumps(_payload_from_prefs(prefs), ensure_ascii=False)
    blob_enc = _fernet(encryption_key).encrypt(blob.encode()).decode()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO checkout_prefs (chat_id, domain, blob_enc, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, domain) DO UPDATE SET
                blob_enc = excluded.blob_enc,
                updated_at = excluded.updated_at
            """,
            (chat_id, domain, blob_enc, now),
        )
        conn.commit()
    return prefs


def clear_prefs(
    chat_id: int,
    domain: str,
    db_path: str = DEFAULT_DB_PATH,
) -> None:
    init_db(db_path)
    domain = _normalize_domain(domain)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "DELETE FROM checkout_prefs WHERE chat_id = ? AND domain = ?",
            (chat_id, domain),
        )
        conn.commit()


def list_domains(chat_id: int, db_path: str = DEFAULT_DB_PATH) -> list[str]:
    init_db(db_path)
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT domain FROM checkout_prefs WHERE chat_id = ? ORDER BY domain",
            (chat_id,),
        ).fetchall()
    return [r[0] for r in rows]


def format_summary(prefs: CheckoutPrefs | None, *, html: bool = False) -> str:
    """Короткий текст для DM / меню."""
    if prefs is None or prefs.is_empty():
        return "полів ще немає — натисніть регіон, щоб підтягнути з Vinted"

    delivery = (
        "Pickup point"
        if prefs.delivery_method == DELIVERY_PICKUP
        else "Home delivery"
        if prefs.delivery_method == DELIVERY_HOME
        else "—"
    )
    last4 = f"****{prefs.payment_last4}" if prefs.payment_last4 else "—"
    city_line = " ".join(
        p for p in (prefs.postal_code.strip(), prefs.city.strip()) if p
    ) or "—"
    lines = [
        f"Регіон: {prefs.domain.upper()}",
        f"Отримувач: {prefs.recipient_name.strip() or '—'}",
        f"Адреса: {prefs.address_line.strip() or '—'}",
        f"Місто: {city_line}",
        f"Доставка: {delivery}",
        f"Картка: {last4}",
        f"Телефон: {prefs.phone.strip() or '—'}",
    ]
    if prefs.delivery_method == DELIVERY_PICKUP:
        point = " · ".join(
            p for p in (prefs.pickup_point_id.strip(), prefs.pickup_point_hint.strip()) if p
        )
        lines.append(f"Пункт: {point or '—'}")
    if prefs.carrier_hint.strip():
        lines.append(f"Перевізник: {prefs.carrier_hint.strip()}")
    return "\n".join(lines)


def completeness_flags(prefs: CheckoutPrefs | None) -> dict[str, bool]:
    """Порожнє поле = ОК на checkout з Vinted-акаунта (✅).

    Обов'язково лише вибір home/pickup. Пункт/адреса/картка — опційні
    оверрайди; якщо вже збережені в акаунті, у боті вводити не треба.
    """
    if prefs is None:
        return {
            "address": True,
            "phone": True,
            "card": True,
            "delivery": False,
        }
    return {
        "address": True,
        "phone": True,
        "card": True,
        "delivery": prefs.delivery_method in DELIVERY_METHODS,
    }


def field_display_value(prefs: CheckoutPrefs | None, field: str) -> str:
    """Поточне значення поля для підказки в wizard."""
    if prefs is None:
        return "—"
    raw = str(getattr(prefs, field, "") or "").strip()
    if field == "payment_last4" and raw:
        return f"****{raw}"
    if raw:
        return raw
    return "—"
