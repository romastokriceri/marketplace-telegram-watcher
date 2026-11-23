from types import SimpleNamespace

import pytest

import health_probe


@pytest.mark.asyncio
async def test_vinted_probe_never_uses_dead_backup(monkeypatch):
    class Pool:
        def status(self):
            return {
                "ready": 0,
                "total": 2,
                "mac_role": "backup",
                "preferred_alive": False,
            }

        def _find_live_pool_proxy(self, *, unverified_fallback):
            assert unverified_fallback is False
            return None

    fake_vpp = SimpleNamespace(
        get_pool=lambda: Pool(),
        preferred_proxy_url=lambda: "http://127.0.0.1:18080",
        probe_proxy=lambda *_args, **_kwargs: False,
    )
    monkeypatch.setitem(__import__("sys").modules, "vinted_proxy_pool", fake_vpp)
    monkeypatch.setenv("VINTED_HTTP_PROXY", "http://127.0.0.1:18080")

    results = await health_probe.probe_vinted_http(["fr"])
    assert len(results) == 1
    assert not results[0].ok
    assert "немає живого Vinted proxy" in results[0].detail
    assert "10061" not in results[0].detail
