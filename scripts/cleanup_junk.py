"""Безпечна чистка сміття в репо (Windows/Mac).

За замовчуванням лише ПОКАЗУЄ, що вважає сміттям. Нічого не видаляє:
з --yes переносить файли в теку _junk_quarantine/<час>/ зі збереженням шляхів,
звідти їх можна повернути вручну або видалити самому.

  python scripts/cleanup_junk.py                 # перегляд
  python scripts/cleanup_junk.py --yes           # перенести в карантин
  python scripts/cleanup_junk.py --yes --env-backups   # разом із .env.bak-*

Запускати з кореня репо. Python-файли зі списку NAMED пропускаються, якщо їх
імпортує інший .py (тоді це не сміття).
"""
import argparse
import fnmatch
import re
import shutil
import sys
import time
from pathlib import Path

ROOT = Path.cwd()
SKIP_DIRS = {".git", "node_modules", "__pycache__", "data", "venv", ".venv", "_junk_quarantine"}

# Точні файли з аудиту (відносно кореня репо)
NAMED = [
    "scripts/_helpers_only.py", "scripts/_partial_helpers.py", "scripts/_tmp_note.py",
    "vinted_login_experiment.py", "ai_filter_old.py",
    "ebay_parser.ours.py", "ebay_parser.theirs.py",
    "remove_test_mode.py",
    "M", "audit_grep.txt", "oauth_outline.txt", "tb_outline.txt", "ka_diag.txt",
    "response_body.html", "vinted_home.html",
    "vinted_cookies.txt",   # СЕКРЕТ: cookies сесії. Не комітити; після карантину видалити вручну
]
# Шаблони за іменем файлу
PATTERNS = ["*.bak", "*.bak[0-9]*", "*.bak_*", "*.py.before", "*.orig", "*.rej",
            "*.ours.py", "*.theirs.py", "vinted_ebay_autopost_podman*.zip"]
ENV_PATTERNS = [".env.bak*", "*.env.bak*"]
JUNK_DIRS = ["_from_mac", "_dist"]


def walk():
    for p in ROOT.rglob("*"):
        if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
            continue
        yield p


def py_sources():
    for p in walk():
        if p.is_file() and p.suffix == ".py":
            yield p


def is_imported(module, exclude):
    pat = re.compile(r"^\s*(?:import|from)\s+(?:[\w.]*\.)?%s\b" % re.escape(module), re.M)
    for src in py_sources():
        if src.resolve() == exclude.resolve():
            continue
        try:
            if pat.search(src.read_text(encoding="utf-8", errors="ignore")):
                return src
        except OSError:
            pass
    return None


def collect(env_backups):
    found, skipped = [], []
    for rel in NAMED:
        p = ROOT / rel
        if p.is_file():
            user = is_imported(p.stem, p)
            (skipped if user else found).append((p, user))
    pats = PATTERNS + (ENV_PATTERNS if env_backups else [])
    seen = {p for p, _ in found} | {p for p, _ in skipped}
    for p in walk():
        if p.is_file() and p not in seen:
            low = p.name.lower()
            if low.startswith(".env") and not env_backups:
                continue
            if any(fnmatch.fnmatch(p.name, pat) for pat in pats):
                found.append((p, None))
    for d in JUNK_DIRS:
        p = ROOT / d
        if p.is_dir():
            found.append((p, None))
    return found, skipped


def size(p):
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="перенести в карантин")
    ap.add_argument("--env-backups", action="store_true", help="включити .env.bak-* (містять секрети)")
    a = ap.parse_args()

    found, skipped = collect(a.env_backups)
    for p, user in skipped:
        print(f"ПРОПУЩЕНО (імпортується з {user.relative_to(ROOT)}): {p.relative_to(ROOT)}")
    if not found:
        print("Сміття не знайдено.")
        return 0
    total = 0
    for p, _ in sorted(found, key=lambda x: str(x[0])):
        s = size(p); total += s
        print(f"{'DIR ' if p.is_dir() else '    '}{p.relative_to(ROOT)}  ({s} Б)")
    print(f"Разом: {len(found)} шт., {total} Б")
    if not a.yes:
        print("Це лише перегляд. Додайте --yes, щоб перенести в карантин (нічого не видаляється).")
        return 0
    q = ROOT / "_junk_quarantine" / time.strftime("%Y%m%d-%H%M%S")
    for p, _ in found:
        dest = q / p.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(p), str(dest))
    print(f"Перенесено в {q.relative_to(ROOT)}. Видаліть її вручну після перевірки.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
