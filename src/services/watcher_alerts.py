"""When the watcher tells Discord its ticks keep failing, and when they stopped.

The "Watcher 연속 오류" alert used to go out on every failed tick once the
consecutive count reached the threshold, with no cooldown. On 2026-12-24 a
two-minute broker refusal (`인증에 실패했습니다[8004]`, 09:00:30-09:02:32 KST)
sent it four times and never said when it was over.

Three rules now:

* The alert counts ticks that *failed* — raised before the tick's back half
  (protective sells, stale-order cancels) could run. A tick that finished
  with a degraded read neither counts nor ends the run. The watcher's own
  `_api_failure_count` does count those, and the risk-manager health trigger
  reads it, so it is left alone; it was the alert's threshold that it skewed.
  The 09:00:00 tick is degraded every trading day (the index read is not
  complete at the open), so with it counted the alert fired on the second
  real failure after the open instead of the third.
* One alert per normalised error text per ten minutes. Repeats inside that
  window are counted and reported with the next alert of that text, or with
  the recovery notice. A different text alerts on its own. The window
  outlives a run, so a fault that keeps flapping does not page every time it
  comes back; if it stays, it alerts again when the window ends.
* The first clean tick after a run that alerted sends one recovery notice:
  how many ticks failed, from when to when.

State is process memory only; a restart starts with a clean slate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

ALERT_COOLDOWN = timedelta(minutes=10)
ALERT_TITLE = "Watcher 연속 오류"
RECOVERY_TITLE = "Watcher 연속 오류 회복"

# Parts of an error text that change from one occurrence of the same fault to
# the next: timestamps, clock times, order numbers, amounts. Short numbers --
# Kiwoom's 4-digit codes, HTTP statuses -- are kept, since 8004 and 8005 are
# different faults.
_VOLATILE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:?\d{2}|Z)?"
    r"|\b\d{1,2}:\d{2}:\d{2}\b"
    r"|\d{5,}"
)


def error_key(exc: BaseException) -> str:
    """The text two failures share when they are the same fault."""

    text = _VOLATILE.sub("#", f"{type(exc).__name__}: {exc}")
    return " ".join(text.split())[:200]


@dataclass
class _Run:
    started_at: datetime
    last_failed_at: datetime
    failed_ticks: int = 0
    degraded_ticks: int = 0
    alerted: bool = False


def _clock(at: datetime, ref: datetime) -> str:
    return at.strftime("%H:%M:%S" if at.date() == ref.date() else "%m/%d %H:%M:%S")


def _span(delta: timedelta) -> str:
    seconds = int(delta.total_seconds())
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}시간 {minutes}분"
    if minutes:
        return f"{minutes}분 {seconds}초"
    return f"{seconds}초"


class ConsecutiveErrorAlerts:
    """Decides what, if anything, to send after each tick."""

    def __init__(self, threshold: int, *, cooldown: timedelta = ALERT_COOLDOWN):
        self._threshold = max(int(threshold), 1)
        self._cooldown = cooldown
        self._run: _Run | None = None
        self._last_sent: dict[str, datetime] = {}
        self._held: dict[str, int] = {}

    @property
    def failed_ticks(self) -> int:
        return self._run.failed_ticks if self._run else 0

    def failed(self, exc: BaseException, now: datetime) -> tuple[str, str] | None:
        """A tick raised. Returns the (title, description) to send, if any."""

        run = self._run
        if run is None:
            run = self._run = _Run(started_at=now, last_failed_at=now)
        run.failed_ticks += 1
        run.last_failed_at = now
        if run.failed_ticks < self._threshold:
            return None

        key = error_key(exc)
        last = self._last_sent.get(key)
        if last is not None and now - last < self._cooldown:
            self._held[key] = self._held.get(key, 0) + 1
            return None

        self._last_sent[key] = now
        run.alerted = True
        lines = [
            f"연속 실패 {run.failed_ticks}회 ({_clock(run.started_at, now)}부터): {exc}"
        ]
        held = self._held.pop(key, 0)
        if held:
            lines.append(
                f"지난 경보({_clock(last, now)}) 뒤 같은 오류 {held}회는 쿨다운으로 알리지 않았습니다."
            )
        return ALERT_TITLE, "\n".join(lines)

    def completed(self, *, clean: bool, now: datetime) -> tuple[str, str] | None:
        """A tick finished. `clean` is False when one of its reads degraded."""

        run = self._run
        if run is None:
            return None
        if not clean:
            run.degraded_ticks += 1
            return None

        self._run = None
        if not run.alerted:
            return None
        lines = [
            f"실패 {run.failed_ticks}틱 · {_clock(run.started_at, now)} ~ "
            f"{_clock(run.last_failed_at, now)} "
            f"({_span(run.last_failed_at - run.started_at)}) · "
            f"{_clock(now, now)} 정상 틱"
        ]
        held = sum(self._held.values())
        self._held.clear()
        if held:
            lines.append(f"쿨다운으로 알리지 않은 실패 {held}회")
        if run.degraded_ticks:
            lines.append(f"그 사이 일부 조회만 실패한 틱 {run.degraded_ticks}개(경보 수에는 안 셈)")
        return RECOVERY_TITLE, "\n".join(lines)


__all__ = [
    "ALERT_COOLDOWN",
    "ALERT_TITLE",
    "RECOVERY_TITLE",
    "ConsecutiveErrorAlerts",
    "error_key",
]
