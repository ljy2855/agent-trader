"""A failed `multica` call is reported once and fails the Job — it is not "nothing today".

On 2026-12-29 the cluster's CLI login had expired. The pre-open gate failed
without a word, and the forwarder read every failed lookup as an empty result,
posted "the autopilot did not fire" and exited 0. These tests pin the fix for
every forwarder mode (pre-open, post-market with cleanup, post-close
--pick-tag) and for the gate, with the CLI's real sign-in error text.
"""

import importlib
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
fab = importlib.import_module("forward_autopilot_brief")
gate = importlib.import_module("autopilot_calendar_gate")
multica_auth = importlib.import_module("multica_auth")

KST = timezone(timedelta(hours=9))
# Built at run time so no token-shaped literal sits in the repository.
FAKE_TOKEN = "mul_" + "0" * 40
SIGNED_OUT = (
    "Your session has expired or you are not signed in. Run `multica login` to sign in again. "
    "On a self-hosted or non-OAuth setup, ask your administrator for valid credentials."
)
# A failure that carries something credential-shaped must not repeat it.
LEAKY = f"request failed: Authorization: Bearer {FAKE_TOKEN} (connection reset by peer)"

PRE_OPEN = [
    "forward_autopilot_brief", "--autopilot=autopilot-1", "--title-prefix=[Pre-open]",
    "--required-action=BRIEF_DONE", "--discord-title=Pre-Open Brief", "--poll-seconds=0",
]
POST_MARKET = [
    "forward_autopilot_brief", "--autopilot=autopilot-2", "--title-prefix=[Wrap]",
    "--required-action=WRAP_DONE", "--discord-title=Daily Wrap", "--poll-seconds=0",
    "--close-resolved",
]
POST_CLOSE = [
    "forward_autopilot_brief", "--autopilot=autopilot-check", "--title-prefix=[장후 점검]",
    "--required-action=CHECK_DONE", "--discord-title=장후 점검", "--pick-tag=CHECK_DONE",
    "--username=kiwoom 운영 점검", "--poll-seconds=0",
]


def _pin(monkeypatch, *parts):
    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            at = datetime(*parts, tzinfo=KST)
            return at.astimezone(tz) if tz else at

    monkeypatch.setattr(fab, "datetime", Pinned)


def _cli(monkeypatch, answer):
    """Route every multica call through ``answer(args) -> (rc, out, err)``; capture posts."""

    calls, posts = [], []

    def run(args):
        calls.append(args)
        return answer(args)

    monkeypatch.setattr(fab, "_run", run)
    monkeypatch.setattr(fab, "_send_payload", lambda payload, label: posts.append(payload))
    monkeypatch.setattr(fab.time, "sleep", lambda seconds: None)
    return calls, posts


def _text(payload):
    if "content" in payload:
        return payload["content"]
    return payload["embeds"][0]["description"]


def _signed_out(args):
    return 1, "", SIGNED_OUT


# --- forwarder ---------------------------------------------------------------

def test_pre_open_sign_in_failure_posts_once_and_fails(monkeypatch, capsys):
    _pin(monkeypatch, 2026, 12, 29, 8, 50)
    calls, posts = _cli(monkeypatch, _signed_out)
    monkeypatch.setattr(sys, "argv", PRE_OPEN)

    assert fab.main() == 1
    assert len(posts) == 1
    text = _text(posts[0])
    assert "Multica 조회 실패" in text and "로그인이 만료" in text
    assert "찾지 못했습니다" not in text  # not "the autopilot did not fire"
    assert posts[0]["embeds"][0]["color"] == fab.COLOR_ERROR
    # A sign-in failure does not fix itself: reported on the first call.
    assert calls == [["autopilot", "runs", "autopilot-1", "--output", "json", "--limit", "20"]]
    assert "Run `multica login`" not in text


def test_post_market_sign_in_failure_skips_the_cleanup(monkeypatch):
    _pin(monkeypatch, 2026, 12, 29, 15, 55)
    calls, posts = _cli(monkeypatch, _signed_out)
    monkeypatch.setattr(fab, "PROJECT", "project-1")
    monkeypatch.setattr(sys, "argv", POST_MARKET)

    assert fab.main() == 1
    assert len(posts) == 1 and "Daily Wrap" in _text(posts[0])
    assert not any(args[:2] == ["issue", "status"] for args in calls)


def test_post_close_sign_in_failure_posts_one_plain_message(monkeypatch):
    _pin(monkeypatch, 2026, 12, 29, 16, 35)
    calls, posts = _cli(monkeypatch, _signed_out)
    monkeypatch.setattr(sys, "argv", POST_CLOSE)

    assert fab.main() == 1
    assert len(posts) == 1
    assert posts[0]["username"] == "kiwoom 운영 점검"
    assert "Multica 조회 실패" in posts[0]["content"] and "로그인이 만료" in posts[0]["content"]
    # It did not sit in the poll loop until 17:25.
    assert len(calls) == 1


def test_post_close_dry_run_prints_the_failure_and_sends_nothing(monkeypatch, capsys):
    _pin(monkeypatch, 2026, 12, 29, 16, 35)
    _calls, posts = _cli(monkeypatch, _signed_out)
    monkeypatch.setattr(sys, "argv", [*POST_CLOSE, "--dry-run"])

    assert fab.main() == 1
    assert posts == []
    out = capsys.readouterr().out
    assert out.count("Multica 조회 실패") == 1 and "not sent" in out


def test_holiday_never_calls_multica_even_when_signed_out(monkeypatch):
    # 2026-12-25: the exchange is shut, so neither lookup nor message happens.
    for argv in (PRE_OPEN, POST_MARKET, POST_CLOSE):
        _pin(monkeypatch, 2026, 12, 25, 16, 35)
        calls, posts = _cli(monkeypatch, _signed_out)
        monkeypatch.setattr(sys, "argv", argv)
        assert fab.main() == 0
        assert calls == [] and posts == []


def test_other_failures_are_retried_then_reported_without_the_raw_error(monkeypatch, capsys):
    _pin(monkeypatch, 2026, 12, 29, 8, 50)
    calls, posts = _cli(monkeypatch, lambda args: (1, "", LEAKY))
    monkeypatch.setattr(sys, "argv", PRE_OPEN)

    assert fab.main() == 1
    assert len(calls) == 3  # three tries of the first lookup
    assert len(posts) == 1
    text = _text(posts[0])
    assert "로그인 오류는 아닙니다" in text
    assert FAKE_TOKEN not in text and "Bearer" not in text
    logs = capsys.readouterr()
    assert FAKE_TOKEN not in logs.err and FAKE_TOKEN not in logs.out
    assert "<redacted>" in logs.err


def test_a_blip_on_the_first_lookup_does_not_page(monkeypatch):
    _pin(monkeypatch, 2026, 12, 29, 8, 50)
    state = {"runs_calls": 0}

    def answer(args):
        if args[:2] == ["autopilot", "runs"]:
            state["runs_calls"] += 1
            if state["runs_calls"] == 1:
                return 1, "", "dial tcp: i/o timeout"
            return 0, json.dumps({"runs": [{"triggered_at": "2026-12-28T23:40:07Z", "issue_id": "i-1"}]}), ""
        if args[:2] == ["issue", "get"]:
            return 0, json.dumps({"id": "i-1", "title": "[Pre-open] 2026-12-29", "project_id": "p",
                                  "assignee_id": "agent-pm"}), ""
        if args[:2] == ["issue", "runs"]:
            return 0, json.dumps({"runs": [{"status": "completed", "completed_at": "2026-12-28T23:42:00Z",
                                            "started_at": "2026-12-28T23:40:10Z"}]}), ""
        if args[:3] == ["issue", "comment", "list"]:
            body = "브리프\n<!-- ACTION: BRIEF_DONE -->"
            return 0, json.dumps([{"author_id": "agent-pm", "content": body,
                                   "created_at": "2026-12-28T23:41:00Z"}], ensure_ascii=False), ""
        raise AssertionError(args)

    _calls, posts = _cli(monkeypatch, answer)
    monkeypatch.setattr(sys, "argv", PRE_OPEN)

    assert fab.main() == 0
    assert len(posts) == 1 and posts[0]["embeds"][0]["color"] == fab.COLOR_SUCCESS


def test_sign_in_failure_while_waiting_for_the_agent_is_a_lookup_failure(monkeypatch):
    # Today's issue was found, then the login stopped working mid-wait: that
    # is not "the agent did not answer in 420 s".
    _pin(monkeypatch, 2026, 12, 29, 8, 50)

    def answer(args):
        if args[:2] == ["autopilot", "runs"]:
            return 0, json.dumps({"runs": [{"triggered_at": "2026-12-28T23:40:07Z", "issue_id": "i-1"}]}), ""
        if args[:2] == ["issue", "get"]:
            return 0, json.dumps({"id": "i-1", "title": "[Pre-open] 2026-12-29"}), ""
        return _signed_out(args)

    _calls, posts = _cli(monkeypatch, answer)
    monkeypatch.setattr(sys, "argv", PRE_OPEN)

    assert fab.main() == 1
    assert len(posts) == 1
    assert "Multica 조회 실패" in _text(posts[0]) and "도착하지 않았습니다" not in _text(posts[0])


def test_post_close_keeps_polling_through_blips_and_reports_once_at_the_deadline(monkeypatch):
    # 17:30 is past the 17:25 deadline, so the loop runs once and gives up.
    _pin(monkeypatch, 2026, 12, 29, 17, 30)
    _calls, posts = _cli(monkeypatch, lambda args: (1, "", "503 Service Unavailable"))
    monkeypatch.setattr(sys, "argv", POST_CLOSE)

    assert fab.main() == 1
    assert len(posts) == 1 and "로그인 오류는 아닙니다" in posts[0]["content"]


# --- gate --------------------------------------------------------------------

def _gate_cli(monkeypatch, stderr):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(gate.subprocess, "run", run)
    return calls


def test_gate_sign_in_failure_names_the_login_and_fails(monkeypatch, capsys):
    calls = _gate_cli(monkeypatch, SIGNED_OUT)
    monkeypatch.setattr(sys, "argv", ["autopilot_calendar_gate", "--autopilot=pre", "--date=2026-12-29"])

    assert gate.main() == 1
    assert len(calls) == 1  # the status read, nothing triggered
    err = capsys.readouterr().err
    assert "로그인 만료로 보임" in err


def test_gate_never_logs_a_credential(monkeypatch, capsys):
    _gate_cli(monkeypatch, LEAKY)
    monkeypatch.setattr(sys, "argv", ["autopilot_calendar_gate", "--autopilot=pre", "--date=2026-12-29"])

    assert gate.main() == 1
    err = capsys.readouterr().err
    assert FAKE_TOKEN not in err and "<redacted>" in err
    assert "로그인 만료" not in err


def test_gate_on_a_holiday_calls_nothing_even_when_signed_out(monkeypatch):
    calls = _gate_cli(monkeypatch, SIGNED_OUT)
    monkeypatch.setattr(sys, "argv", ["autopilot_calendar_gate", "--autopilot=pre", "--date=2026-12-25"])

    assert gate.main() == 0
    assert calls == []


# --- shared helpers ----------------------------------------------------------

def test_redact_cuts_every_credential_shape():
    text = (f"user {FAKE_TOKEN} node mcn_abc123 run mat_xyz789 "
            "Bearer abc.def-ghi jwt eyJhbGciOi.eyJzdWIiOi.sig")
    out = multica_auth.redact(text)
    for secret in (FAKE_TOKEN, "mcn_abc123", "mat_xyz789", "abc.def-ghi", "eyJhbGciOi"):
        assert secret not in out


def test_sign_in_failures_are_told_apart_from_other_errors():
    assert multica_auth.looks_like_auth_failure(SIGNED_OUT)
    assert multica_auth.looks_like_auth_failure('GET /api/me returned 401: {"error":"invalid token"}')
    assert not multica_auth.looks_like_auth_failure("dial tcp: i/o timeout")
    assert not multica_auth.looks_like_auth_failure("503 Service Unavailable")
