from vinted_proxy_pool import (
    VintedProxyPool,
    ensure_fresh_proxy_list,
    load_proxy_urls,
    parse_proxy_line,
    preferred_proxy_url,
    save_proxy_list_text,
)


def test_clear_sets_manual_and_blocks_url_refresh(tmp_path, monkeypatch):
    from vinted_proxy_pool import (
        clear_proxy_list,
        ensure_fresh_proxy_list,
        load_proxy_urls,
        proxy_list_is_manual,
        save_proxy_list_manual,
    )

    path = tmp_path / "proxies.txt"
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_PROXY_LIST_URL", "https://example.test/old10")
    monkeypatch.setenv("VINTED_PROXY_LIST_AUTO", "1")
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)

    path.write_text("1.1.1.1:1:u:p\n" * 10, encoding="utf-8")
    clear_proxy_list(path)
    assert load_proxy_urls(path) == []
    assert proxy_list_is_manual(path)

    called = {"n": 0}

    def _fake_download(url=None, path=None):
        called["n"] += 1
        return 10

    monkeypatch.setattr("vinted_proxy_pool.download_proxy_list", _fake_download)
    assert ensure_fresh_proxy_list(force=False) is None
    assert called["n"] == 0

    n = save_proxy_list_manual("9.9.9.9:8000:a:b\n8.8.8.8:8000:a:b\n", path)
    assert n == 2
    assert proxy_list_is_manual(path)
    assert len(load_proxy_urls(path)) == 2


def test_clear_proxy_list(tmp_path, monkeypatch):
    from vinted_proxy_pool import clear_proxy_list, load_proxy_urls

    path = tmp_path / "proxies.txt"
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)
    path.write_text("1.1.1.1:1000:u:p\n2.2.2.2:2000:u:p\n", encoding="utf-8")
    assert len(load_proxy_urls(path)) == 2
    clear_proxy_list(path)
    assert load_proxy_urls(path) == []


def test_parse_webshare_line():
    url = parse_proxy_line("31.59.20.176:6754:ntlsfwwb:secret")
    assert url == "http://ntlsfwwb:secret@31.59.20.176:6754"


def test_parse_url_passthrough():
    raw = "http://u:p@1.2.3.4:8080"
    assert parse_proxy_line(raw) == raw


def test_save_and_pool(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)
    text = "1.1.1.1:1000:u:p\n# comment\n2.2.2.2:2000:u:p\n"
    n = save_proxy_list_text(text, path)
    assert n == 2
    pool = VintedProxyPool()
    # без мережі probe може скіпнути обидва — підміняємо на «живі»
    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", lambda url, timeout=6.0: True)
    a = pool.current()
    b = pool.rotate()
    assert a and b
    assert a != b or n == 1


def test_dead_loopback_not_in_file_pool_but_preferred_kept(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text("1.1.1.1:1000:u:p\n", encoding="utf-8")
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "backup")
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)
    urls = load_proxy_urls(path)
    assert urls == ["http://u:p@1.1.1.1:1000"]
    assert preferred_proxy_url() == "http://127.0.0.1:18080"

    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=6.0: "127.0.0.1" not in url,
    )
    pool = VintedProxyPool()
    cur = pool.current()
    assert cur == "http://u:p@1.1.1.1:1000"
    st = pool.status()
    assert st["preferred"] == "http://127.0.0.1:18080"
    assert st["preferred_alive"] is False
    assert st["mac_role"] == "backup"


def test_backup_mac_skipped_when_pool_live(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text("1.1.1.1:1000:u:p\n", encoding="utf-8")
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "backup")
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)

    def fake_probe(url, timeout=6.0):
        return True

    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", fake_probe)
    monkeypatch.setattr(
        "vinted_proxy_pool._tcp_listening",
        lambda url, timeout=0.5: "127.0.0.1" in url,
    )
    pool = VintedProxyPool()
    assert pool.current() == "http://u:p@1.1.1.1:1000"
    assert pool.status()["preferred_alive"] is True


def test_backup_mac_used_when_pool_empty(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "backup")
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)
    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=6.0: "127.0.0.1" in url,
    )
    monkeypatch.setattr(
        "vinted_proxy_pool._tcp_listening",
        lambda url, timeout=0.5: "127.0.0.1" in url,
    )
    pool = VintedProxyPool()
    assert pool.current() == "http://127.0.0.1:18080"


def test_preferred_mac_used_when_alive(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text("1.1.1.1:1000:u:p\n", encoding="utf-8")
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "preferred")
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)

    def fake_probe(url, timeout=6.0):
        return "127.0.0.1" in url

    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", fake_probe)
    monkeypatch.setattr("vinted_proxy_pool._tcp_listening", lambda url, timeout=0.5: "127.0.0.1" in url)
    pool = VintedProxyPool()
    assert pool.current() == "http://127.0.0.1:18080"
    assert pool.status()["preferred_alive"] is True


def test_preferred_revives_after_mark_bad_when_tcp_up(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text("1.1.1.1:1000:u:p\n", encoding="utf-8")
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")
    monkeypatch.setenv("VINTED_HTTP_PROXY_ROLE", "preferred")
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)
    monkeypatch.setattr(
        "vinted_proxy_pool._tcp_listening",
        lambda url, timeout=0.5: "127.0.0.1" in url,
    )
    monkeypatch.setattr(
        "vinted_proxy_pool.probe_proxy",
        lambda url, timeout=6.0: "127.0.0.1" in url,
    )
    pool = VintedProxyPool()
    pool.mark_bad("http://127.0.0.1:18080", seconds=600)
    assert pool.revive_preferred() is True
    assert pool.current() == "http://127.0.0.1:18080"
    st = pool.status()
    assert st["preferred_alive"] is True
    assert st["preferred_tcp"] is True


def test_skips_dead_pool_proxies(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    path.write_text(
        "1.1.1.1:1000:u:p\n2.2.2.2:2000:u:p\n3.3.3.3:3000:u:p\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)
    monkeypatch.delenv("VINTED_PROXY_LIST_URL", raising=False)

    def fake_probe(url, timeout=6.0):
        return "2.2.2.2" in url

    monkeypatch.setattr("vinted_proxy_pool.probe_proxy", fake_probe)
    pool = VintedProxyPool()
    assert pool.current() == "http://u:p@2.2.2.2:2000"


def test_ensure_fresh_download(tmp_path, monkeypatch):
    path = tmp_path / "proxies.txt"
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_PROXY_LIST_MAX_AGE_HOURS", "24")
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)

    def fake_urlopen(req, timeout=60):
        class Resp:
            def read(self):
                return b"9.9.9.9:1111:u:p\n8.8.8.8:2222:u:p\n"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Resp()

    monkeypatch.setenv("VINTED_PROXY_LIST_URL", "https://example.test/list")
    monkeypatch.setattr("vinted_proxy_pool.urllib.request.urlopen", fake_urlopen)
    n = ensure_fresh_proxy_list(force=True)
    assert n == 2
    assert path.is_file()


def test_get_pool_init_download_no_deadlock(tmp_path, monkeypatch):
    """Регресія: save→get_pool під час __init__ раніше вішав увесь run.py."""
    import threading

    import vinted_proxy_pool as vpp

    path = tmp_path / "proxies.txt"
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(path))
    monkeypatch.setenv("VINTED_PROXY_LIST_URL", "https://example.test/list")
    monkeypatch.delenv("VINTED_HTTP_PROXY", raising=False)
    monkeypatch.setattr(vpp, "_POOL", None)

    def fake_urlopen(req, timeout=60):
        class Resp:
            def read(self):
                return b"1.2.3.4:1000:a:b\n"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return Resp()

    monkeypatch.setattr(vpp.urllib.request, "urlopen", fake_urlopen)

    result: list = []
    err: list = []

    def run() -> None:
        try:
            pool = vpp.get_pool()
            result.append(pool.status()["total"])
        except Exception as exc:  # pragma: no cover
            err.append(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=5.0)
    assert not t.is_alive(), "get_pool() deadlocked during initial download"
    assert err == []
    assert result == [1]
