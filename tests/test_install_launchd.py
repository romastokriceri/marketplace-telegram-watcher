"""A6: scripts/install_launchd.sh. Запускається з підробленими launchctl і curl: macOS не змінюється.

Перевіряємо шаблон і самий інсталятор: що він пише, які команди launchctl викликає, у яких випадках
відмовляється, і що оплата в автозапуску ніколи не вмикається. Живу перевірку (перезавантаження Mac)
робить власник.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REAL_ROOT = Path(__file__).resolve().parents[1]
LABEL = "com.marketplace.mac-vinted-agent"
SECRET = "very-distinct-secret-value-9f3a"


def build(tmp_path, env_lines=("MAC_AGENT_SECRET=" + SECRET, "AGENT_LOCAL_PORT=43128", "AGENT_REMOTE_PORT=43128"),
          repo_name="my repo & co", healthy=True, loaded=False):
    repo = tmp_path / repo_name
    (repo / "scripts" / "launchd").mkdir(parents=True)
    shutil.copy(REAL_ROOT / "scripts" / "install_launchd.sh", repo / "scripts" / "install_launchd.sh")
    shutil.copy(REAL_ROOT / "scripts" / "launchd" / f"{LABEL}.plist.template", repo / "scripts" / "launchd" / f"{LABEL}.plist.template")
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "launchctl.log"
    fake_launchctl = bindir / "launchctl"
    fake_launchctl.write_text(
        '#!/bin/sh\necho "$@" >> "$FAKE_LAUNCHCTL_LOG"\n'
        '[ "$1" = "print" ] && [ "$FAKE_LOADED" != "1" ] && exit 113\nexit 0\n'
    )
    fake_curl = bindir / "curl"
    fake_curl.write_text('#!/bin/sh\n[ "$FAKE_HEALTH" = "1" ] && echo \'{"ok":true,"service":"vinted-mac-agent"}\'\n[ "$FAKE_HEALTH" = "1" ] || exit 7\nexit 0\n')
    for f in (fake_launchctl, fake_curl):
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    envfile = tmp_path / "mac_proxy.env"
    if env_lines is not None:
        envfile.write_text("\n".join(env_lines) + "\n")
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "MAC_AGENT_ENV": str(envfile),
        "FAKE_LAUNCHCTL_LOG": str(log),
        "FAKE_HEALTH": "1" if healthy else "0",
        "FAKE_LOADED": "1" if loaded else "0",
        "MAC_AGENT_HEALTH_WAIT_S": "2",
    }
    return repo, home, log, env


def sub_tmp(tmp_path, name):
    path = tmp_path / name
    path.mkdir()
    return path


def run(repo, env, *args):
    return subprocess.run(
        ["bash", str(repo / "scripts" / "install_launchd.sh"), *args],
        capture_output=True, text=True, env=env, timeout=60, cwd=repo,
    )


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


def uid():
    return str(os.getuid())


# ---------------------------------------------------------------- шаблон


def test_template_has_only_placeholders_and_no_secrets_or_pay_flags():
    text = (REAL_ROOT / "scripts" / "launchd" / f"{LABEL}.plist.template").read_text()
    for placeholder in ("__REPO__", "__LOG__", "__ENV_FILE__"):
        assert placeholder in text
    for forbidden in ("ALLOW_PAY", "PAY_DRY", "SECRET", "PASSWORD"):
        assert forbidden not in text.upper()


# ---------------------------------------------------------------- dry-run


def test_dry_run_prints_a_valid_plist_and_touches_nothing(tmp_path):
    repo, home, log, env = build(tmp_path)
    r = run(repo, env, "install", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert calls(log) == []  # launchctl is never called
    assert not (home / "Library").exists()  # nothing written
    xml = r.stdout.split("\n", 1)[1].split("+ launchctl")[0]
    data = plistlib.loads(xml.encode())
    assert data["Label"] == LABEL
    assert data["ProgramArguments"] == ["/usr/bin/caffeinate", "-s", "/bin/bash", f"{repo}/scripts/mac_vinted_agent.sh"]
    assert data["WorkingDirectory"] == str(repo)
    assert data["RunAtLoad"] is True and data["KeepAlive"] == {"SuccessfulExit": False}
    assert data["ProcessType"] == "Interactive" and data["LimitLoadToSessionType"] == "Aqua"
    assert data["StandardOutPath"] == data["StandardErrorPath"] == str(home / "Library" / "Logs" / "mac_vinted_agent.log")
    assert set(data["EnvironmentVariables"]) == {"PATH", "MAC_AGENT_ENV"}
    assert data["EnvironmentVariables"]["MAC_AGENT_ENV"] == env["MAC_AGENT_ENV"]


def test_dry_run_lists_the_launchctl_steps_in_order(tmp_path):
    repo, home, log, env = build(tmp_path)
    r = run(repo, env, "install", "--dry-run")
    steps = [line for line in r.stdout.splitlines() if line.startswith("+ launchctl")]
    assert [s.split()[2] for s in steps] == ["bootout", "bootstrap", "enable", "kickstart"]
    assert f"gui/{uid()}/{LABEL}" in steps[0]


def test_paths_with_spaces_and_ampersands_are_escaped_correctly(tmp_path):
    repo, home, log, env = build(tmp_path, repo_name="Mac Agent & <Co> | x")
    r = run(repo, env, "install", "--dry-run")
    assert r.returncode == 0, r.stderr
    data = plistlib.loads(r.stdout.split("\n", 1)[1].split("+ launchctl")[0].encode())
    assert data["WorkingDirectory"] == str(repo)
    assert data["ProgramArguments"][3] == f"{repo}/scripts/mac_vinted_agent.sh"


# ---------------------------------------------------------------- оплата в автозапуску


@pytest.mark.parametrize(
    "line",
    ["MAC_AGENT_ALLOW_PAY=1", "export MAC_AGENT_ALLOW_PAY=1", 'MAC_AGENT_ALLOW_PAY="1"', "MAC_AGENT_ALLOW_PAY=true",
     "MAC_AGENT_ALLOW_PAY=YES", "  MAC_AGENT_ALLOW_PAY=1  # тест", "MAC_AGENT_PAY_DRY=0", "export MAC_AGENT_PAY_DRY='false'",
     "MAC_AGENT_PAY_DRY=No"],
)
def test_install_refuses_live_payment_without_explicit_command_flag(tmp_path, line):
    repo, home, log, env = build(tmp_path, env_lines=("MAC_AGENT_SECRET=" + SECRET, line))
    for args in (("install",), ("install", "--dry-run")):
        r = run(repo, env, *args)
        assert r.returncode != 0 and "ВІДМОВА" in r.stderr
    assert calls(log) == [] and not (home / "Library").exists()


def test_install_allows_live_payment_only_with_explicit_command_flag(tmp_path):
    repo, home, log, env = build(
        tmp_path,
        env_lines=("MAC_AGENT_SECRET=" + SECRET, "MAC_AGENT_ALLOW_PAY=1", "MAC_AGENT_PAY_DRY=0"),
    )
    r = run(repo, env, "install", "--allow-live-pay", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert calls(log) == [] and not (home / "Library").exists()


@pytest.mark.parametrize(
    "line",
    ["MAC_AGENT_ALLOW_PAY=0", "# MAC_AGENT_ALLOW_PAY=1", "# MAC_AGENT_PAY_DRY=0", "MAC_AGENT_PAY_DRY=1", "OTHER_MAC_AGENT_ALLOW_PAY=1"],
)
def test_harmless_pay_lines_do_not_block_install(tmp_path, line):
    repo, home, log, env = build(tmp_path, env_lines=("MAC_AGENT_SECRET=" + SECRET, line))
    assert run(repo, env, "install", "--dry-run").returncode == 0


def test_a_later_assignment_wins_like_in_a_shell(tmp_path):
    repo, home, log, env = build(
        tmp_path, env_lines=("MAC_AGENT_SECRET=" + SECRET, "MAC_AGENT_ALLOW_PAY=1", "MAC_AGENT_ALLOW_PAY=0"))
    assert run(repo, env, "install", "--dry-run").returncode == 0
    repo2, _, _, env2 = build(
        sub_tmp(tmp_path, "b"),
        env_lines=("MAC_AGENT_SECRET=" + SECRET, "MAC_AGENT_ALLOW_PAY=0", "MAC_AGENT_ALLOW_PAY=1"))
    assert run(repo2, env2, "install", "--dry-run").returncode != 0


def test_the_installed_plist_never_mentions_payment(tmp_path):
    repo, home, log, env = build(tmp_path)
    assert run(repo, env, "install").returncode == 0
    text = (home / "Library" / "LaunchAgents" / f"{LABEL}.plist").read_text()
    assert "ALLOW_PAY" not in text and "PAY_DRY" not in text and SECRET not in text


# ---------------------------------------------------------------- вимоги до env


def test_missing_env_file_or_secret_is_refused_without_leaking(tmp_path):
    repo, home, log, env = build(tmp_path, env_lines=None)
    r = run(repo, env, "install")
    assert r.returncode != 0 and "Немає" in r.stderr
    repo, home, log, env = build(sub_tmp(tmp_path, "x"), env_lines=("MAC_AGENT_SECRET=", "OTHER=1"))
    r = run(repo, env, "install")
    assert r.returncode != 0 and "MAC_AGENT_SECRET" in r.stderr


def test_the_secret_is_never_printed(tmp_path):
    repo, home, log, env = build(tmp_path)
    for args in (("install",), ("install", "--dry-run"), ("status",)):
        r = run(repo, env, *args)
        assert SECRET not in r.stdout + r.stderr


def test_missing_agent_tunnel_ports_are_warned_about(tmp_path):
    repo, home, log, env = build(tmp_path, env_lines=("MAC_AGENT_SECRET=" + SECRET,))
    r = run(repo, env, "install", "--dry-run")
    assert r.returncode == 0 and "AGENT_LOCAL_PORT" in r.stderr
    repo, home, log, env = build(sub_tmp(tmp_path, "ok"))
    assert "AGENT_LOCAL_PORT" not in run(repo, env, "install", "--dry-run").stderr


# ---------------------------------------------------------------- справжній install/stop/start/uninstall (з підробленим launchctl)


def test_install_writes_the_plist_loads_it_and_waits_for_health(tmp_path):
    repo, home, log, env = build(tmp_path)
    r = run(repo, env, "install")
    assert r.returncode == 0, r.stderr
    plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    assert plist.exists() and stat.S_IMODE(plist.stat().st_mode) == 0o644
    assert plistlib.loads(plist.read_bytes())["Label"] == LABEL
    got = calls(log)
    assert got == [f"bootout gui/{uid()}/{LABEL}", f"bootstrap gui/{uid()} {plist}",
                   f"enable gui/{uid()}/{LABEL}", f"kickstart -k gui/{uid()}/{LABEL}"]
    assert "відповідає на /health" in r.stdout


def test_install_shows_the_pay_mode_from_the_agent_log(tmp_path):
    repo, home, log, env = build(tmp_path)
    logfile = home / "Library" / "Logs" / "mac_vinted_agent.log"
    logfile.parent.mkdir(parents=True)
    logfile.write_text("noise\n[pay] ALLOW_PAY=0 DRY=1 (клік можливий лише при ALLOW_PAY=1 і явному DRY=0)\n")
    r = run(repo, env, "install")
    assert "ALLOW_PAY=0 DRY=1" in r.stdout


def test_install_reports_an_agent_that_does_not_come_up(tmp_path):
    repo, home, log, env = build(tmp_path, healthy=False)
    r = run(repo, env, "install")
    assert r.returncode == 0 and "не відповів на /health" in r.stderr and "mac_vinted_agent.log" in r.stderr


def test_stop_unloads_but_keeps_the_plist_and_start_loads_it_again(tmp_path):
    repo, home, log, env = build(tmp_path)
    run(repo, env, "install")
    log.write_text("")
    assert run(repo, env, "stop").returncode == 0
    plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    assert plist.exists() and calls(log) == [f"bootout gui/{uid()}/{LABEL}"]
    log.write_text("")
    assert run(repo, env, "start").returncode == 0
    assert [c.split()[0] for c in calls(log)] == ["print", "bootstrap", "enable", "kickstart"]


def test_start_without_an_installed_plist_is_refused(tmp_path):
    repo, home, log, env = build(tmp_path)
    r = run(repo, env, "start")
    assert r.returncode != 0 and calls(log) == []


def test_uninstall_unloads_and_removes_the_plist_only(tmp_path):
    repo, home, log, env = build(tmp_path)
    run(repo, env, "install")
    tunnel = home / "Library" / "LaunchAgents" / "com.marketplace.mac-home-proxy.plist"
    tunnel.write_text("<plist/>")
    log.write_text("")
    assert run(repo, env, "uninstall").returncode == 0
    assert not (home / "Library" / "LaunchAgents" / f"{LABEL}.plist").exists()
    assert tunnel.exists()  # the tunnel's own LaunchAgent is never touched
    assert calls(log) == [f"bootout gui/{uid()}/{LABEL}"]


def test_status_reports_state_and_never_loads_anything(tmp_path):
    repo, home, log, env = build(tmp_path, loaded=True)
    run(repo, env, "install")
    log.write_text("")
    r = run(repo, env, "status")
    assert r.returncode == 0
    assert "завантажено" in r.stdout and "/health: відповідає" in r.stdout and "Тунель" in r.stdout
    assert [c.split()[0] for c in calls(log)] == ["print"]


def test_status_before_install_says_so(tmp_path):
    repo, home, log, env = build(tmp_path, healthy=False)
    r = run(repo, env, "status")
    assert "не встановлено" in r.stdout and "не відповідає" in r.stdout


def test_install_mentions_the_tunnel_command_when_it_is_not_installed(tmp_path):
    repo, home, log, env = build(tmp_path)
    assert "install-launchagent" in run(repo, env, "install").stdout


def test_unknown_action_prints_usage_and_fails(tmp_path):
    repo, home, log, env = build(tmp_path)
    r = run(repo, env, "frobnicate")
    assert r.returncode == 2 and "Usage" in r.stderr and calls(log) == []
    r = run(repo, env)
    assert r.returncode == 2


def test_start_when_already_loaded_restarts_without_bootstrap(tmp_path):
    repo, home, log, env = build(tmp_path, loaded=True)
    run(repo, env, "install")
    log.write_text("")
    r = run(repo, env, "start")
    assert r.returncode == 0 and "уже завантажений" in r.stdout
    assert [c.split()[0] for c in calls(log)] == ["print", "enable", "kickstart"]


def test_start_reports_a_failed_bootstrap_instead_of_hiding_it(tmp_path):
    repo, home, log, env = build(tmp_path)
    bindir = Path(env["PATH"].split(":")[0])
    (bindir / "launchctl").write_text(
        '#!/bin/sh\necho "$@" >> "$FAKE_LAUNCHCTL_LOG"\n'
        '[ "$1" = "bootstrap" ] && { echo "Bootstrap failed: 5" >&2; exit 5; }\n'
        '[ "$1" = "print" ] && exit 113\nexit 0\n'
    )
    plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True)
    plist.write_text("<plist/>")
    r = run(repo, env, "start")
    assert r.returncode != 0 and "bootstrap не вдався" in r.stderr
    got = [c.split()[0] for c in calls(log)]
    assert "enable" not in got and "kickstart" not in got
