"""The digest renews the cluster's Multica token instead of only warning.

`POST /api/tokens/current/renew` extends the token that authenticates it, in
place: the server changes nothing until 7 days are left, then moves the
expiry 90 days out and answers `{"expires_at", "renewed"}` (no new token).
The digest calls it once a day and grades the answer.
"""

import importlib
import io
import json
import sys
import threading
import urllib.error
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
multica_auth = importlib.import_module("multica_auth")
digest = importlib.import_module("daily_ops_digest")

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 29, 16, 0, tzinfo=KST)
FAKE_TOKEN = "mul_" + "7" * 40


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"server_url": "https://multica.invalid", "token": FAKE_TOKEN}))
    monkeypatch.delenv("MULTICA_SERVER_URL", raising=False)
    return str(path)


def _renew(config, answer=None, error=None):
    seen = []

    def post_renew(server, token):
        seen.append((server, token))
        if error:
            raise error
        return answer

    return multica_auth.renew_token(config_path=config, post_renew=post_renew), seen


def _iso(at):
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_inside_the_window_the_token_is_extended_and_the_digest_says_so(config):
    new_expiry = NOW + timedelta(days=90)
    result, seen = _renew(config, {"expires_at": _iso(new_expiry), "renewed": True})
    assert seen == [("https://multica.invalid", FAKE_TOKEN)]
    assert result.state == "renewed" and result.expires_at == new_expiry
    level, line = multica_auth.renewal_finding(result, NOW)
    assert level == "info"
    assert line == "Multica 클러스터 토큰 자동 연장됨 — 새 만료 2027-03-29 16:00 KST"


@pytest.mark.parametrize("days_left", [8, 13, 30, 89])
def test_before_the_window_nothing_changes_and_the_digest_stays_quiet(config, days_left):
    # D-14..D-8 used to warn "replace before it expires"; the server renews it at D-7.
    result, _ = _renew(config, {"expires_at": _iso(NOW + timedelta(days=days_left)), "renewed": False})
    assert result.state == "not_due"
    assert multica_auth.renewal_finding(result, NOW) is None


def test_a_not_renewed_answer_inside_the_window_still_warns(config):
    # Should not happen (the server renews inside 7 days); if it does, say so.
    result, _ = _renew(config, {"expires_at": _iso(NOW + timedelta(days=5)), "renewed": False})
    level, line = multica_auth.renewal_finding(result, NOW)
    assert level == "warn" and "D-5" in line and "자동 연장이 되지 않고 있음" in line


def test_a_token_without_expiry_is_quiet(config):
    result, _ = _renew(config, {"expires_at": "", "renewed": False})
    assert result.state == "no_expiry"
    assert multica_auth.renewal_finding(result, NOW) is None


def test_the_clock_decides_the_window(config):
    expiry = datetime(2027, 1, 5, 9, 0, tzinfo=KST)
    result, _ = _renew(config, {"expires_at": _iso(expiry), "renewed": False})
    assert multica_auth.renewal_finding(result, datetime(2026, 12, 28, 9, 0, tzinfo=KST)) is None  # D-8
    level, line = multica_auth.renewal_finding(result, datetime(2027, 1, 2, 9, 0, tzinfo=KST))
    assert level == "alert" and "D-3" in line


def test_a_refused_token_is_red_and_carries_no_token(config):
    body = io.BytesIO(json.dumps({"error": "invalid token", "echo": FAKE_TOKEN}).encode())
    refused = urllib.error.HTTPError("https://multica.invalid/api/tokens/current/renew", 401,
                                     "Unauthorized", {}, body)
    result, _ = _renew(config, error=refused)
    assert result.state == "auth_failed" and result.detail == "HTTP 401"
    level, line = multica_auth.renewal_finding(result, NOW, lookup=lambda: pytest.fail("not asked"))
    assert level == "alert" and "연장 실패 (HTTP 401)" in line
    assert FAKE_TOKEN not in line and FAKE_TOKEN[:12] not in line


@pytest.mark.parametrize("error, detail", [
    (urllib.error.URLError("no route"), "URLError"),
    (urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(FAKE_TOKEN.encode())), "HTTP 503"),
    (ValueError("renew response is not an object"), "ValueError"),
])
def test_network_or_server_trouble_is_red_with_what_the_token_list_knows(config, error, detail):
    result, _ = _renew(config, error=error)
    assert result.state == "error" and result.detail == detail
    listed = multica_auth.TokenStatus("ok", expires_at=NOW + timedelta(days=10))
    level, line = multica_auth.renewal_finding(result, NOW, lookup=lambda: listed)
    assert level == "alert"
    assert line.startswith(f"Multica 토큰 연장 실패 ({detail}) · Multica 클러스터 토큰 만료 D-10")
    assert FAKE_TOKEN not in line


def test_an_unreadable_expiry_is_an_error(config):
    result, _ = _renew(config, {"expires_at": "soon", "renewed": True})
    assert result.state == "error"


def test_no_config_never_calls_the_server(tmp_path):
    result = multica_auth.renew_token(config_path=str(tmp_path / "absent.json"),
                                      post_renew=lambda s, t: pytest.fail("must not call"))
    assert result.state == "error"


def test_the_request_sends_the_token_only_as_a_bearer_header():
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            seen["body"] = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            reply = json.dumps({"expires_at": "2027-03-29T07:00:00Z", "renewed": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        data = multica_auth._post_renew(f"http://127.0.0.1:{server.server_port}", FAKE_TOKEN)
    finally:
        thread.join(5)
        server.server_close()
    assert seen == {"path": "/api/tokens/current/renew", "auth": f"Bearer {FAKE_TOKEN}", "body": b"{}"}
    assert data == {"expires_at": "2027-03-29T07:00:00Z", "renewed": True}


# --- the digest --------------------------------------------------------------


def _digest(monkeypatch, finding):
    monkeypatch.setattr(digest, "_fetch_state", lambda: {
        "mode": "etf_allocation", "cycle_count": 0, "last_tick_at": "-",
        "regime": {}, "portfolio": {}, "failures": {},
    })
    monkeypatch.setattr(digest, "_fetch_benchmark", lambda: None)
    monkeypatch.setattr(digest, "PROJECT", "")
    monkeypatch.setattr(digest, "OPS_CHECK_PROJECT", "")
    monkeypatch.setattr(digest, "multica_token_finding", lambda: finding)
    posted = []
    monkeypatch.setattr(digest, "_post_discord", lambda embeds: posted.append(embeds))
    assert digest.main() == 0
    return posted[0]


def test_digest_shows_an_extension_as_one_line_not_a_finding(monkeypatch):
    embeds = _digest(monkeypatch, ("info", "Multica 클러스터 토큰 자동 연장됨 — 새 만료 2027-03-29 16:00 KST"))
    assert "🔑 Multica 클러스터 토큰 자동 연장됨 — 새 만료 2027-03-29 16:00 KST" in embeds[0]["description"]
    assert not any("점검 항목" == e.get("title") and "연장됨" in e["description"] for e in embeds)


def test_digest_puts_a_failed_extension_under_alerts(monkeypatch):
    embeds = _digest(monkeypatch, ("alert", "Multica 토큰 연장 실패 (HTTP 401) — 서버가 토큰을 거절함"))
    assert embeds[0]["title"].startswith("🔴")
    assert "연장 실패 (HTTP 401)" in embeds[1]["description"]


def test_digest_renews_once_per_run(monkeypatch):
    calls = []
    monkeypatch.setattr(digest, "renew_token", lambda: calls.append(1) or multica_auth.RenewResult("not_due"))
    assert digest.multica_token_finding(NOW, renew=digest.renew_token) is None
    assert calls == [1]
