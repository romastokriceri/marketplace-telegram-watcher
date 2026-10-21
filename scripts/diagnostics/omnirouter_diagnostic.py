"""Server-side OmniRouter configuration and live model check (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


_PROJECT_ROOT_OVERRIDE = os.getenv("OMNIROUTER_DIAGNOSTIC_ROOT", "").strip()
PROJECT_ROOT = (
    Path(_PROJECT_ROOT_OVERRIDE)
    if _PROJECT_ROOT_OVERRIDE
    else Path(__file__).resolve().parents[2]
)
DEFAULT_BASE_URL = "https://omnirouter.li/v1"
DEFAULT_MODELS = (
    "gemini/gemini-3.1-flash-lite",
    "openrouter/google/gemini-3.1-flash-lite",
)


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if name and name not in os.environ:
            os.environ[name] = value


def _http_json(url: str, api_key: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=headers, method="GET" if data is None else "POST")
    try:
        with urlopen(request, timeout=15) as response:
            body = response.read(1_000_000).decode("utf-8", errors="replace")
            return response.status, json.loads(body or "{}")
    except HTTPError as exc:
        # Never print response bodies: gateways can echo request metadata.
        try:
            body = exc.read(64_000).decode("utf-8", errors="replace")
            parsed = json.loads(body)
            error = parsed.get("error", {})
            message = error.get("message", "") if isinstance(error, dict) else ""
        except (OSError, ValueError, AttributeError):
            message = ""
        if api_key:
            message = message.replace(api_key, "[redacted]")
        return exc.code, {"_safe_error": str(message)[:240]}


def _print_http_problem(status: int, body: dict) -> None:
    message = body.get("_safe_error", "")
    hint = {
        401: "Ключ OmniRouter відсутній, неправильний або відкликаний.",
        402: "У OmniRouter немає доступного балансу/кредиту для цього запиту.",
        403: "Ключ або модель не має дозволу; перевірте доступ у панелі OmniRouter.",
        404: "Endpoint або model ID не знайдено; звірте версію API та каталог моделей.",
        429: "Ліміт запитів OmniRouter/upstream вичерпано.",
        503: "OmniRouter або upstream-провайдер тимчасово недоступний.",
    }.get(status, "Перевірте конфігурацію й відповідь OmniRouter.")
    print(f"  HTTP {status}: {hint}")
    if message:
        print(f"  Деталь API: {message}")


def main() -> int:
    # Windows SSH sessions often use cp1252, which cannot encode the Ukrainian
    # diagnostics below. Keep remote runs readable instead of crashing early.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List every model returned by OmniRouter without making paid chat requests.",
    )
    parser.add_argument(
        "--base-url",
        help="Override AI_BASE_URL for this diagnostic run (HTTP is allowed only on loopback).",
    )
    parser.add_argument(
        "--probe-configured",
        action="store_true",
        help="Try configured models even if GET /models fails (chat requests may incur cost).",
    )
    parser.add_argument(
        "--search",
        action="append",
        default=[],
        help="With --list-models, show IDs containing this text (repeatable).",
    )
    args = parser.parse_args()
    if args.list_models and args.probe_configured:
        parser.error("--list-models cannot be combined with --probe-configured")
    env_path = PROJECT_ROOT / ".env"
    print("OmniRouter diagnostic — marketplace-telegram-watcher")
    print(f"Project: {PROJECT_ROOT}")
    print(f".env: {'знайдено' if env_path.is_file() else 'не знайдено'}")
    _load_env_file(env_path)

    enabled = os.getenv("AI_FILTER_ENABLED", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }
    api_key = (os.getenv("AI_API_KEY", "").strip()
               or os.getenv("OMNIROUTER_API_KEY", "").strip())
    base_url = (os.getenv("AI_BASE_URL", "").strip()
                or os.getenv("OMNIROUTER_BASE_URL", DEFAULT_BASE_URL).strip()).rstrip("/")
    if args.base_url:
        base_url = args.base_url.strip().rstrip("/")
    ai_model = os.getenv("AI_MODEL", "auto").strip() or "auto"
    model_text = (os.getenv("AI_MODELS", "").strip()
                  or os.getenv("OMNIROUTER_MODELS", "").strip())
    configured_models = tuple(m.strip() for m in model_text.split(",") if m.strip())
    if configured_models:
        models = configured_models
    elif ai_model.lower() == "auto":
        models = DEFAULT_MODELS
    else:
        models = (ai_model,)
    old_openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    errors = 0

    print(f"AI_FILTER_ENABLED: {'увімкнено' if enabled else 'ВИМКНЕНО'}")
    if not enabled:
        print("  Що зробити: встановити AI_FILTER_ENABLED=1 у .env і перезапустити бота.")
        errors += 1
    print(f"AI_API_KEY: {'задано' if api_key else 'ВІДСУТНІЙ'} (значення приховане)")
    if not api_key:
        print("  Що зробити: додати AI_API_KEY з панелі OmniRouter у .env.")
        errors += 1
    if old_openrouter_key and not api_key:
        print("  Знайдений лише OPENROUTER_API_KEY; цей ключ не використовується для OmniRouter.")
    parsed_base = urlparse(base_url)
    loopback_http = parsed_base.scheme == "http" and parsed_base.hostname in {
        "localhost", "127.0.0.1", "::1"
    }
    base_ok = (
        parsed_base.scheme == "https" and bool(parsed_base.netloc)
        or loopback_http
    ) and not parsed_base.username
    transport = (
        "HTTP loopback"
        if loopback_http
        else f"{parsed_base.scheme.upper()} {'OK' if base_ok else 'ПОМИЛКА'}"
    )
    print(f"Gateway: {parsed_base.hostname or '[невалідний URL]'}; {transport}")
    if not base_ok:
        print("  Що зробити: AI_BASE_URL має бути HTTPS URL або локальний HTTP endpoint (127.0.0.1/localhost).")
        errors += 1
    print(f"AI_MODEL: {ai_model}; моделі для перевірки: {', '.join(models)}")
    if not api_key or not base_ok:
        print(f"\nПІДСУМОК: знайдено проблем: {errors}; мережеву перевірку не виконано.")
        return 1

    models_url = f"{base_url}/models"
    print("\n1) Перевірка ключа та каталогу GET /models")
    try:
        status, result = _http_json(models_url, api_key)
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        print(f"  НЕВДАЛОСЯ З'ЄДНАТИСЯ: {type(exc).__name__}: {exc}")
        print("  Перевірте DNS, вихідний HTTPS/443, URL шлюзу та доступність OmniRouter.")
        return 1
    if status != 200:
        _print_http_problem(status, result)
        errors += 1
        if not args.probe_configured:
            print(f"\nПІДСУМОК: gateway відхилив перевірку (HTTP {status}).")
            return 1
        print("  Продовжую перевірку налаштованих моделей за --probe-configured.")
        available: set[str] = set()
    else:
        data = result.get("data", [])
        if not isinstance(data, list) or not data:
            print("  ПОМИЛКА: API відповів 200, але не повернув список моделей у data[].")
            print("  Перевірте сумісність відповіді OmniRouter та доступ API key до каталогу.")
            return 1
        available = {
            item.get("id")
            for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        print(f"  OK: ключ прийнятий; API повернув {len(available)} model ID.")
        print("  Доступні моделі:")
        shown = sorted(
            (
                model_id for model_id in available
                if not args.search
                or any(term.casefold() in model_id.casefold() for term in args.search)
            ),
            key=str.casefold,
        )
        for model_id in shown:
            print(f"    {model_id}")
        if args.search:
            print(f"  Показано {len(shown)} ID за фільтром; повний каталог: {len(available)}.")
        if args.list_models:
            print("\nРежим --list-models: live chat-запити не виконувалися.")
            return 0
    print("\nДалі буде по одному короткому запиту для налаштованих моделей (можлива оплата).")

    for model in models:
        if available and model not in available:
            print(f"  МОДЕЛЬ {model}: НЕМАЄ у відповіді /models — перевірте точний ID/доступ.")
            errors += 1
            if not args.probe_configured:
                continue
            print("  Пробую ID попри відсутність у каталозі через --probe-configured.")
        print(f"\n2) Короткий live chat-completion: {model}")
        started = time.monotonic()
        try:
            status, response = _http_json(
                f"{base_url}/chat/completions",
                api_key,
                {
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with OK."}],
                    "max_tokens": 4,
                    "temperature": 0,
                },
            )
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"  МЕРЕЖЕВА ПОМИЛКА: {type(exc).__name__}: {exc}")
            errors += 1
            continue
        elapsed = time.monotonic() - started
        if status != 200:
            _print_http_problem(status, response)
            errors += 1
            continue
        choices = response.get("choices")
        valid_shape = isinstance(choices, list) and bool(choices) and isinstance(choices[0], dict)
        if not valid_shape:
            print("  НЕКОРЕКТНА ВІДПОВІДЬ: немає choices[0]; перевірте сумісність формату.")
            errors += 1
            continue
        usage = response.get("usage", {})
        total = usage.get("total_tokens") if isinstance(usage, dict) else None
        print(f"  OK: HTTP 200, відповідь у форматі chat/completions, {elapsed:.1f}s, tokens={total or 'n/a'}.")

    print(f"\nПІДСУМОК: {'OK — OmniRouter доступний' if errors == 0 else f'проблем: {errors}'}.")
    if errors == 0:
        print("Перевірка зробила короткий платний запит для кожної моделі зі списку.")
        print("Для застосування змін перезапустіть бота після редагування .env.")
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
