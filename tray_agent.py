"""Windows System Tray wrapper for the Vinted buyer agent (VintedBuyer.exe).

Runs ``checkout.mac_agent`` in the background with no console window, keeps an
optional SSH reverse tunnel alive, shows live status on tray click, and
supports scheduled / timer-based auto-shutdown for a buyer's workday.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("tray_agent")

APP_NAME = "VintedBuyer"
DEFAULT_PORT = 43128
DEFAULT_AUTO_STOP_HOURS = 0.0


def app_dir() -> Path:
    """Directory containing the .exe (when frozen) or this script."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def data_dir() -> Path:
    """Writable directory for logs and browser profiles."""
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / APP_NAME
    return Path.home() / f".{APP_NAME.lower()}"


def setup_stdio_and_logging() -> Path:
    """Redirect None stdout/stderr (PyInstaller --noconsole) to a log file."""
    log_dir = data_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "vinted_buyer.log"

    if sys.stdout is None or sys.stderr is None:
        stream = open(log_file, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = stream
        if sys.stderr is None:
            sys.stderr = stream

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_file, encoding="utf-8")],
    )
    return log_file


@dataclass
class AgentConfig:
    secret: str = ""
    port: int = DEFAULT_PORT
    proxy: str = "none"
    browser_channel: str = "chrome"
    auto_stop_hours: float = DEFAULT_AUTO_STOP_HOURS
    stop_at: str = ""  # HH:MM (24h), e.g. "19:00"
    ssh_remote: str = ""  # e.g. "Administrator@1.2.3.4"
    ssh_port: int = 22
    ssh_remote_port: int = DEFAULT_PORT
    ssh_key_path: str = ""
    allow_pay: bool = False
    pay_dry: bool = True
    vinted_home_url: str = "https://www.vinted.de/"

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "AgentConfig":
        root = base_dir or app_dir()
        cfg = cls()

        # 1. Optional .env next to exe/script
        env_path = root / ".env"
        if env_path.is_file():
            try:
                from dotenv import load_dotenv

                load_dotenv(env_path)
            except ImportError:
                pass

        # 2. Optional JSON config next to exe/script (takes priority for buyer settings)
        json_path = root / "vinted_buyer.json"
        raw: dict[str, Any] = {}
        if json_path.is_file():
            try:
                loaded = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except Exception as exc:
                logger.warning("Failed to parse %s: %s", json_path, exc)

        def _pick(json_key: str, env_key: str, default: Any) -> Any:
            if json_key in raw and raw[json_key] not in (None, ""):
                return raw[json_key]
            val = os.getenv(env_key, "").strip()
            return val if val else default

        cfg.secret = str(_pick("mac_agent_secret", "MAC_AGENT_SECRET", "")).strip()
        cfg.port = int(_pick("port", "MAC_AGENT_PORT", DEFAULT_PORT))
        cfg.proxy = str(_pick("proxy", "MAC_AGENT_PROXY", "none")).strip()
        cfg.browser_channel = str(
            _pick("browser_channel", "MAC_AGENT_BROWSER_CHANNEL", "chrome")
        ).strip()
        cfg.auto_stop_hours = float(
            _pick("auto_stop_hours", "VINTED_BUYER_AUTO_STOP_HOURS", DEFAULT_AUTO_STOP_HOURS)
        )
        cfg.stop_at = str(_pick("stop_at", "VINTED_BUYER_STOP_AT", "")).strip()
        cfg.ssh_remote = str(_pick("ssh_remote", "VINTED_BUYER_SSH_REMOTE", "")).strip()
        cfg.ssh_port = int(_pick("ssh_port", "VINTED_BUYER_SSH_PORT", 22))
        cfg.ssh_remote_port = int(
            _pick("ssh_remote_port", "VINTED_BUYER_SSH_REMOTE_PORT", cfg.port)
        )
        cfg.ssh_key_path = str(
            _pick("ssh_key_path", "VINTED_BUYER_SSH_KEY", "")
        ).strip()
        cfg.allow_pay = str(_pick("allow_pay", "MAC_AGENT_ALLOW_PAY", "0")).lower() in {
            "1",
            "true",
            "yes",
        }
        cfg.pay_dry = str(_pick("pay_dry", "MAC_AGENT_PAY_DRY", "1")).lower() in {
            "1",
            "true",
            "yes",
        }
        cfg.vinted_home_url = str(
            _pick("vinted_home_url", "VINTED_BUYER_HOME_URL", "https://www.vinted.de/")
        ).strip()
        return cfg

    def apply_env(self) -> None:
        """Export resolved config into environment variables for checkout.mac_agent."""
        os.environ["MAC_AGENT_PORT"] = str(self.port)
        if self.secret:
            os.environ["MAC_AGENT_SECRET"] = self.secret
        if self.proxy:
            os.environ["MAC_AGENT_PROXY"] = self.proxy
        if self.browser_channel:
            os.environ["MAC_AGENT_BROWSER_CHANNEL"] = self.browser_channel
        os.environ["MAC_AGENT_ALLOW_PAY"] = "1" if self.allow_pay else "0"
        os.environ["MAC_AGENT_PAY_DRY"] = "0" if (self.allow_pay and not self.pay_dry) else "1"

        root = data_dir()
        os.environ.setdefault("MAC_VINTED_PROFILE_DIR", str(root / "profiles"))
        os.environ.setdefault("MAC_VINTED_SHOTS_DIR", str(root / "shots"))
        os.environ.setdefault("MAC_VINTED_TIMINGS_PATH", str(root / "checkout-timings.jsonl"))


def next_stop_timestamp(
    *,
    now: float | None = None,
    hours: float = 0.0,
    stop_at: str = "",
) -> float | None:
    """Compute Unix timestamp for auto-shutdown from either HH:MM schedule or duration hours."""
    cur = time.time() if now is None else float(now)
    candidates: list[float] = []

    if hours and hours > 0:
        candidates.append(cur + float(hours) * 3600.0)

    if stop_at:
        parts = stop_at.strip().split(":")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            hh, mm = int(parts[0]), int(parts[1])
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                dt_now = datetime.fromtimestamp(cur)
                target = dt_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if target.timestamp() <= cur + 30:
                    target = target + timedelta(days=1)
                candidates.append(target.timestamp())

    return min(candidates) if candidates else None


def format_remaining(deadline: float | None, now: float | None = None) -> str:
    if deadline is None:
        return "Вимкнено (працює без таймера)"
    cur = time.time() if now is None else float(now)
    rem = max(0, int(deadline - cur))
    hrs, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    target_str = datetime.fromtimestamp(deadline).strftime("%H:%M")
    return f"о {target_str} (залишилось {hrs} год {mins} хв)"


def build_ssh_tunnel_cmd(cfg: AgentConfig) -> list[str] | None:
    """Build OpenSSH reverse tunnel command if ``ssh_remote`` is configured."""
    if not cfg.ssh_remote:
        return None
    cmd = [
        "ssh",
        "-N",
        "-T",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "BatchMode=yes",
        "-p",
        str(cfg.ssh_port),
        "-R",
        f"127.0.0.1:{cfg.ssh_remote_port}:127.0.0.1:{cfg.port}",
    ]
    if cfg.ssh_key_path:
        cmd.extend(["-i", cfg.ssh_key_path])
    cmd.append(cfg.ssh_remote)
    return cmd


def _make_tray_image(color: str):
    from PIL import Image, ImageDraw

    palette = {
        "green": (22, 163, 74, 255),
        "yellow": (234, 179, 8, 255),
        "red": (220, 38, 38, 255),
        "blue": (37, 99, 235, 255),
    }
    fill = palette.get(color, palette["blue"])
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=fill, outline=(255, 255, 255, 230), width=4)
    draw.text((22, 20), "V", fill=(255, 255, 255, 255))
    return img


def _acquire_single_instance_lock() -> bool:
    if os.name != "nt":
        return True
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, f"Global\\{APP_NAME}_Mutex")
    err = ctypes.windll.kernel32.GetLastError()
    # ERROR_ALREADY_EXISTS = 183
    if err == 183:
        return False
    # Keep reference alive on module
    _MUTEX_HOLDER.append(mutex)
    return True


_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_command() -> str:
    """Command registered in HKCU Run when autostart is enabled."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    return f'"{Path(sys.executable).resolve()}" "{Path(__file__).resolve()}"'


def is_autostart_enabled() -> bool:
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, APP_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    if os.name != "nt":
        return False
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass
    return is_autostart_enabled()


_MUTEX_HOLDER: list[Any] = []


class TrayBuyerApp:
    """Coordinates uvicorn mac_agent, optional SSH tunnel, auto-stop timer, and tray UI."""

    def __init__(self, cfg: AgentConfig) -> None:
        self.cfg = cfg
        self.stop_event = threading.Event()
        self.server = None
        self.tunnel_proc: subprocess.Popen | None = None
        self.tunnel_status = "Локальний режим" if not cfg.ssh_remote else "Підключення тунелю..."
        self.agent_ready = False
        self.last_error = ""
        self.deadline: float | None = next_stop_timestamp(
            hours=cfg.auto_stop_hours,
            stop_at=cfg.stop_at,
        )
        self.icon = None
        self._lock = threading.Lock()

    def status_color(self) -> str:
        if self.last_error:
            return "red"
        if not self.agent_ready:
            return "yellow"
        if self.cfg.ssh_remote and "підключено" not in self.tunnel_status.lower():
            return "yellow"
        return "green"

    def status_summary(self) -> str:
        agent_line = (
            f"🟢 Агент працює (127.0.0.1:{self.cfg.port})"
            if self.agent_ready
            else "🟡 Агент запускається..."
        )
        if self.last_error:
            agent_line = f"🔴 Помилка: {self.last_error}"
        secret_line = (
            "🔑 Секрет налаштовано"
            if self.cfg.secret
            else "⚠️ MAC_AGENT_SECRET порожній (бот не зможе підключитись)"
        )
        tunnel_line = f"🌐 Сервер: {self.tunnel_status}"
        timer_line = f"⏱️ Автовимкнення: {format_remaining(self.deadline)}"
        return "\n".join([agent_line, tunnel_line, secret_line, timer_line])

    def _refresh_icon(self) -> None:
        if self.icon is not None:
            try:
                self.icon.icon = _make_tray_image(self.status_color())
                self.icon.title = (
                    f"{APP_NAME}: {'Готовий' if self.agent_ready else 'Запуск...'}"
                )
            except Exception:
                pass

    def _run_uvicorn(self) -> None:
        try:
            import uvicorn
            from checkout import mac_agent

            mac_agent._migrate_legacy_block()
            uv_cfg = uvicorn.Config(
                mac_agent.app,
                host="127.0.0.1",
                port=self.cfg.port,
                log_level="warning",
                access_log=False,
            )
            self.server = uvicorn.Server(uv_cfg)
            self.server.run()
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.exception("Uvicorn agent failed")
            self._refresh_icon()

    def _probe_local_health(self) -> bool:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.cfg.port}/health", timeout=1.5
            ) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _supervisor_loop(self) -> None:
        cmd = build_ssh_tunnel_cmd(self.cfg)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        while not self.stop_event.is_set():
            # 1. Local agent health
            ok = self._probe_local_health()
            if ok != self.agent_ready:
                self.agent_ready = ok
                self._refresh_icon()

            # 2. Optional SSH reverse tunnel
            if cmd is not None:
                if self.tunnel_proc is None or self.tunnel_proc.poll() is not None:
                    try:
                        self.tunnel_proc = subprocess.Popen(
                            cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=creationflags,
                        )
                        self.tunnel_status = f"Тунель підключено ({self.cfg.ssh_remote})"
                    except OSError as exc:
                        self.tunnel_status = f"Помилка ssh ({exc})"
                    self._refresh_icon()

            # 3. Auto-shutdown scheduler check
            if self.deadline is not None and time.time() >= self.deadline:
                logger.info("Auto-stop deadline reached; shutting down.")
                self.shutdown()
                return

            self.stop_event.wait(3.0)

    def set_auto_stop(self, *, hours: float = 0.0, stop_at: str = "") -> None:
        with self._lock:
            self.deadline = next_stop_timestamp(hours=hours, stop_at=stop_at)
        self._refresh_icon()

    def show_status_window(self) -> None:
        def _open() -> None:
            try:
                import tkinter as tk
                from tkinter import messagebox

                root = tk.Tk()
                root.title(f"{APP_NAME} — Статус")
                root.resizable(False, False)
                root.attributes("-topmost", True)

                frame = tk.Frame(root, padx=18, pady=14)
                frame.pack(fill="both", expand=True)

                lbl = tk.Label(
                    frame,
                    text=self.status_summary(),
                    justify="left",
                    font=("Segoe UI", 10),
                )
                lbl.pack(anchor="w", pady=(0, 12))

                btns = tk.Frame(frame)
                btns.pack(fill="x")

                def _refresh():
                    self.agent_ready = self._probe_local_health()
                    lbl.config(text=self.status_summary())
                    self._refresh_icon()

                def _stop():
                    if messagebox.askyesno(
                        APP_NAME,
                        "Вимкнути агент покупок зараз?",
                        parent=root,
                    ):
                        root.destroy()
                        self.shutdown()

                tk.Button(btns, text="🔄 Оновити", command=_refresh, width=12).pack(
                    side="left", padx=(0, 6)
                )
                tk.Button(btns, text="⏹ Вимкнути", command=_stop, width=12).pack(
                    side="left", padx=(0, 6)
                )
                tk.Button(btns, text="Згорнути", command=root.destroy, width=10).pack(
                    side="right"
                )
                root.mainloop()
            except Exception:
                logger.exception("Failed to show Tkinter status window")

        threading.Thread(target=_open, daemon=True).start()

    def open_logs_folder(self) -> None:
        path = data_dir() / "logs"
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]

    def open_vinted(self) -> None:
        webbrowser.open(self.cfg.vinted_home_url)

    def shutdown(self) -> None:
        self.stop_event.set()
        if self.server is not None:
            self.server.should_exit = True
        if self.tunnel_proc is not None and self.tunnel_proc.poll() is None:
            try:
                self.tunnel_proc.terminate()
            except Exception:
                pass
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass

    def run(self) -> None:
        import pystray

        threading.Thread(target=self._run_uvicorn, daemon=True).start()
        threading.Thread(target=self._supervisor_loop, daemon=True).start()

        timer_menu = pystray.Menu(
            pystray.MenuItem(
                "Вимкнути через 4 години",
                lambda *_: self.set_auto_stop(hours=4),
            ),
            pystray.MenuItem(
                "Вимкнути через 8 годин",
                lambda *_: self.set_auto_stop(hours=8),
            ),
            pystray.MenuItem(
                "Вимкнути о 19:00",
                lambda *_: self.set_auto_stop(stop_at="19:00"),
            ),
            pystray.MenuItem(
                "Вимкнути о 21:00",
                lambda *_: self.set_auto_stop(stop_at="21:00"),
            ),
            pystray.MenuItem(
                "Без автовимкнення",
                lambda *_: self.set_auto_stop(hours=0, stop_at=""),
            ),
        )

        menu = pystray.Menu(
            pystray.MenuItem(
                "📊 Статус і розклад",
                lambda *_: self.show_status_window(),
                default=True,
            ),
            pystray.MenuItem(
                lambda _: "🟢 Готовий" if self.agent_ready else "🟡 Запуск...",
                None,
                enabled=False,
            ),
            pystray.MenuItem("⏱️ Автовимкнення", timer_menu),
            pystray.MenuItem(
                "🚀 Автозапуск з Windows",
                lambda *_: set_autostart(not is_autostart_enabled()),
                checked=lambda _: is_autostart_enabled(),
            ),
            pystray.MenuItem("🌐 Відкрити Vinted", lambda *_: self.open_vinted()),
            pystray.MenuItem(
                "🛍️ Відкрити eBay",
                lambda *_: webbrowser.open("https://www.ebay.de/"),
            ),
            pystray.MenuItem("📂 Папка логів", lambda *_: self.open_logs_folder()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("❌ Вихід", lambda *_: self.shutdown()),
        )

        self.icon = pystray.Icon(
            APP_NAME,
            _make_tray_image("yellow"),
            f"{APP_NAME}: Запуск...",
            menu=menu,
        )
        self.icon.run()


def _is_port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> None:
    setup_stdio_and_logging()
    if not _acquire_single_instance_lock():
        logger.info("Another VintedBuyer instance is already running.")
        return

    cfg = AgentConfig.load()
    if _is_port_busy(cfg.port):
        logger.warning("Port %s is already busy; skipping duplicate launch.", cfg.port)
        return

    cfg.apply_env()
    logger.info("Starting %s on 127.0.0.1:%s", APP_NAME, cfg.port)
    TrayBuyerApp(cfg).run()


if __name__ == "__main__":
    main()
