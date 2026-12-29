"""Refuse a production deploy while the KRX market needs the trading workloads.

The deploy job runs this after the owner approves it and again right before the
watcher restarts, because approval can come hours after the push. Trading days
come from ``src/services/krx_calendar.py``, the same calendar the watcher uses.

Window (KST) on a trading day: from 30 minutes before the open (08:30 at the
latest) to two hours after the close, and never before 17:30: 17:30 on a
regular day, 18:30 when a special session closes at 16:30. The end is past the
post-close ops check, which starts an hour after the close (16:30 on a regular
day, the 17:30 slot on a late-closing one) and reads the watcher's log of the
day first: a watcher restart before it would leave that check with no log of
the session. A weekday the calendar cannot vouch for
(``uncertain``: an unsupported year or an unverified special session) is
treated as a trading day with the widest window, 08:00-17:30.

``--force`` lets an MCP-only deploy through the window. It never applies to the
watcher, which must not restart during a session.

Exit status: 0 allowed, 3 refused, anything else an error. Stdlib only, so it
runs on the bare runner image.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.services import krx_calendar  # noqa: E402

KST = timezone(timedelta(hours=9))
DEFAULT_OPEN, DEFAULT_CLOSE = time(9, 0), time(15, 30)
LEAD, TAIL = timedelta(minutes=30), timedelta(hours=2)
LATEST_START, EARLIEST_END = time(8, 30), time(17, 30)
UNCERTAIN_WINDOW = (time(8, 0), EARLIEST_END)
REFUSED = 3


def blocked_window(now: datetime) -> tuple[time, time, str] | None:
    """The KST window during which deploys are refused on ``now``'s date."""

    day = krx_calendar.krx_day_status(now.date())
    if day.state == krx_calendar.DAY_CLOSED:
        return None
    if day.state == krx_calendar.DAY_UNCERTAIN:
        return (*UNCERTAIN_WINDOW, f"calendar uncertain: {day.reason}")
    special = krx_calendar.KRX_SPECIAL_SESSIONS.get(now.date())
    opens = special.opens_at if special else DEFAULT_OPEN
    closes = special.closes_at if special else DEFAULT_CLOSE
    start = (datetime.combine(now.date(), opens) - LEAD).time()
    end = (datetime.combine(now.date(), closes) + TAIL).time()
    return min(start, LATEST_START), max(end, EARLIEST_END), day.reason


def verdict(now: datetime, targets: str, force: bool) -> tuple[bool, str]:
    now = now.astimezone(KST)
    window = blocked_window(now)
    stamp = now.strftime("%Y-%m-%d %H:%M KST")
    if window is None:
        return True, f"{stamp}: not a KRX trading day, deploy allowed"
    start, end, reason = window
    span = f"{start:%H:%M}-{end:%H:%M}"
    if not start <= now.time().replace(tzinfo=None) < end:
        return True, f"{stamp}: outside the {span} trading-day window ({reason}), deploy allowed"
    if force and targets == "mcp":
        return True, f"{stamp}: inside {span} ({reason}) but forced for an MCP-only deploy"
    hint = "" if targets != "mcp" else "; a manual dispatch with force=true may deploy MCP only"
    return False, f"{stamp}: inside the {span} trading-day window ({reason}), deploy refused{hint}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--targets", choices=("all", "mcp", "watcher"), required=True)
    parser.add_argument("--force", action="store_true", help="MCP-only override for the window")
    parser.add_argument("--at", help="ISO timestamp to evaluate instead of now (for checks)")
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.at) if args.at else datetime.now(KST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    allowed, message = verdict(now, args.targets, args.force)
    print(message if allowed else f"::error title=market-hours guard::{message}")
    return 0 if allowed else REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
