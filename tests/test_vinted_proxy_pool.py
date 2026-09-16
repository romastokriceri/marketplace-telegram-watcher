from vinted_proxy_pool import (
    VintedProxyPool,
    ensure_fresh_proxy_list,
    parse_proxy_line,
    save_proxy_list_text,
)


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
    a = pool.current()
    b = pool.rotate()
    assert a and b
    assert a != b or n == 1


def test_ensure_fresh_downloads(tmp_path, monkeypatch):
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
