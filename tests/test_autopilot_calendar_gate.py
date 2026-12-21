"""Calendar gate that fires the brief autopilots."""

import importlib
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "automation"))
gate = importlib.import_module("autopilot_calendar_gate")


class FakeMultica:
    def __init__(self, runs=(), fail=False, status="active"):
        self.runs = list(runs)
        self.fail = fail
        self.status = status
        self.triggered = []

    def __call__(self, *args):
        if self.fail:
            raise RuntimeError("boom")
        if args[:2] == ("autopilot", "get"):
            return {"autopilot": {"id": args[2], "status": self.status}, "triggers": []}
        if args[:2] == ("autopilot", "runs"):
            return {"runs": self.runs}
        if args[:2] == ("autopilot", "trigger"):
            self.triggered.append(args[2])
            return {"id": "run-1", "status": "running"}
        raise AssertionError(args)


def test_closures_come_from_the_krx_calendar():
    assert gate.closure(date(2026, 10, 5)) == "개천절 대체공휴일"
    assert gate.closure(date(2026, 10, 6)) is None
    # A special session trades; an uncertain day or an unsupported year is
    # not shut.
    assert gate.closure(date(2026, 11, 19)) is None
    assert gate.closure(date(2027, 1, 1)) == "신정"
    assert gate.closure(date(2027, 1, 4)) is None
    assert gate.closure(date(2028, 1, 3)) is None


def test_holiday_fires_nothing(monkeypatch):
    fake = FakeMultica()
    monkeypatch.setattr(gate, "_multica", fake)
    assert "휴장" in gate.fire("pre", date(2026, 10, 5))
    assert fake.triggered == []


def test_trading_day_fires_once(monkeypatch):
    fake = FakeMultica(runs=[{"source": "schedule", "triggered_at": "2026-10-01T23:40:07Z"}])
    monkeypatch.setattr(gate, "_multica", fake)
    # Yesterday's run (08:40 KST on 10-02) does not count for 10-06.
    assert "발화 —" in gate.fire("pre", date(2026, 10, 6))
    assert fake.triggered == ["pre"]


def test_a_run_already_triggered_today_is_not_repeated(monkeypatch):
    # 2026-10-05T23:40Z is 08:40 KST on 10-06.
    fake = FakeMultica(runs=[{"source": "manual", "triggered_at": "2026-10-05T23:40:03Z"}])
    monkeypatch.setattr(gate, "_multica", fake)
    assert "이미 실행됨" in gate.fire("pre", date(2026, 10, 6))
    assert fake.triggered == []


def test_dry_run_only_reports(monkeypatch):
    fake = FakeMultica()
    monkeypatch.setattr(gate, "_multica", fake)
    assert "dry-run" in gate.fire("pre", date(2026, 10, 6), dry_run=True)
    assert fake.triggered == []


def test_a_failed_multica_call_exits_non_zero(monkeypatch):
    monkeypatch.setattr(gate, "_multica", FakeMultica(fail=True))
    monkeypatch.setattr(sys, "argv", ["autopilot_calendar_gate", "--autopilot=pre", "--date=2026-10-06"])
    assert gate.main() == 1


def test_a_paused_autopilot_is_not_fired(monkeypatch):
    # Pausing the autopilot is the documented emergency stop for the briefs.
    fake = FakeMultica(status="paused")
    monkeypatch.setattr(gate, "_multica", fake)
    assert "paused" in gate.fire("pre", date(2026, 10, 6))
    assert fake.triggered == []


# --- --not-before-close-minutes (the post-close check's 16:30 / 17:30 slots) --

from datetime import datetime, timedelta, timezone  # noqa: E402

KST = timezone(timedelta(hours=9))


def _at(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=KST)


def test_regular_day_fires_at_1630_and_the_1730_slot_finds_the_run(monkeypatch):
    fake = FakeMultica()
    monkeypatch.setattr(gate, "_multica", fake)
    day = date(2026, 12, 22)
    msg = gate.fire("ap", day, not_before_close_minutes=60, now=_at(2026, 12, 22, 16, 30))
    assert fake.triggered == ["ap"] and "발화" in msg

    fake.runs = [{"triggered_at": "2026-12-22T07:30:05Z", "source": "manual"}]
    msg = gate.fire("ap", day, not_before_close_minutes=60, now=_at(2026, 12, 22, 17, 30))
    assert fake.triggered == ["ap"] and "이미 실행됨" in msg


def test_late_closing_day_skips_1630_and_fires_at_1730(monkeypatch):
    fake = FakeMultica()
    monkeypatch.setattr(gate, "_multica", fake)
    day = date(2026, 11, 19)  # CSAT day, close 16:30
    msg = gate.fire("ap", day, not_before_close_minutes=60, now=_at(2026, 11, 19, 16, 30))
    assert fake.triggered == [] and "17:30" in msg
    gate.fire("ap", day, not_before_close_minutes=60, now=_at(2026, 11, 19, 17, 30))
    assert fake.triggered == ["ap"]


def test_without_the_option_the_close_is_not_consulted(monkeypatch):
    fake = FakeMultica()
    monkeypatch.setattr(gate, "_multica", fake)
    gate.fire("ap", date(2026, 11, 19), now=_at(2026, 11, 19, 15, 40))
    assert fake.triggered == ["ap"]
