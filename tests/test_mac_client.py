import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mac_client  # noqa: E402

SECRET = "test-secret-value"
PASSWORD = "very-secret-password-123"


class Handler(BaseHTTPRequestHandler):
    routes: dict = {}
    seen: list = []

    def log_message(self, *a):  # тиша
        pass

    def _serve(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        Handler.seen.append((self.command, self.path, dict(self.headers), body))
        status, payload, delay = Handler.routes.get((self.command, self.path), (404, {}, 0))
        if delay:
            time.sleep(delay)
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _serve


@pytest.fixture()
def agent(monkeypatch):
    Handler.routes = {("GET", "/health"): (200, {"ok": True, "service": "mac"}, 0)}
    Handler.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("MAC_CHECKOUT_URL", f"http://127.0.0.1:{srv.server_port}/v1/prepare")
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    yield Handler
    srv.shutdown()


def test_health_sends_secret(agent):
    assert mac_client.health()["ok"] is True
    assert agent.seen[0][2]["X-Mac-Agent-Secret"] == SECRET


def test_login_ok_body_and_preflight(agent):
    agent.routes[("POST", "/v1/login")] = (200, {"ok": True, "code": "ok", "logged_in": True}, 0)
    res = mac_client.login("c1", "vinted.fr", "a@b.c", PASSWORD, timeout_s=30)
    assert res["code"] == "ok"
    assert [s[1] for s in agent.seen] == ["/health", "/v1/login"]
    sent = json.loads(agent.seen[1][3])
    assert sent == {"account_id": "c1", "domain": "vinted.fr", "email": "a@b.c",
                    "password": PASSWORD, "timeout_s": 30}


def test_agent_down_is_fast(monkeypatch):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    monkeypatch.setenv("MAC_CHECKOUT_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    t = time.time()
    res = mac_client.login("c1", "vinted.fr", "a@b.c", PASSWORD)
    assert res["code"] == "agent_unreachable" and time.time() - t < 4
    assert mac_client.prepare("r", "https://x", "c1", "vinted.fr")["code"] == "agent_unreachable"


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(agent, status):
    agent.routes[("GET", "/health")] = (status, {"detail": "no"}, 0)
    assert mac_client.health()["code"] == "agent_auth"
    assert mac_client.login("c1", "vinted.fr", "a@b.c", PASSWORD)["code"] == "agent_auth"
    assert [s[1] for s in agent.seen] == ["/health", "/health"]  # login не дійшов


def test_422_body_with_password_not_leaked(agent):
    agent.routes[("POST", "/v1/login")] = (
        422, {"detail": [{"input": {"password": PASSWORD}, "msg": "bad"}]}, 0)
    res = mac_client.login("c1", "vinted.fr", "a@b.c", PASSWORD)
    assert res["code"] == "agent_error" and PASSWORD not in json.dumps(res)


def test_4xx_with_structured_code_accepted(agent):
    agent.routes[("POST", "/v1/session/check")] = (409, {"ok": False, "code": "profile_busy"}, 0)
    assert mac_client.session_check("c1", "vinted.fr")["code"] == "profile_busy"


def test_slow_response_times_out(agent):
    agent.routes[("GET", "/slow")] = (200, {"ok": True}, 1.5)
    res = mac_client._request("GET", "/slow", timeout=0.3)
    assert res["code"] == "agent_unreachable"


def test_non_json_body(agent):
    agent.routes[("GET", "/health")] = (200, [1, 2], 0)
    assert mac_client.health()["code"] == "agent_error"


@pytest.mark.parametrize("code", ["checkout_ready", "login_required", "checkout_incomplete",
    "item_unavailable", "buy_not_found", "datadome_challenge", "blocked", "profile_busy",
    "pay_screen_not_found", "browser_error"])
def test_prepare_codes_pass_through(agent, code):
    agent.routes[("POST", "/v1/prepare")] = (200, {"ok": code == "checkout_ready", "code": code}, 0)
    res = mac_client.prepare("r1", "https://www.vinted.fr/items/1", "c1", "vinted.fr")
    assert res["code"] == code
    sent = json.loads(agent.seen[-1][3])
    assert sent["account_id"] == "c1" and "storage_state" not in sent


@pytest.mark.parametrize("code", ["order_confirmed", "pay_clicked_unverified", "amount_mismatch",
    "not_ready", "already_paid", "three_ds_required", "pay_error", "pay_disabled"])
def test_pay_codes_pass_through(agent, code):
    agent.routes[("POST", "/v1/pay/co 1")] = (200, {}, 0)  # заглушка, шлях квотується нижче
    agent.routes[("POST", "/v1/pay/co%201")] = (200, {"ok": code == "order_confirmed", "code": code}, 0)
    res = mac_client.pay("co 1", 1999, "EUR")
    assert res["code"] == code
    assert json.loads(agent.seen[-1][3]) == {"expected_total_cents": 1999, "currency": "EUR"}


def test_login_status_cancel_profile_delete(agent):
    agent.routes[("GET", "/v1/login/status/c1")] = (200, {"stage": "typing"}, 0)
    agent.routes[("POST", "/v1/cancel/abc")] = (200, {"cancelled": True}, 0)
    agent.routes[("POST", "/v1/profile/delete")] = (200, {"ok": True}, 0)
    assert mac_client.login_status("c1")["stage"] == "typing"
    assert mac_client.cancel("abc")["cancelled"] is True
    assert mac_client.profile_delete("c1", "vinted.fr")["ok"] is True


@pytest.mark.parametrize("acc", ["", "a/b", "..", "x y", "x" * 41])
def test_bad_account_id_never_hits_network(agent, acc):
    assert mac_client.login_status(acc)["code"] == "bad_request"
    assert mac_client.session_check(acc, "vinted.fr")["code"] == "bad_request"
    assert agent.seen == []


def test_missing_config(monkeypatch, tmp_path):
    monkeypatch.delenv("MAC_CHECKOUT_URL", raising=False)
    monkeypatch.delenv("MAC_AGENT_SECRET", raising=False)
    monkeypatch.setattr(mac_client, "HERE", tmp_path)
    monkeypatch.chdir(tmp_path)
    assert mac_client.health()["code"] == "agent_unconfigured"


def test_secret_falls_back_to_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("MAC_AGENT_SECRET", raising=False)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "mac_proxy.env").write_text('export MAC_AGENT_SECRET="from-file"\n')
    monkeypatch.setattr(mac_client, "HERE", tmp_path)
    monkeypatch.chdir(tmp_path)
    assert mac_client.setting("MAC_AGENT_SECRET") == "from-file"


@pytest.mark.parametrize("url", ["http://203.0.113.5:43128", "https://example.com", "http://10.0.0.2:1"])
def test_non_loopback_agent_is_refused(monkeypatch, url):
    monkeypatch.setenv("MAC_CHECKOUT_URL", url)
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    monkeypatch.delenv("MAC_AGENT_ALLOW_REMOTE", raising=False)
    assert mac_client.health()["code"] == "agent_unconfigured"
    assert mac_client.login("c1", "vinted.fr", "a@b.c", PASSWORD)["code"] == "agent_unconfigured"


def test_prepare_has_no_health_preflight(agent):
    agent.routes[("POST", "/v1/prepare")] = (200, {"ok": True, "code": "checkout_ready"}, 0)
    mac_client.prepare("r1", "https://www.vinted.fr/items/1", "c1", "vinted.fr")
    assert [s[1] for s in agent.seen] == ["/v1/prepare"]


def test_maybe_sent_distinguishes_refused_from_ambiguous(agent, monkeypatch):
    # 401: запит відхилено, нічого не виконано
    agent.routes[("POST", "/v1/pay/c1")] = (401, {"detail": "x"}, 0)
    assert mac_client.pay("c1", 100, "EUR")["maybe_sent"] is False
    # 500 без коду: агент міг виконати дію
    agent.routes[("POST", "/v1/pay/c2")] = (500, {"oops": 1}, 0)
    r = mac_client.pay("c2", 100, "EUR")
    assert r["code"] == "agent_error" and r["maybe_sent"] is True
    # не JSON
    agent.routes[("GET", "/slow")] = (200, [1], 0)
    assert mac_client._request("GET", "/slow", timeout=1)["maybe_sent"] is True


def test_maybe_sent_false_on_connection_refused(monkeypatch):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    monkeypatch.setenv("MAC_CHECKOUT_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MAC_AGENT_SECRET", SECRET)
    r = mac_client.pay("c1", 100, "EUR")
    assert r["code"] == "agent_unreachable" and r["maybe_sent"] is False


def test_maybe_sent_true_on_timeout(agent):
    agent.routes[("POST", "/v1/pay/slow")] = (200, {"ok": True}, 1.5)
    r = mac_client._request("POST", "/v1/pay/slow", {}, timeout=0.3)
    assert r["code"] == "agent_unreachable" and r["maybe_sent"] is True
