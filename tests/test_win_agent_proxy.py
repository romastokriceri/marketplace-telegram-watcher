import os
from pathlib import Path

from checkout import mac_agent


def test_agent_picks_second_proxy_by_default(tmp_path, monkeypatch):
    proxies_file = tmp_path / "vinted_proxies.txt"
    proxies_file.write_text(
        "1.1.1.1:8000:user1:pass1\n2.2.2.2:9000:user2:pass2\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(proxies_file))
    monkeypatch.delenv("MAC_AGENT_PROXY", raising=False)
    monkeypatch.delenv("MAC_AGENT_PROXY_INDEX", raising=False)

    kwargs = mac_agent._playwright_proxy_kwargs()
    assert kwargs == {
        "proxy": {
            "server": "http://2.2.2.2:9000",
            "username": "user2",
            "password": "pass2",
        }
    }
    assert mac_agent._safe_proxy_label(mac_agent._resolve_agent_proxy_url()) == "http://2.2.2.2:9000"


def test_agent_explicit_proxy_and_none(tmp_path, monkeypatch):
    monkeypatch.setenv("MAC_AGENT_PROXY", "3.3.3.3:8080:u3:p3")
    assert mac_agent._playwright_proxy_kwargs() == {
        "proxy": {
            "server": "http://3.3.3.3:8080",
            "username": "u3",
            "password": "p3",
        }
    }

    monkeypatch.setenv("MAC_AGENT_PROXY", "none")
    assert mac_agent._playwright_proxy_kwargs() == {}


def test_windows_defaults_and_chromium_kwargs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MAC_VINTED_PROFILE_DIR", raising=False)
    monkeypatch.delenv("MAC_VINTED_SHOTS_DIR", raising=False)
    monkeypatch.delenv("MAC_VINTED_TIMINGS_PATH", raising=False)
    monkeypatch.delenv("MAC_CHROME_PATH", raising=False)
    monkeypatch.delenv("MAC_AGENT_BROWSER_CHANNEL", raising=False)

    if os.name == "nt":
        assert mac_agent._profiles_root() == tmp_path / "data" / "vinted_agent_profiles"
        assert mac_agent._shots_dir() == tmp_path / "logs" / "vinted_agent_shots"
        assert mac_agent._timings_path() == tmp_path / "logs" / "checkout-timings.jsonl"
        assert mac_agent._chrome_launch_kwargs() == {}
