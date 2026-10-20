import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from ai_filter import AiFilter


logger = logging.getLogger(__name__)

MISSING_VALUES = (None, "", [], {})

FIELD_STRATEGIES: dict[str, list[str]] = {
    "photo": [
        "photo.full_size_url",
        "photo.url",
        "photos.0.full_size_url",
        "photos.0.url",
    ],
    "description": [
        "description",
    ],
    "price": [
        "price.amount",
        "price",
    ],
    "location": [
        "city",
        "location",
        "country",
    ],
}


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    fail_values: list[Any]
    ok_values: list[Any]
    errors: list[str]


@dataclass(frozen=True)
class PendingExtractor:
    id: str
    field: str
    old_path: str | None
    new_path: str
    verify: VerifyResult
    created_at: float


PENDING_EXTRACTORS: dict[str, PendingExtractor] = {}

# скільки років живе pending-пропозиція в пам'яті, перш ніж вважається
# застарілою і прибирається / перестає блокувати нову пропозицію для того
# самого поля
DEFAULT_PENDING_TTL_SECONDS = 24 * 60 * 60  # 24 год


def purge_expired_pending(ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS) -> list[str]:
    """Видаляє з PENDING_EXTRACTORS записи, старші за ttl_seconds.

    Повертає id видалених пропозицій (для логування)."""
    now = time.time()
    expired = [
        pid
        for pid, pending in PENDING_EXTRACTORS.items()
        if now - pending.created_at >= ttl_seconds
    ]
    for pid in expired:
        PENDING_EXTRACTORS.pop(pid, None)
    return expired


def has_recent_pending(
    field: str, ttl_seconds: float = DEFAULT_PENDING_TTL_SECONDS
) -> PendingExtractor | None:
    """Повертає вже існуючу pending-пропозицію для field, якщо вона не старша
    за ttl_seconds — щоб не плодити дублікати за одну ніч чи між ночами."""
    now = time.time()
    for pending in PENDING_EXTRACTORS.values():
        if pending.field == field and now - pending.created_at < ttl_seconds:
            return pending
    return None


def _is_missing(value: Any) -> bool:
    return value in MISSING_VALUES


def get_path(data: Any, path: str) -> Any:
    current = data
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None
        if current is None:
            return None
    return current


def extract_field(raw: dict, field: str) -> Any:
    for path in FIELD_STRATEGIES.get(field, []):
        value = get_path(raw, path)
        if not _is_missing(value):
            return value
    return None


def _is_valid_field_value(field: str, value: Any) -> bool:
    if _is_missing(value):
        return False
    if field == "price":
        try:
            float(value)
        except (TypeError, ValueError):
            return False
        return True
    if field == "photo":
        return isinstance(value, str) and value.startswith(("http://", "https://"))
    if field in {"description", "location"}:
        return isinstance(value, str) and bool(value.strip())
    return True


def verify_proposed_path(
    field: str,
    path: str,
    fail_samples: list[dict],
    ok_samples: list[dict],
) -> VerifyResult:
    errors: list[str] = []
    fail_values = [get_path(sample, path) for sample in fail_samples]
    ok_values = [get_path(sample, path) for sample in ok_samples]

    if fail_samples and not any(not _is_missing(value) for value in fail_values):
        errors.append("new path returns no value on failed samples")

    invalid_ok = [
        value for value in ok_values if not _is_valid_field_value(field, value)
    ]
    if ok_samples and invalid_ok:
        errors.append("new path has invalid field type on ok samples")

    invalid_fail = [
        value
        for value in fail_values
        if not _is_missing(value) and not _is_valid_field_value(field, value)
    ]
    if invalid_fail:
        errors.append("new path has invalid field type on failed samples")

    return VerifyResult(
        ok=not errors,
        fail_values=fail_values,
        ok_values=ok_values,
        errors=errors,
    )


def _compact_sample(sample: dict) -> dict:
    keys = (
        "id",
        "title",
        "url",
        "photo",
        "photos",
        "price",
        "description",
        "city",
        "country",
        "location",
    )
    return {key: sample[key] for key in keys if key in sample}


def _extract_message_text(data: dict) -> str:
    return data["choices"][0]["message"]["content"].strip()


def _parse_path_response(raw_text: str) -> str | None:
    raw_text = raw_text.strip()
    if raw_text.startswith("```"):
        raw_text = raw_text.strip("`").strip()
        if raw_text.startswith("json"):
            raw_text = raw_text[4:].strip()
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return raw_text.splitlines()[0].strip() or None
    if isinstance(parsed, dict):
        path = parsed.get("path")
        return path.strip() if isinstance(path, str) and path.strip() else None
    return None


async def diagnose_field(
    field: str,
    fail_samples: list[dict],
    ok_samples: list[dict],
    ai_client: AiFilter,
) -> str | None:
    if not ai_client.api_key:
        logger.info("Skipping extractor diagnosis for %s: no OmniRouter key", field)
        return None

    prompt = {
        "field": field,
        "current_paths": FIELD_STRATEGIES.get(field, []),
        "failed_samples": [_compact_sample(sample) for sample in fail_samples[:5]],
        "ok_samples": [_compact_sample(sample) for sample in ok_samples[:5]],
        "instruction": (
            "Return only JSON like {\"path\":\"a.b.0.c\"}. The path must point "
            "to the requested field in Vinted catalog item JSON."
        ),
    }
    data = await ai_client.chat_completion(
        messages=[
            {
                "role": "system",
                "content": "You repair JSON extraction paths. Return only JSON.",
            },
            {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
        ],
        max_tokens=80,
        temperature=0,
    )
    if data is None:
        logger.info(
            "Skipping extractor diagnosis for %s: all AI models unavailable", field
        )
        return None
    return _parse_path_response(_extract_message_text(data))


def create_pending_extractor(
    field: str,
    new_path: str,
    verify: VerifyResult,
) -> PendingExtractor:
    purge_expired_pending()
    pending = PendingExtractor(
        id=uuid.uuid4().hex[:8],
        field=field,
        old_path=FIELD_STRATEGIES.get(field, [None])[0],
        new_path=new_path,
        verify=verify,
        created_at=time.time(),
    )
    PENDING_EXTRACTORS[pending.id] = pending
    return pending


def approve_pending_extractor(pending_id: str) -> PendingExtractor | None:
    pending = PENDING_EXTRACTORS.pop(pending_id, None)
    if pending is None:
        return None
    paths = FIELD_STRATEGIES.setdefault(pending.field, [])
    if pending.new_path in paths:
        paths.remove(pending.new_path)
    paths.insert(0, pending.new_path)
    return pending
