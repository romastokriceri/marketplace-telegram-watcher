import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import rotate_mac_secret as rot  # noqa: E402

K = rot.KEY
GARBLED = "# ÃƒÆ’Ã†â€™ побите кодування".encode("utf-8")


# ---- розбір .env ----

@pytest.mark.parametrize("before,after", [
    (b"A=1\nMAC_AGENT_SECRET=old\nB=2\n", b"A=1\nMAC_AGENT_SECRET=NEW\nB=2\n"),
    (b"A=1\r\nMAC_AGENT_SECRET=old\r\nB=2\r\n", b"A=1\r\nMAC_AGENT_SECRET=NEW\r\nB=2\r\n"),
    (b"export MAC_AGENT_SECRET=old\n", b"export MAC_AGENT_SECRET=NEW\n"),
    (b"  MAC_AGENT_SECRET = old # c\n", b"  MAC_AGENT_SECRET=NEW\n"),
    (b"MAC_AGENT_SECRET=old\nX=1\nMAC_AGENT_SECRET=old2\n", b"MAC_AGENT_SECRET=NEW\nX=1\nMAC_AGENT_SECRET=NEW\n"),
    (b"A=1\n", b"A=1\nMAC_AGENT_SECRET=NEW\n"),
    (b"A=1", b"A=1\nMAC_AGENT_SECRET=NEW"),
    (b"", b"MAC_AGENT_SECRET=NEW\n"),
])
def test_update_env_bytes(before, after):
    assert rot.update_env_bytes(before, K, "NEW") == after


def test_commented_and_similar_keys_are_left_alone():
    data = b"# MAC_AGENT_SECRET=old\nMAC_AGENT_SECRET_OLD=keep\nMAC_AGENT_SECRET2=keep\n"
    out = rot.update_env_bytes(data, K, "NEW")
    assert out.startswith(data) and out.endswith(b"MAC_AGENT_SECRET=NEW\n")
    assert not rot.has_key(data, K) and rot.has_key(out, K)


def test_other_bytes_preserved_exactly():
    data = b"OWNER_CHAT_ID=357987606 " + GARBLED + b"\r\nMAC_AGENT_SECRET=old\r\n\xff\xfe raw\r\n"
    out = rot.update_env_bytes(data, K, "NEW")
    assert out == data.replace(b"MAC_AGENT_SECRET=old", b"MAC_AGENT_SECRET=NEW")


def test_fingerprint_does_not_reveal_secret():
    fp = rot.fingerprint("a" * 64)
    assert len(fp) == 12 and "a" * 12 != fp


# ---- наскрізно з підробленим ssh ----

@pytest.fixture()
def world(tmp_path, monkeypatch):
    remote = tmp_path / "remote"
    (remote / "scripts").mkdir(parents=True)
    (remote / ".env").write_bytes(b"OWNER_CHAT_ID=357987606 " + GARBLED + b"\r\nMAC_AGENT_SECRET=oldoldold\r\nX=1\r\n")
    (remote / "scripts" / "mac_proxy.env").write_bytes(b"MAC_AGENT_SECRET=oldoldold\nMAC_AGENT_PORT=43128\n")
    mac = tmp_path / "mac" / "scripts"
    mac.mkdir(parents=True)
    mac_env = mac / "mac_proxy.env"
    mac_env.write_bytes(b"MAC_AGENT_PORT=43128\nMAC_AGENT_SECRET=oldoldold\n")
    argv_log = tmp_path / "ssh_argv.txt"
    fake = tmp_path / "ssh"
    fake.write_text(f'#!/usr/bin/env bash\necho "$@" >> "{argv_log}"\ncd "{remote}" && "{sys.executable}" -\n')
    fake.chmod(0o755)
    monkeypatch.setattr(rot, "git_warning", lambda p: None)
    return SimpleNs(remote=remote, mac_env=mac_env, ssh=str(fake), argv_log=argv_log)


class SimpleNs:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def go(w, *extra, answer="y"):
    lines = []
    code = rot.main(["--mac-env", str(w.mac_env), "--ssh", w.ssh, "--host", "h", *extra],
                    confirm=lambda _: answer, out=lines.append)
    return code, "\n".join(lines)


def read_secret(path: Path) -> str:
    for line in path.read_bytes().splitlines():
        if line.startswith(b"MAC_AGENT_SECRET="):
            return line.split(b"=", 1)[1].decode()
    raise AssertionError("ключа немає")


def test_rotation_updates_server_and_mac_to_the_same_new_secret(world):
    w = world
    code, out = go(w)
    assert code == 0
    new_server = read_secret(w.remote / ".env")
    assert new_server != "oldoldold" and len(new_server) == 64
    assert read_secret(w.remote / "scripts" / "mac_proxy.env") == new_server
    assert read_secret(w.mac_env) == new_server
    assert rot.fingerprint(new_server) in out


def test_secret_never_printed_nor_in_ssh_arguments(world):
    w = world
    code, out = go(w)
    secret = read_secret(w.mac_env)
    assert secret not in out and "oldoldold" not in out
    assert secret not in w.argv_log.read_text()


def test_other_lines_and_bytes_survive_and_backups_made(world):
    w = world
    before = (w.remote / ".env").read_bytes()
    go(w)
    after = (w.remote / ".env").read_bytes()
    assert after == before.replace(b"oldoldold", read_secret(w.remote / ".env").encode())
    baks = list(w.remote.glob(".env.bak-*"))
    assert len(baks) == 1 and baks[0].read_bytes() == before
    assert len(list(w.mac_env.parent.glob("mac_proxy.env.bak-*"))) == 1


def test_mac_file_is_private(world):
    go(world)
    assert stat.S_IMODE(world.mac_env.stat().st_mode) == 0o600


def test_two_rotations_give_two_different_secrets(world):
    go(world)
    first = read_secret(world.mac_env)
    go(world)
    assert read_secret(world.mac_env) != first


def test_server_failure_leaves_mac_untouched(world, tmp_path):
    w = world
    bad = tmp_path / "badssh"
    bad.write_text("#!/usr/bin/env bash\nexit 255\n")
    bad.chmod(0o755)
    before = w.mac_env.read_bytes()
    lines = []
    code = rot.main(["--mac-env", str(w.mac_env), "--ssh", str(bad), "--yes"], out=lines.append)
    assert code == 1 and w.mac_env.read_bytes() == before
    assert "Нічого не змінено на Mac" in "\n".join(lines)
    assert not list(w.mac_env.parent.glob("*.bak-*"))


def test_cancel_changes_nothing(world):
    w = world
    before = (w.remote / ".env").read_bytes(), w.mac_env.read_bytes()
    code, out = go(w, answer="n")
    assert code == 1 and "Скасовано" in out
    assert ((w.remote / ".env").read_bytes(), w.mac_env.read_bytes()) == before


def test_yes_flag_skips_prompt(world):
    code, _ = go(world, "--yes", answer="n")
    assert code == 0


def test_no_mac_env_found_is_an_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lines = []
    assert rot.main(["--root", str(tmp_path / "empty"), "--yes"], out=lines.append) == 2
    assert "Не знайдено" in "\n".join(lines)


def test_discover_finds_nested_and_skips_venv(tmp_path):
    good = tmp_path / "Developer" / "mw-mac" / "scripts"
    good.mkdir(parents=True)
    (good / "mac_proxy.env").write_text("x")
    bad = tmp_path / "Developer" / "proj" / ".venv" / "scripts"
    bad.mkdir(parents=True)
    (bad / "mac_proxy.env").write_text("x")
    found = rot.discover([tmp_path / "Developer"])
    assert [p.parent.parent.name for p in found] == ["mw-mac"]


def test_two_mac_files_both_updated_only_if_they_have_the_key(world, tmp_path):
    w = world
    other_dir = tmp_path / "mac2" / "scripts"
    other_dir.mkdir(parents=True)
    other = other_dir / "mac_proxy.env"
    other.write_bytes(b"MAC_AGENT_SECRET=stale\n")
    nokey = tmp_path / "mac3" / "scripts"
    nokey.mkdir(parents=True)
    (nokey / "mac_proxy.env").write_bytes(b"MAC_AGENT_PORT=1\n")
    lines = []
    code = rot.main(["--mac-env", str(w.mac_env), "--mac-env", str(other), "--mac-env", str(nokey / "mac_proxy.env"),
                     "--ssh", w.ssh, "--yes"], out=lines.append)
    assert code == 0
    new = read_secret(w.remote / ".env")
    assert read_secret(w.mac_env) == read_secret(other) == new
    assert (nokey / "mac_proxy.env").read_bytes() == b"MAC_AGENT_PORT=1\n"


def test_git_tracked_secret_file_triggers_warning(tmp_path):
    repo = tmp_path / "r"
    (repo / "scripts").mkdir(parents=True)
    f = repo / "scripts" / "mac_proxy.env"
    f.write_text("MAC_AGENT_SECRET=x\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "scripts/mac_proxy.env"], cwd=repo, check=True)
    assert "відстежується git" in rot.git_warning(f)
    g = repo / "scripts" / "other.env"
    g.write_text("x")
    assert rot.git_warning(g) is None


def test_verify_mode_prints_only_health(monkeypatch):
    monkeypatch.setattr(rot, "verify_remote", lambda *a: "ok True")
    lines = []
    assert rot.main(["--verify"], out=lines.append) == 0
    assert lines == ["Сервер → Mac-агент: ok True"]


def test_remote_script_is_valid_python_and_has_no_secret_in_argv_form():
    script = rot.remote_script("deadbeef" * 8)
    compile(script, "<remote>", "exec")
    assert json.dumps("x") and "deadbeef" in script  # секрет лише всередині stdin-скрипта
