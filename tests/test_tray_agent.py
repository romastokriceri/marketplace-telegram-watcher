import json
import os
from datetime import datetime

import tray_agent


def test_config_load_from_json_and_apply_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / "vinted_buyer.json"
    cfg_file.write_text(
        json.dumps(
            {
                "mac_agent_secret": "sec-999",
                "port": 44128,
                "proxy": "none",
                "browser_channel": "chrome",
                "auto_stop_hours": 6,
                "stop_at": "19:30",
                "ssh_remote": "Administrator@10.0.0.5",
                "ssh_remote_port": 43128,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("MAC_AGENT_SECRET", raising=False)
    monkeypatch.delenv("MAC_AGENT_PORT", raising=False)

    cfg = tray_agent.AgentConfig.load(tmp_path)
    assert cfg.secret == "sec-999"
    assert cfg.port == 44128
    assert cfg.stop_at == "19:30"
    assert cfg.ssh_remote == "Administrator@10.0.0.5"

    cfg.apply_env()
    assert os.environ["MAC_AGENT_SECRET"] == "sec-999"
    assert os.environ["MAC_AGENT_PORT"] == "44128"
    assert os.environ["MAC_AGENT_PROXY"] == "none"
    assert os.environ["MAC_AGENT_BROWSER_CHANNEL"] == "chrome"


def test_next_stop_timestamp_hours_and_schedule():
    base = datetime(2026, 11, 30, 10, 0, 0).timestamp()

    # Pure hours
    ts_hours = tray_agent.next_stop_timestamp(now=base, hours=4, stop_at="")
    assert ts_hours == base + 4 * 3600

    # Earlier schedule wins over longer duration
    ts_sched = tray_agent.next_stop_timestamp(now=base, hours=12, stop_at="18:00")
    assert datetime.fromtimestamp(ts_sched).hour == 18
    assert datetime.fromtimestamp(ts_sched).minute == 0

    # Past HH:MM today schedules tomorrow
    ts_next_day = tray_agent.next_stop_timestamp(now=base, hours=0, stop_at="09:00")
    dt_next = datetime.fromtimestamp(ts_next_day)
    assert dt_next.day == 1 and dt_next.hour == 9

    # Disabled
    assert tray_agent.next_stop_timestamp(now=base, hours=0, stop_at="") is None


def test_build_ssh_tunnel_cmd():
    cfg = tray_agent.AgentConfig(
        port=43128,
        ssh_remote="Administrator@203.0.113.10",
        ssh_port=2222,
        ssh_remote_port=43128,
        ssh_key_path="C:/keys/id_ed25519",
    )
    cmd = tray_agent.build_ssh_tunnel_cmd(cfg)
    assert cmd is not None
    assert "Administrator@203.0.113.10" in cmd
    assert "127.0.0.1:43128:127.0.0.1:43128" in cmd
    assert "-i" in cmd and "C:/keys/id_ed25519" in cmd

    cfg_local = tray_agent.AgentConfig(ssh_remote="")
    assert tray_agent.build_ssh_tunnel_cmd(cfg_local) is None


def test_tray_image_and_status_summary():
    for color in ("green", "yellow", "red", "blue"):
        img = tray_agent._make_tray_image(color)
        assert img.size == (64, 64)

    app = tray_agent.TrayBuyerApp(tray_agent.AgentConfig(secret="abc", auto_stop_hours=4))
    assert app.status_color() == "yellow"
    app.agent_ready = True
    assert app.status_color() == "green"
    summary = app.status_summary()
    assert "Агент працює" in summary
    assert "Секрет налаштовано" in summary


def test_autostart_command_contains_script_or_exe():
    cmd = tray_agent.autostart_command()
    assert "tray_agent.py" in cmd or "VintedBuyer" in cmd
