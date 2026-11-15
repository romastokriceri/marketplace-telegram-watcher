"""Перегенерує MAC_AGENT_SECRET і розкладає його на Mac та на сервері. Запускати на Mac.

  python3 rotate_mac_secret.py                  # знайде mac_proxy.env, покаже план, спитає підтвердження
  python3 rotate_mac_secret.py --yes            # без запитання
  python3 rotate_mac_secret.py --mac-env ~/Developer/mw-mac/scripts/mac_proxy.env
  python3 rotate_mac_secret.py --verify         # лише перевірити зв'язок із сервера (health)

Секрет ніде не друкується: на екран іде лише відбиток (перші 12 символів SHA-256). На сервер
він іде через stdin ssh (не в аргументах команди). Перед змінами робляться копії *.bak-<час>.
Спершу оновлюється сервер, і лише потім Mac: збій ssh не залишає розсинхрону.
Після запуску ПЕРЕЗАПУСТІТЬ агента й тунель на Mac та бота й Connect на сервері
(вони читають .env лише при старті).
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

KEY = "MAC_AGENT_SECRET"
DEFAULT_HOST = "administrator@139.28.36.57"
DEFAULT_REMOTE_DIR = "C:\\apps\\VintedParsWinDoc"
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "Library", ".Trash"}


def update_env_bytes(data: bytes, key: str, value: str) -> bytes:
    """Замінює (або додає) рядок KEY=value, не чіпаючи решту байтів: коментарі, кодування, CRLF."""
    nl = b"\r\n" if b"\r\n" in data else b"\n"
    lines = data.split(nl)
    kb = key.encode()
    new = kb + b"=" + value.encode()
    found = False
    for i, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(b"#"):
            continue
        exported = stripped.startswith(b"export ")
        body = stripped[len(b"export "):].lstrip() if exported else stripped
        if body.startswith(kb) and body[len(kb):].lstrip().startswith(b"="):
            indent = line[: len(line) - len(stripped)]
            lines[i] = indent + (b"export " if exported else b"") + new
            found = True
    if not found:
        if lines and lines[-1] == b"":
            lines.insert(len(lines) - 1, new)
        else:
            lines.append(new)
    return nl.join(lines)


def has_key(data: bytes, key: str) -> bool:
    kb = key.encode()
    for line in data.split(b"\n"):
        s = line.strip()
        if s.startswith(b"#"):
            continue
        if s.startswith(b"export "):
            s = s[len(b"export "):].lstrip()
        if s.startswith(kb) and s[len(kb):].lstrip().startswith(b"="):
            return True
    return False


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def apply_to_file(path: Path, key: str, value: str, *, create_if_missing: bool) -> dict | None:
    """Оновлює файл із резервною копією. None, якщо файл не потрібно чіпати."""
    if not path.exists():
        return None
    data = path.read_bytes()
    if not create_if_missing and not has_key(data, key):
        return None
    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    backup.write_bytes(data)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(update_env_bytes(data, key, value))
    os.replace(tmp, path)
    return {"file": str(path), "backup": str(backup)}


# ---- віддалена частина: відправляється на сервер як скрипт через stdin ----------------

def remote_script(value: str) -> str:
    helpers = "\n".join(inspect.getsource(f) for f in (update_env_bytes, has_key, fingerprint))
    return f'''import hashlib, json, os, time
from pathlib import Path
{helpers}
KEY = {KEY!r}
VALUE = {value!r}
done = []
for name, create in ((".env", True), ("scripts/mac_proxy.env", False)):
    path = Path(name)
    if not path.exists():
        continue
    data = path.read_bytes()
    if not create and not has_key(data, KEY):
        continue
    backup = path.with_name(path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
    backup.write_bytes(data)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(update_env_bytes(data, KEY, VALUE))
    os.replace(tmp, path)
    done.append({{"file": name, "backup": backup.name}})
print(json.dumps({{"updated": done, "fp": fingerprint(VALUE)}}))
'''


def run_remote(ssh: str, host: str, remote_dir: str, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [ssh, host, f"cd /d {remote_dir} && python -"],
        input=script, capture_output=True, text=True, timeout=120,
    )


def verify_remote(ssh: str, host: str, remote_dir: str) -> str:
    code = "import mac_client; r = mac_client.health(); print(r.get('code'), r.get('ok'))"
    proc = subprocess.run(
        [ssh, host, f"cd /d {remote_dir} && python -"],
        input=code + "\n", capture_output=True, text=True, timeout=60,
    )
    return (proc.stdout.strip().splitlines() or ["(порожня відповідь)"])[-1]


def discover(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            if len(Path(dirpath).parts) - base_depth > 4:
                dirnames[:] = []
                continue
            if Path(dirpath).name == "scripts" and "mac_proxy.env" in filenames:
                p = (Path(dirpath) / "mac_proxy.env").resolve()
                if p not in seen:
                    seen.add(p)
                    found.append(p)
    return found


def git_warning(path: Path) -> str | None:
    """Попередження, якщо файл із секретом під контролем git (його не можна комітити)."""
    try:
        tracked = subprocess.run(
            ["git", "-C", str(path.parent), "ls-files", "--error-unmatch", path.name],
            capture_output=True, text=True,
        ).returncode == 0
    except OSError:
        return None
    return f"{path} відстежується git: приберіть його з репозиторію (git rm --cached)." if tracked else None


def main(argv: list[str] | None = None, *, confirm=input, out=print) -> int:
    ap = argparse.ArgumentParser(description="Ротація MAC_AGENT_SECRET")
    ap.add_argument("--mac-env", action="append", default=[], help="шлях до mac_proxy.env на Mac (можна кілька)")
    ap.add_argument("--root", action="append", default=[], help="де шукати mac_proxy.env (за замовчуванням: поточна тека, її батьківська, ~/Developer)")
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    ap.add_argument("--ssh", default="ssh")
    ap.add_argument("--yes", action="store_true", help="не питати підтвердження")
    ap.add_argument("--verify", action="store_true", help="лише перевірити health із сервера")
    args = ap.parse_args(argv)

    if args.verify:
        out(f"Сервер → Mac-агент: {verify_remote(args.ssh, args.host, args.remote_dir)}")
        return 0

    targets = [Path(p).expanduser().resolve() for p in args.mac_env]
    if not targets:
        roots = [Path(r).expanduser() for r in args.root] or [Path.cwd(), Path.cwd().parent, Path.home() / "Developer"]
        targets = discover(roots)
    targets = [t for t in targets if t.exists()]
    if not targets:
        out("Не знайдено mac_proxy.env. Вкажіть --mac-env /шлях/scripts/mac_proxy.env (або --root).")
        return 2

    out("План:")
    out(f"  сервер {args.host}: {args.remote_dir}\\.env (і scripts\\mac_proxy.env, якщо там є ключ)")
    for t in targets:
        out(f"  Mac: {t}")
        warn = git_warning(t)
        if warn:
            out(f"  ⚠️ {warn}")
    if not args.yes:
        if (confirm("Продовжити? [y/N] ") or "").strip().lower() not in ("y", "yes", "т", "так"):
            out("Скасовано, нічого не змінено.")
            return 1

    value = secrets.token_hex(32)
    fp = fingerprint(value)

    proc = run_remote(args.ssh, args.host, args.remote_dir, remote_script(value))
    reply = (proc.stdout.strip().splitlines() or [""])[-1]
    try:
        info = json.loads(reply)
    except ValueError:
        info = {}
    if proc.returncode != 0 or info.get("fp") != fp or not info.get("updated"):
        out("❌ Не вдалось оновити сервер. Нічого не змінено на Mac.")
        out("   (відповідь сервера без секретів: " + (proc.stderr.strip().splitlines() or ["немає"])[-1][:120] + ")")
        return 1
    out(f"✅ Сервер оновлено: {', '.join(u['file'] for u in info['updated'])}  (відбиток {fp})")

    ok = True
    for t in targets:
        try:
            res = apply_to_file(t, KEY, value, create_if_missing=len(targets) == 1)
            if res is None:
                out(f"  Mac {t}: ключа MAC_AGENT_SECRET немає, пропущено")
                continue
            os.chmod(t, 0o600)
            out(f"✅ Mac оновлено: {t}  (відбиток {fingerprint(value)}; копія {Path(res['backup']).name})")
        except OSError as exc:
            ok = False
            out(f"❌ Mac {t}: {type(exc).__name__}")
    if not ok:
        out("Сервер уже має новий секрет, а Mac ні: відновіть Mac із копії *.bak-* або запустіть скрипт ще раз.")
        return 1

    out("")
    out("Далі (обов'язково, інакше буде agent_auth):")
    out("  1. Перезапустіть Mac-агента й тунель.")
    out("  2. Перезапустіть на сервері бота й Connect-сервер (вони читають .env лише при старті).")
    out("  3. Перевірте:  python3 rotate_mac_secret.py --verify   → має бути «ok True»")
    out("  4. Коли все працює, видаліть файли *.bak-* зі старим секретом (на Mac і на сервері).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
