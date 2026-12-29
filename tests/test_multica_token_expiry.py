"""The daily digest warns before the cluster's Multica login token runs out.

A CLI login token lasts 90 days and nothing in the cluster renews it; on
2026-12-29 it expired and the pre-open brief was lost. The digest now reads the
token's own row from `GET /api/tokens` (matched by the 12-character prefix the
server keeps) and warns from 14 days left, more urgently from 7, alerts from 3
and once the server refuses it. A token without an expiry stays quiet.
"""

import importlib
import io
import json
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
multica_auth = importlib.import_module("multica_auth")
digest = importlib.import_module("daily_ops_digest")

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 29, 16, 0, tzinfo=KST)
FAKE_TOKEN = "mul_" + "1" * 40
OTHER_TOKEN = "mul_" + "2" * 40


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"server_url": "https://multica.invalid", "token": FAKE_TOKEN,
                                "workspace_id": "ws"}))
    monkeypatch.delenv("MULTICA_SERVER_URL", raising=False)
    return str(path)


def _rows(expires_at, *, prefix=None):
    """The token list as the server returns it: no token values, prefixes only."""

    return [
        {"name": "CLI (other)", "token_prefix": OTHER_TOKEN[:12], "expires_at": "2027-06-01T00:00:00Z"},
        {"name": "cluster", "token_prefix": prefix or FAKE_TOKEN[:12], "expires_at": expires_at,
         "created_at": "2026-09-30T00:00:00Z"},
    ]


def _status(config, rows=None, error=None):
    seen = {}

    def get_tokens(server, token):
        seen["server"], seen["token"] = server, token
        if error:
            raise error
        return rows

    status = multica_auth.token_expiry(config_path=config, get_tokens=get_tokens)
    return status, seen


def _finding(config, expires_at):
    status, _seen = _status(config, _rows(expires_at))
    return multica_auth.expiry_finding(status, NOW)


def test_the_token_finds_its_own_row_by_prefix(config):
    status, seen = _status(config, _rows("2027-03-28T12:24:07Z"))
    assert seen == {"server": "https://multica.invalid", "token": FAKE_TOKEN}
    assert status.state == "ok"
    assert status.expires_at == datetime(2027, 3, 28, 12, 24, 7, tzinfo=timezone.utc)


def test_more_than_two_weeks_left_is_quiet(config):
    assert _finding(config, "2027-01-20T07:00:00Z") is None


@pytest.mark.parametrize(
    ("days_left", "level", "words"),
    [
        (14, "warn", "만료 전에 교체"),
        (10, "warn", "만료 전에 교체"),
        (7, "warn", "이번 주 안에"),
        (4, "warn", "이번 주 안에"),
        (3, "alert", "오늘 새 토큰으로"),
        (1, "alert", "오늘 새 토큰으로"),
    ],
)
def test_warns_at_14_and_7_and_alerts_at_3_days(config, days_left, level, words):
    expires = (NOW + timedelta(days=days_left)).astimezone(timezone.utc)
    found = _finding(config, expires.isoformat().replace("+00:00", "Z"))
    assert found is not None
    assert found[0] == level and words in found[1] and f"D-{days_left}" in found[1]


def test_the_2026_12_28_expiry_reads_as_expired_the_next_day(config):
    level, line = _finding(config, "2026-12-28T08:53:52Z")
    assert level == "alert" and "만료됨" in line and "2026-12-28 17:53" in line


def test_a_token_without_expiry_stays_quiet(config):
    assert _finding(config, None) is None


def test_a_refused_token_is_a_failed_login(config):
    refused = urllib.error.HTTPError("https://multica.invalid/api/tokens", 401, "Unauthorized", {},
                                     io.BytesIO(b'{"error":"invalid token"}'))
    status, _seen = _status(config, error=refused)
    level, line = multica_auth.expiry_finding(status, NOW)
    assert status.state == "auth_failed"
    assert level == "alert" and "로그인 실패" in line


@pytest.mark.parametrize(
    "error",
    [urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO(b"")), urllib.error.URLError("no route")],
)
def test_a_server_or_network_error_is_a_warning(config, error):
    status, _seen = _status(config, error=error)
    level, line = multica_auth.expiry_finding(status, NOW)
    assert status.state == "error" and level == "warn" and "확인 실패" in line


def test_no_matching_row_is_a_warning_not_a_guess(config):
    status, _seen = _status(config, _rows("2027-01-02T00:00:00Z", prefix="mul_zzzzzzzz"))
    assert status.state == "unknown"
    assert multica_auth.expiry_finding(status, NOW)[0] == "warn"


def test_missing_config_or_token_is_a_warning(tmp_path):
    status = multica_auth.token_expiry(config_path=str(tmp_path / "absent.json"),
                                       get_tokens=lambda s, t: pytest.fail("must not call"))
    assert status.state == "error"
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    status = multica_auth.token_expiry(config_path=str(empty), get_tokens=lambda s, t: pytest.fail("x"))
    assert status.state == "error" and "토큰이 없음" in status.detail


def test_no_finding_ever_carries_the_token(config):
    refused = urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(FAKE_TOKEN.encode()))
    lines = [
        _finding(config, "2026-12-30T00:00:00Z"),
        multica_auth.expiry_finding(_status(config, error=refused)[0], NOW),
    ]
    for _level, line in lines:
        assert FAKE_TOKEN not in line and FAKE_TOKEN[:12] not in line


# --- the digest --------------------------------------------------------------

def _digest_main(monkeypatch, *, day, finding):
    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            at = day.replace(tzinfo=KST)
            return at.astimezone(tz) if tz else at

    monkeypatch.setattr(digest, "datetime", Pinned)
    monkeypatch.setattr(digest, "_fetch_state", lambda: {
        "mode": "etf_allocation", "cycle_count": 0, "last_tick_at": "2026-12-24T15:29:57+09:00",
        "regime": {}, "portfolio": {}, "failures": {},
    })
    monkeypatch.setattr(digest, "_fetch_benchmark", lambda: None)
    monkeypatch.setattr(digest, "_run", lambda args: (1, "", "signed out"))
    monkeypatch.setattr(digest, "multica_token_finding", lambda: finding)
    posted = []
    monkeypatch.setattr(digest, "_post_discord", lambda embeds: posted.append(embeds))
    assert digest.main() == 0
    return posted


def test_digest_on_a_holiday_still_reports_the_failed_login(monkeypatch):
    # 2026-12-25 is a KRX holiday: the trading checks are off, the token check is not.
    posted = _digest_main(monkeypatch, day=datetime(2026, 12, 25, 16, 0),
                          finding=("alert", "Multica 로그인 실패 (HTTP 401)"))
    assert len(posted) == 1
    head, items = posted[0][0], posted[0][1]
    assert head["title"].startswith("🔴")
    assert "Multica 로그인 실패" in items["description"]


def test_digest_lists_an_expiry_warning_on_a_trading_day(monkeypatch):
    posted = _digest_main(monkeypatch, day=datetime(2026, 12, 21, 16, 0),
                          finding=("warn", "Multica 클러스터 토큰 만료 D-7 (2026-12-28 17:53 KST)"))
    assert "D-7" in posted[0][1]["description"]


def test_digest_says_nothing_about_a_healthy_token(monkeypatch):
    posted = _digest_main(monkeypatch, day=datetime(2026, 12, 25, 16, 0), finding=None)
    assert "Multica" not in json.dumps(posted, ensure_ascii=False)


def test_digest_with_the_watcher_down_still_carries_the_token_line(monkeypatch):
    monkeypatch.setattr(digest, "_fetch_state", lambda: None)
    monkeypatch.setattr(digest, "multica_token_finding", lambda: ("alert", "Multica 로그인 실패 (HTTP 401)"))
    posted = []
    monkeypatch.setattr(digest, "_post_discord", lambda embeds: posted.append(embeds))
    assert digest.main() == 0
    assert "Multica 로그인 실패" in posted[0][0]["description"]


def test_a_lookup_that_raises_does_not_stop_the_digest():
    def boom():
        raise RuntimeError("unexpected")

    failed = multica_auth.RenewResult("error", detail="URLError")
    level, line = digest.multica_token_finding(NOW, renew=lambda: failed, lookup=boom)
    assert level == "alert" and "연장 실패 (URLError)" in line and "확인 실패 — RuntimeError" in line
    level, line = digest.multica_token_finding(NOW, renew=boom)
    assert level == "alert" and "연장 실패 — RuntimeError" in line
