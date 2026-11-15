"""Безпечно додає/змінює змінні в .env, не чіпаючи решту байтів (коментарі, кодування, CRLF).

  python set_env_vars.py CHECKOUT_MODE=local_playwright VINTED_PAY_ON_CONFIRM=0
  python set_env_vars.py --file .env --dry-run KEY=VALUE

Перед змінами робиться копія .env.bak-<час>. Значення секретів на екран не друкуються.
Запускати в теці проєкту (там, де .env). Блокнот для .env краще не використовувати:
він може перекодувати файл.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_SECRET_RE = re.compile(r"SECRET|TOKEN|PASSWORD|KEY", re.I)


def _format_value(value: str) -> str:
    if "\n" in value or "\r" in value or '"' in value:
        raise ValueError("значення не може містити перенесення рядка чи лапки")
    if value != value.strip() or " " in value or "#" in value or "'" in value:
        return f'"{value}"'
    return value


def _line_matches(line: bytes, kb: bytes) -> bool:
    stripped = line.lstrip()
    if stripped.startswith(b"#"):
        return False
    if stripped.startswith(b"export "):
        stripped = stripped[len(b"export "):].lstrip()
    return stripped.startswith(kb) and stripped[len(kb):].lstrip().startswith(b"=")


def current_value(data: bytes, key: str) -> str | None:
    kb = key.encode()
    found = None
    for line in data.replace(b"\r\n", b"\n").split(b"\n"):
        if _line_matches(line, kb):
            raw = line.split(b"=", 1)[1].decode("utf-8", errors="replace").strip()
            if raw[:1] in "\"'" and raw:
                end = raw.find(raw[0], 1)
                raw = raw[1:end] if end != -1 else raw[1:]
            else:
                m = re.search(r"\s#", raw)
                raw = raw[: m.start()] if m else raw
            found = raw.strip()
    return found


def set_var(data: bytes, key: str, value: str) -> bytes:
    nl = b"\r\n" if b"\r\n" in data else b"\n"
    lines = data.split(nl)
    kb = key.encode()
    new = kb + b"=" + _format_value(value).encode()
    found = False
    for i, line in enumerate(lines):
        if _line_matches(line, kb):
            stripped = line.lstrip()
            indent = line[: len(line) - len(stripped)]
            export = b"export " if stripped.startswith(b"export ") else b""
            lines[i] = indent + export + new
            found = True
    if not found:
        if lines and lines[-1] == b"":
            lines.insert(len(lines) - 1, new)
        else:
            lines.append(new)
    return nl.join(lines)


def shown(key: str, value: str | None) -> str:
    if value is None:
        return "(не було)"
    return "***" if _SECRET_RE.search(key) else value


def main(argv: list[str] | None = None, out=print) -> int:
    ap = argparse.ArgumentParser(description="Зміна змінних у .env")
    ap.add_argument("pairs", nargs="+", help="KEY=VALUE")
    ap.add_argument("--file", default=".env")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    pairs: list[tuple[str, str]] = []
    for item in args.pairs:
        key, sep, value = item.partition("=")
        if not sep or not _KEY_RE.fullmatch(key):
            out(f"Некоректний аргумент (очікую KEY=VALUE, KEY великими літерами): {key[:40]}")
            return 2
        try:
            _format_value(value)
        except ValueError as exc:
            out(f"{key}: {exc}")
            return 2
        pairs.append((key, value))

    path = Path(args.file)
    if not path.exists():
        out(f"Файл {path.resolve()} не знайдено. Запустіть із теки проєкту.")
        return 2
    original = path.read_bytes()
    data = original
    changed = False
    for key, value in pairs:
        before = current_value(data, key)
        if before == value:
            out(f"{key}: без змін ({shown(key, value)})")
            continue
        data = set_var(data, key, value)
        changed = True
        out(f"{key}: {shown(key, before)} → {shown(key, value)}")
    if not changed:
        out("Нічого міняти не треба.")
        return 0
    if args.dry_run:
        out("--dry-run: файл не змінено.")
        return 0
    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    backup.write_bytes(original)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    out(f"Збережено. Копія: {backup.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
