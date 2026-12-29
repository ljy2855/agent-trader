"""The consecutive-error alert: one per fault per ten minutes, then a recovery."""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

alerts_module = importlib.import_module("src.services.watcher_alerts")
watcher_tests = importlib.import_module("tests.test_watcher")

ConsecutiveErrorAlerts = alerts_module.ConsecutiveErrorAlerts
error_key = alerts_module.error_key
KST = watcher_tests.KST

OPEN = datetime(2026, 12, 24, 9, 0, 30, tzinfo=KST)
TICK = timedelta(seconds=30)
REFUSED = ValueError("ETF 배분을 위한 계좌 조회 불완전 — 인증에 실패했습니다[8004]")


def _at(n: int) -> datetime:
    return OPEN + n * TICK


# -- the decision on its own -------------------------------------------------


def test_five_failed_ticks_alert_once_and_recover_once():
    """12/24: five refusals sent four alerts and no word when they ended."""

    alerts = ConsecutiveErrorAlerts(3)
    sent = [alerts.failed(REFUSED, _at(n)) for n in range(5)]
    recovery = alerts.completed(clean=True, now=_at(5))

    assert [s for s in sent if s] == [
        ("Watcher 연속 오류",
         "연속 실패 3회 (09:00:30부터): " + str(REFUSED)),
    ]
    title, body = recovery
    assert title == "Watcher 연속 오류 회복"
    assert body.splitlines() == [
        "실패 5틱 · 09:00:30 ~ 09:02:30 (2분 0초) · 09:03:00 정상 틱",
        "쿨다운으로 알리지 않은 실패 2회",
    ]
    assert alerts.completed(clean=True, now=_at(6)) is None


def test_a_run_past_ten_minutes_alerts_again_with_the_count_it_held():
    alerts = ConsecutiveErrorAlerts(3)
    sent = [(n, alerts.failed(REFUSED, _at(n))) for n in range(25)]
    fired = [(n, s) for n, s in sent if s]

    # 3rd failure at 09:01:30; ten minutes later is the 23rd (09:11:30).
    assert [n for n, _ in fired] == [2, 22]
    assert fired[1][1][1].splitlines() == [
        "연속 실패 23회 (09:00:30부터): " + str(REFUSED),
        "지난 경보(09:01:30) 뒤 같은 오류 19회는 쿨다운으로 알리지 않았습니다.",
    ]
    _, body = alerts.completed(clean=True, now=_at(25))
    assert "쿨다운으로 알리지 않은 실패 2회" in body


def test_a_different_error_alerts_on_its_own():
    alerts = ConsecutiveErrorAlerts(3)
    other = RuntimeError("시세 조회 실패 HTTP 429")
    sent = [alerts.failed(REFUSED, _at(n)) for n in range(3)]
    sent.append(alerts.failed(other, _at(3)))
    sent.append(alerts.failed(REFUSED, _at(4)))
    sent.append(alerts.failed(other, _at(5)))

    titles = [s[1].split(": ", 1)[1] if s else None for s in sent]
    assert titles == [None, None, str(REFUSED), str(other), None, None]


def test_the_same_fault_keeps_its_key_when_only_numbers_move():
    a = ValueError("주문 0012345 체결 확인 실패 at 2026-12-24T09:00:30+09:00")
    b = ValueError("주문 0067890 체결 확인 실패 at 2026-12-24T09:01:01+09:00")
    assert error_key(a) == error_key(b)
    # Kiwoom's short codes are distinct faults and stay apart.
    assert error_key(ValueError("[8004]")) != error_key(ValueError("[8005]"))
    assert error_key(ValueError("x")) != error_key(RuntimeError("x"))


def test_degraded_ticks_neither_count_nor_end_the_run():
    """The open's degraded tick no longer lowers the threshold by one."""

    alerts = ConsecutiveErrorAlerts(3)
    assert alerts.completed(clean=False, now=_at(-1)) is None  # 09:00:00
    assert alerts.failed(REFUSED, _at(0)) is None
    assert alerts.failed(REFUSED, _at(1)) is None  # was the alert before
    assert alerts.completed(clean=False, now=_at(2)) is None
    assert alerts.failed(REFUSED, _at(3)) is not None
    _, body = alerts.completed(clean=True, now=_at(4))
    assert body.splitlines()[-1] == "그 사이 일부 조회만 실패한 틱 1개(경보 수에는 안 셈)"


def test_a_short_run_ends_without_a_recovery_notice():
    alerts = ConsecutiveErrorAlerts(3)
    alerts.failed(REFUSED, _at(0))
    alerts.failed(REFUSED, _at(1))
    assert alerts.completed(clean=True, now=_at(2)) is None
    # And the next run starts its count from scratch.
    assert alerts.failed(REFUSED, _at(3)) is None


def test_a_fault_that_flaps_back_inside_the_window_stays_quiet_until_it_ends():
    alerts = ConsecutiveErrorAlerts(3)
    for n in range(3):
        alerts.failed(REFUSED, _at(n))
    assert alerts.completed(clean=True, now=_at(3)) is not None
    # Back two minutes later for three ticks: held, and no recovery either.
    later = [alerts.failed(REFUSED, _at(n)) for n in range(7, 10)]
    assert later == [None, None, None]
    assert alerts.completed(clean=True, now=_at(10)) is None
    # Past the window it alerts again, carrying what it held.
    for n in range(30, 32):
        assert alerts.failed(REFUSED, _at(n)) is None
    _, body = alerts.failed(REFUSED, _at(32))
    assert "같은 오류 1회는 쿨다운으로" in body


# -- through the watcher loop ------------------------------------------------


def _drive(script):
    """Run the watcher loop over `script`, one entry per 30-second tick.

    An entry is an exception to raise, "degraded" for a tick that finishes
    with a broken read, or None for a clean tick.
    """

    clock = [datetime(2026, 12, 24, 9, 0, 0, tzinfo=KST)]
    w = watcher_tests._build_watcher(config=watcher_tests._config(api_failure_threshold=3))
    w._market_session_status = (
        lambda now=None: watcher_tests.watcher_module.krx_regular_session_status(clock[0])
    )
    w._persist_state = lambda: None
    steps = iter(script)

    async def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    async def tick(*, now=None):
        try:
            step = next(steps)
        except StopIteration:
            w.stop()
            return
        if isinstance(step, Exception):
            w._api_failure_count += 1
            raise step
        w._api_failure_count = w._api_failure_count + 1 if step == "degraded" else 0

    w._sleep_with_stop = sleep
    w._tick = tick
    asyncio.run(w.run())
    return [c for c in w._notifier.calls if c[1].startswith("Watcher 연속")]


def test_the_loop_sends_one_alert_and_one_recovery_for_the_12_24_run():
    calls = _drive(["degraded"] + [REFUSED] * 5 + [None, None])

    assert [(kind, title) for kind, title, _ in calls] == [
        ("error", "Watcher 연속 오류"),
        ("success", "Watcher 연속 오류 회복"),
    ]
    # The open's degraded tick is not one of the three: the alert is the
    # third refusal (09:01:30), not the second.
    assert calls[0][2].startswith("연속 실패 3회 (09:00:30부터)")
    assert calls[1][2].startswith("실패 5틱 · 09:00:30 ~ 09:02:30")


def test_the_loop_survives_a_notifier_that_raises():
    clock = [datetime(2026, 12, 24, 9, 0, 0, tzinfo=KST)]
    w = watcher_tests._build_watcher(config=watcher_tests._config(api_failure_threshold=1))
    w._market_session_status = (
        lambda now=None: watcher_tests.watcher_module.krx_regular_session_status(clock[0])
    )
    w._persist_state = lambda: None
    ticks = []

    class Exploding(watcher_tests.StubNotifier):
        async def error(self, title, description):
            raise RuntimeError("webhook down")

    w._notifier = Exploding()

    async def sleep(seconds):
        clock[0] += timedelta(seconds=seconds)

    async def tick(*, now=None):
        ticks.append(now)
        if len(ticks) == 1:
            raise REFUSED
        w.stop()

    w._sleep_with_stop = sleep
    w._tick = tick
    asyncio.run(w.run())
    assert len(ticks) == 2
