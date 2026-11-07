import os
from pathlib import Path


def load_agent_secret() -> str:
    if os.getenv("MAC_AGENT_SECRET"):
        return os.environ["MAC_AGENT_SECRET"]
    here = Path(__file__).resolve().parent
    for base in (here, here / "scripts", Path.cwd(), Path.home()):
        f = base / "mac_proxy.env"
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key.strip().removeprefix("export ").strip() == "MAC_AGENT_SECRET":
                return val.strip().strip('"').strip("'")
    raise SystemExit("MAC_AGENT_SECRET не знайдено ні в env, ні в mac_proxy.env")
