"""Спільні фікстури: тести не залежать від справжнього .env/проксі."""
import pytest

_ISOLATED_ENV = (
    "VINTED_HTTP_PROXY",
    "VINTED_HTTP_PROXY_ROLE",
    "VINTED_CONNECT_USE_PROXY",
    "VINTED_CONNECT_PROXY",
    "VINTED_PROXY_LIST_URL",
    "EBAY_SNIPER_PROVIDER",
    "BIDSLAMMER_API_KEY",
)


@pytest.fixture(autouse=True)
def _isolate_real_env(monkeypatch, tmp_path):
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)
    # Неіснуючий файл зі списком проксі: пул не бере справжні адреси.
    monkeypatch.setenv("VINTED_PROXY_LIST_PATH", str(tmp_path / "no_proxies.txt"))
    try:
        import vinted_proxy_pool as _vpp

        monkeypatch.setattr(_vpp, "_POOL", None)
    except ImportError:
        pass
    yield


import pytest as _pytest_paycap


@_pytest_paycap.fixture(autouse=True)
def _pay_cap_off_by_default(monkeypatch):
    monkeypatch.setenv("VINTED_PAY_MAX_CENTS", "0")
