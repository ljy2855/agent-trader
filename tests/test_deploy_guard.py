"""The deploy job's market-hours guard (.github/scripts/deploy_guard.py)."""

from __future__ import annotations

import importlib.util
from datetime import datetime, time
from pathlib import Path

import pytest

from src.services import krx_calendar

_PATH = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "deploy_guard.py"
_spec = importlib.util.spec_from_file_location("deploy_guard", _PATH)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

TRADING_DAY = "2026-12-07"  # Monday, verified trading day
HOLIDAY = "2026-12-25"
SATURDAY = "2026-12-05"


def allowed(stamp: str, targets: str = "all", force: bool = False) -> bool:
    return guard.verdict(datetime.fromisoformat(f"{stamp}+09:00"), targets, force)[0]


@pytest.mark.parametrize(
    "clock, expected",
    [
        ("08:29", True),
        ("08:30", False),
        ("12:00", False),
        ("15:30", False),
        ("16:10", False),
        ("16:30", False),  # the daily ops check reads the watcher's log of the day
        ("17:29", False),
        ("17:30", True),
        ("23:00", True),
    ],
)
def test_trading_day_window_is_0830_to_1730(clock: str, expected: bool) -> None:
    assert allowed(f"{TRADING_DAY}T{clock}") is expected


@pytest.mark.parametrize("clock, expected", [("16:30", False), ("17:29", False), ("17:30", True)])
def test_watcher_recheck_uses_the_same_window(clock: str, expected: bool) -> None:
    # deploy_rollout.sh runs `deploy_guard.py --targets watcher` right before the restart.
    stamp = f"{TRADING_DAY}T{clock}+09:00"
    assert (guard.main(["--targets", "watcher", "--at", stamp]) == 0) is expected


@pytest.mark.parametrize("day", [SATURDAY, HOLIDAY])
def test_closed_days_are_open_for_deploys(day: str) -> None:
    assert allowed(f"{day}T11:00")


@pytest.mark.parametrize("clock", ["11:00", "17:00"])
def test_force_lets_only_an_mcp_deploy_through(clock: str) -> None:
    assert allowed(f"{TRADING_DAY}T{clock}", targets="mcp", force=True)
    assert not allowed(f"{TRADING_DAY}T{clock}", targets="all", force=True)
    assert not allowed(f"{TRADING_DAY}T{clock}", targets="watcher", force=True)
    assert not allowed(f"{TRADING_DAY}T{clock}", targets="mcp", force=False)


def test_late_special_session_blocks_until_two_hours_after_its_close(monkeypatch) -> None:
    # The CSAT day closes at 16:30; the post-close check fires from the 17:30
    # slot then, so a deploy at 17:30 would restart the watcher under it.
    day = datetime.fromisoformat(f"{TRADING_DAY}T00:00").date()
    monkeypatch.setitem(
        krx_calendar.KRX_SPECIAL_SESSIONS,
        day,
        krx_calendar.KrxSessionHours(time(10, 0), time(16, 30), "test late session"),
    )
    assert not allowed(f"{TRADING_DAY}T08:30")
    assert not allowed(f"{TRADING_DAY}T17:30")
    assert not allowed(f"{TRADING_DAY}T18:29")
    assert allowed(f"{TRADING_DAY}T18:30")


def test_session_closing_at_1700_blocks_until_1900(monkeypatch) -> None:
    day = datetime.fromisoformat(f"{TRADING_DAY}T00:00").date()
    monkeypatch.setitem(
        krx_calendar.KRX_SPECIAL_SESSIONS,
        day,
        krx_calendar.KrxSessionHours(time(10, 0), time(17, 0), "test later session"),
    )
    assert not allowed(f"{TRADING_DAY}T18:59")
    assert allowed(f"{TRADING_DAY}T19:00")


def test_early_closing_session_still_blocks_until_1730(monkeypatch) -> None:
    day = datetime.fromisoformat(f"{TRADING_DAY}T00:00").date()
    monkeypatch.setitem(
        krx_calendar.KRX_SPECIAL_SESSIONS,
        day,
        krx_calendar.KrxSessionHours(time(9, 0), time(13, 0), "test short session"),
    )
    assert not allowed(f"{TRADING_DAY}T17:29")
    assert allowed(f"{TRADING_DAY}T17:30")


def test_uncertain_weekday_uses_the_widest_window(monkeypatch) -> None:
    day = datetime.fromisoformat(f"{TRADING_DAY}T00:00").date()
    monkeypatch.setitem(krx_calendar.KRX_UNCERTAIN_SESSION_DATES, day, "test uncertain")
    assert allowed(f"{TRADING_DAY}T07:59")
    assert not allowed(f"{TRADING_DAY}T08:00")
    assert not allowed(f"{TRADING_DAY}T17:29")
    assert allowed(f"{TRADING_DAY}T17:30")


def test_cli_exit_codes() -> None:
    assert guard.main(["--targets", "all", "--at", f"{TRADING_DAY}T10:00+09:00"]) == guard.REFUSED
    assert guard.main(["--targets", "all", "--at", f"{SATURDAY}T10:00+09:00"]) == 0
    assert guard.main(["--targets", "mcp", "--force", "--at", f"{TRADING_DAY}T10:00+09:00"]) == 0
