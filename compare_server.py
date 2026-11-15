"""Порівнює файли репо на Mac із файлами на сервері за SHA-256. Лише читання, нічого не міняє.

  cd ~/Developer/marketplace-telegram-watcher
  python3 compare_server.py                 # показує лише відмінності
  python3 compare_server.py --all           # усі файли
  python3 compare_server.py file1.py file2.py

Позначки:  =  однаковий   ≈  лише кінці рядків (CRLF/LF)   ≠  відрізняється   -  немає на сервері
Також повідомляє про службові файли macOS (._*) на сервері.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

DEFAULT_HOST = "administrator@139.28.36.57"
DEFAULT_REMOTE_DIR = "C:\\apps\\VintedParsWinDoc"


def digests(data: bytes) -> tuple[str, str]:
    return (
        hashlib.sha256(data).hexdigest(),
        hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest(),
    )


def local_files(root: Path) -> list[str]:
    """Робочі файли: *.py у корені й у checkout/ (без тестів, службових ._ і кешу)."""
    names = [p.name for p in sorted(root.glob("*.py")) if not p.name.startswith("._")]
    names += [f"checkout/{p.name}" for p in sorted((root / "checkout").glob("*.py"))] if (root / "checkout").is_dir() else []
    return names


def remote_script(paths: list[str]) -> str:
    return f'''import hashlib, json
from pathlib import Path
paths = {paths!r}
out = {{}}
for name in paths:
    p = Path(name)
    if p.is_file():
        data = p.read_bytes()
        out[name] = [hashlib.sha256(data).hexdigest(), hashlib.sha256(data.replace(b"\\r\\n", b"\\n")).hexdigest()]
    else:
        out[name] = None
junk = sorted(x.name for x in Path(".").glob("._*"))
print(json.dumps({{"files": out, "junk": junk}}))
'''


def classify(local: tuple[str, str], remote: list[str] | None) -> str:
    if remote is None:
        return "-"
    if remote[0] == local[0]:
        return "="
    if remote[1] == local[1]:
        return "≈"
    return "≠"


def main(argv: list[str] | None = None, out=print, root: Path | None = None) -> int:
    ap = argparse.ArgumentParser(description="Порівняння репо із сервером")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    ap.add_argument("--ssh", default="ssh")
    args = ap.parse_args(argv)

    root = root or Path.cwd()
    names = args.files or local_files(root)
    local = {}
    for n in names:
        p = root / n
        if not p.is_file():
            out(f"Немає локального файлу: {n}")
            return 2
        local[n] = digests(p.read_bytes())

    proc = subprocess.run(
        [args.ssh, args.host, f"cd /d {args.remote_dir} && python -"],
        input=remote_script(list(local)), capture_output=True, text=True, timeout=120,
    )
    try:
        reply = json.loads((proc.stdout.strip().splitlines() or [""])[-1])
    except ValueError:
        out("Не вдалось отримати відповідь сервера (ssh чи python).")
        return 1
    if proc.returncode != 0:
        out("Сервер повернув помилку.")
        return 1

    counts = {"=": 0, "≈": 0, "≠": 0, "-": 0}
    for n in local:
        mark = classify(local[n], reply["files"].get(n))
        counts[mark] += 1
        if args.all or mark != "=":
            note = {"-": " (немає на сервері)", "≈": " (лише кінці рядків)", "≠": "", "=": ""}[mark]
            out(f"{mark}  {n}{note}")
    out(f"Разом: однакових {counts['=']}, лише кінці рядків {counts['≈']}, відрізняється {counts['≠']}, "
        f"немає на сервері {counts['-']}.")
    junk = reply.get("junk") or []
    if junk:
        out(f"На сервері є службові файли macOS (._*): {len(junk)}. Видалити: "
            f"del {args.remote_dir}\\._*.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
