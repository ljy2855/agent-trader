#!/usr/bin/env python3
"""Fire a brief autopilot on days the exchange may open, and on no others.

The pre-open (08:40) and wrap (15:40) autopilots used to fire on Multica's
own weekday cron, which cannot express the exchange calendar: on the Chuseok
holidays both ran, opened issues and spent PM runs on a closed market. So the
schedule now lives in a CronJob that runs this script at those times. On a
known KRX closure it does nothing; otherwise it triggers the autopilot once.
An uncertain calendar day counts as open — the session may still run, and the
watcher keeps going on one too.

The post-close ops check (16:30, with a 17:30 slot in the same CronJob) passes
``--not-before-close-minutes 60``: on a regular day 16:30 is close + 60 and
fires, the 17:30 slot then finds today's run and does nothing; on a day whose
session closes late (the CSAT day, 16:30) the 16:30 slot is too early and the
17:30 slot fires.

Why not keep Multica's trigger and switch it off for the holiday: a schedule
trigger that is re-enabled after missing a slot fires the missed run within
seconds, even though the update reports a future ``next_run_at`` (checked on
2026-10-02 with a throwaway autopilot). Re-enabling on the morning after a
holiday would have run the holiday's brief and wrap at 08:30. The Multica
triggers therefore stay disabled; turning one back on fires once.

A paused autopilot is left alone. Its status is the operator's emergency stop
(``multica autopilot update <id> --status paused``), and a manual trigger is
not assumed to honour it, so this script checks it first.

Idempotent: if the autopilot already has a run triggered today (KST), nothing
is triggered — a Job retry, a manual re-run or a leftover Multica trigger can
not produce a second brief. Exits non-zero when a Multica call fails, so the
Job retries and the failure shows; a missing brief also surfaces in the 16:00
digest as an unconfirmed BRIEF_DONE / WRAP_DONE.

Who hears about a gate that fails for good: the forwarder that runs after it
(08:50, 15:55, 16:35). It finds no run today and, with the autopilot active,
posts that the gate failed and exits non-zero; when Multica itself cannot be
read it posts that instead. The gate posts nothing itself — it is retried
(``backoffLimit: 2``), so it would post up to three times and then once more
from the forwarder about the same fault. Its log line says whether the CLI
login looks expired, without the CLI's raw error.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone

# automation/ lands on sys.path[0], not the repo root — same shim as
# daily_ops_digest.py so `src.services` is importable.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from multica_auth import looks_like_auth_failure, redact  # noqa: E402
from src.services.krx_calendar import (  # noqa: E402
    DAY_CLOSED,
    KRX_SPECIAL_SESSIONS,
    krx_day_status,
)

KST = timezone(timedelta(hours=9))
MULTICA_BIN = os.environ.get("MULTICA_BIN", "multica")


def closure(day: date) -> str | None:
    """Why the exchange is shut on ``day``, or None when it is (or may be) open."""

    status = krx_day_status(day)
    return status.reason if status.state == DAY_CLOSED else None


REGULAR_CLOSE = time(15, 30)


def session_close(day: date) -> datetime:
    """When ``day``'s regular session closes (KST); 15:30 unless a special session says otherwise."""

    special = KRX_SPECIAL_SESSIONS.get(day)
    return datetime.combine(day, special.closes_at if special else REGULAR_CLOSE, KST)


def too_early(now: datetime, minutes: int) -> datetime | None:
    """The earliest allowed fire time when ``now`` is before close + ``minutes``, else None."""

    if minutes <= 0:
        return None
    earliest = session_close(now.date()) + timedelta(minutes=minutes)
    return earliest if now < earliest else None


def _multica(*args: str) -> object:
    proc = subprocess.run(
        [MULTICA_BIN, *args, "--output", "json"],
        capture_output=True, text=True, check=False, timeout=60,
    )
    if proc.returncode != 0:
        hint = " (Multica 로그인 만료로 보임 — 클러스터 토큰 교체 필요)" if looks_like_auth_failure(proc.stderr) else ""
        raise RuntimeError(f"multica {' '.join(args[:2])} failed{hint}: {redact(proc.stderr)}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def _kst_date(stamp: object) -> date | None:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(KST).date()
    except ValueError:
        return None


def status_of(autopilot_id: str) -> str | None:
    data = _multica("autopilot", "get", autopilot_id)
    data = data if isinstance(data, dict) else {}
    return (data.get("autopilot") or data).get("status")


def runs_on(autopilot_id: str, day: date) -> list[dict]:
    """The autopilot's runs triggered on ``day`` (KST), newest first."""

    data = _multica("autopilot", "runs", autopilot_id, "--limit", "20")
    runs = data if isinstance(data, list) else (data or {}).get("runs", [])
    return [
        run for run in runs
        if isinstance(run, dict) and _kst_date(run.get("triggered_at")) == day
    ]


def fire(autopilot_id: str, day: date, *, dry_run: bool = False,
         not_before_close_minutes: int = 0, now: datetime | None = None) -> str:
    """Trigger the autopilot for ``day`` unless that would be wrong; say what happened."""

    why_closed = closure(day)
    if why_closed:
        return f"{day} KRX 휴장({why_closed}) — {autopilot_id} 발화 안 함"
    earliest = too_early(now or datetime.now(KST), not_before_close_minutes)
    if earliest is not None:
        return (f"{day} {autopilot_id}: 마감 + {not_before_close_minutes}분({earliest:%H:%M}) 전 — "
                "발화 안 함 (뒤 슬롯이 발화)")
    status = status_of(autopilot_id)
    if status != "active":
        return f"{day} {autopilot_id}: 상태 {status} — 발화 안 함 (수동 정지 존중)"
    existing = runs_on(autopilot_id, day)
    if existing:
        first = existing[-1]
        return (
            f"{day} {autopilot_id}: 오늘 이미 실행됨 "
            f"({first.get('source')} {first.get('triggered_at')}) — 다시 발화하지 않음"
        )
    if dry_run:
        return f"{day} {autopilot_id}: 발화할 예정 (dry-run)"
    run = _multica("autopilot", "trigger", autopilot_id)
    run = run if isinstance(run, dict) else {}
    return f"{day} {autopilot_id}: 발화 — run {run.get('id')} {run.get('status')}"


def main() -> int:
    ap = argparse.ArgumentParser(prog="autopilot_calendar_gate", description=__doc__)
    ap.add_argument("--autopilot", required=True, help="발화할 autopilot id")
    ap.add_argument("--date", help="판정할 날짜 YYYY-MM-DD (기본 오늘, KST)")
    ap.add_argument("--dry-run", action="store_true", help="발화하지 않고 판정만 출력")
    ap.add_argument(
        "--not-before-close-minutes", type=int, default=0,
        help=("그날 정규장 마감 + N분 전이면 발화하지 않는다(장후 점검: 60). "
              "마감이 늦은 특별장 날은 같은 CronJob의 뒤 슬롯이 발화한다"),
    )
    args = ap.parse_args()
    day = date.fromisoformat(args.date) if args.date else datetime.now(KST).date()
    try:
        print(fire(args.autopilot, day, dry_run=args.dry_run,
                   not_before_close_minutes=args.not_before_close_minutes))
    except (RuntimeError, ValueError) as exc:
        print(f"{day} {args.autopilot}: 실패 — {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
