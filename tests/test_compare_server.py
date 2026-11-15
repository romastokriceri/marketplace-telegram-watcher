import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import compare_server as cs  # noqa: E402


@pytest.fixture()
def setup(tmp_path):
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    (local / "checkout").mkdir(parents=True)
    (remote / "checkout").mkdir(parents=True)
    fake = tmp_path / "ssh"
    fake.write_text(f'#!/usr/bin/env bash\ncd "{remote}" && "{sys.executable}" -\n')
    fake.chmod(0o755)
    return local, remote, str(fake)


def run(local, fake, *args):
    lines = []
    code = cs.main([*args, "--ssh", fake], out=lines.append, root=local)
    return code, lines


def test_statuses(setup):
    local, remote, fake = setup
    (local / "same.py").write_bytes(b"a = 1\n")
    (remote / "same.py").write_bytes(b"a = 1\n")
    (local / "eol.py").write_bytes(b"a = 1\nb = 2\n")
    (remote / "eol.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    (local / "diff.py").write_bytes(b"new\n")
    (remote / "diff.py").write_bytes(b"old\n")
    (local / "missing.py").write_bytes(b"x\n")
    (local / "checkout" / "mac_agent.py").write_bytes(b"agent\n")
    (remote / "checkout" / "mac_agent.py").write_bytes(b"agent\n")
    code, lines = run(local, fake)
    text = "\n".join(lines)
    assert code == 0
    assert "≈  eol.py (лише кінці рядків)" in text and "≠  diff.py" in text
    assert "-  missing.py (немає на сервері)" in text
    assert "same.py" not in text and "mac_agent.py" not in text  # однакові не показуються
    assert "Разом: однакових 2, лише кінці рядків 1, відрізняється 1, немає на сервері 1." in text


def test_all_flag_lists_identical_too(setup):
    local, remote, fake = setup
    (local / "same.py").write_bytes(b"a\n")
    (remote / "same.py").write_bytes(b"a\n")
    code, lines = run(local, fake, "--all")
    assert "=  same.py" in lines


def test_macos_junk_on_server_is_reported(setup):
    local, remote, fake = setup
    (local / "a.py").write_bytes(b"a\n")
    (remote / "a.py").write_bytes(b"a\n")
    (remote / "._a.py").write_bytes(b"\x00junk")
    code, lines = run(local, fake)
    assert any("службові файли macOS" in l and "._*.py" in l for l in lines)


def test_local_dot_underscore_files_are_ignored(setup):
    local, remote, fake = setup
    (local / "a.py").write_bytes(b"a\n")
    (local / "._a.py").write_bytes(b"junk")
    (remote / "a.py").write_bytes(b"a\n")
    code, lines = run(local, fake, "--all")
    assert "=  a.py" in lines and not any("._a.py" in l for l in lines)


def test_explicit_files_and_missing_local(setup):
    local, remote, fake = setup
    (local / "a.py").write_bytes(b"a\n")
    assert run(local, fake, "a.py")[0] == 0
    code, lines = run(local, fake, "nope.py")
    assert code == 2 and "Немає локального файлу" in lines[0]


def test_ssh_failure(setup, tmp_path):
    local, remote, fake = setup
    (local / "a.py").write_bytes(b"a\n")
    bad = tmp_path / "bad"
    bad.write_text("#!/usr/bin/env bash\nexit 255\n")
    bad.chmod(0o755)
    lines = []
    assert cs.main(["--ssh", str(bad)], out=lines.append, root=local) == 1
