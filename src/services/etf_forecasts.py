"""Score timestamped pre-open forecasts of the ETF basket's close-to-close direction."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from math import isfinite
import re

from .etf_allocation import KST, TARGETS, TARGET_PCT
from .krx_calendar import DAY_UNCERTAIN, krx_day_status, krx_regular_session_status

WINDOW = 20
_PROBABILITY = re.compile(r"^ETF_UP_PROB=([0-9]{1,3})[ \t]*$", re.MULTILINE)


def timestamp(value) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp.astimezone(KST) if stamp.tzinfo else None


def completed_sessions(now: datetime, first: date) -> list[date]:
    """Two windows of reference closes plus the base for the first return."""
    now = now.astimezone(KST)
    day = now.date()
    if day < first:
        return []
    sessions = []
    while len(sessions) < 2 * WINDOW + 1:
        status = krx_day_status(day)
        if status.state == DAY_UNCERTAIN:
            if day >= first:
                raise ValueError(f"{day} 거래일·마감 시각 미확인")
            break
        if status.is_trading_day:
            close = krx_regular_session_status(datetime.combine(day, time.min, KST)).closes_at
            if now >= datetime.combine(day, close, KST):
                sessions.append(day)
        day -= timedelta(days=1)
    return sessions[::-1]


def read_forecast(day: date, run: dict, comments: list[dict]) -> dict:
    # The first finished brief from this exact autopilot task is the forecast.
    # Reject later edits even when they keep the original creation time.
    opened = krx_regular_session_status(datetime.combine(day, time.min, KST)).opens_at
    candidates = []
    for row in comments:
        if (not run.get("task_id") or row.get("source_task_id") != run["task_id"]
                or row.get("author_type") != "agent" or row.get("type") != "comment"):
            continue
        content = row.get("content") or ""
        created = timestamp(row.get("created_at"))
        if created and created.date() == day and "<!-- ACTION: BRIEF_DONE -->" in content:
            candidates.append((created, row))
    if not opened or not candidates:
        return {"status": "missing_brief"}
    created, row = min(candidates, key=lambda pair: (pair[0], str(pair[1].get("id"))))
    if (created >= datetime.combine(day, opened, KST) or row.get("revision") != 1
            or timestamp(row.get("updated_at")) != created):
        return {"status": "late_or_edited"}
    values = _PROBABILITY.findall(row["content"])
    if row["content"].count("ETF_UP_PROB=") != 1 or len(values) != 1 or int(values[0]) > 100:
        return {"status": "missing_probability"}
    return {"status": "recorded", "probability_up_pct": int(values[0]),
            "issued_at": created.isoformat(), "issue_id": run["issue_id"]}


def score_forecasts(sessions, days, forecasts, closes) -> dict:
    changes = {}
    for previous, day in zip(sessions, sessions[1:]):
        change = 0.0
        for code in TARGETS:
            prices = closes.get(code, {})
            p0, p1 = prices.get(previous.isoformat()), prices.get(day.isoformat())
            if not all(isinstance(p, (float, int)) and isfinite(p) and p > 0 for p in (p0, p1)):
                break
            change += TARGET_PCT * (p1 - p0) / p0
        else:
            changes[day] = change

    rows, scores, references = [], [], []
    for day in days:
        row = {"date": day.isoformat(), **forecasts.get(day, {"status": "missing_brief"})}
        rows.append(row)
        if day in changes:
            row["basket_return_pct"] = round(changes[day], 4)
        if row["status"] != "recorded":
            continue
        i = sessions.index(day)
        prior = sessions[max(0, i - WINDOW):i]
        if day not in changes or len(prior) != WINDOW or any(d not in changes for d in prior):
            row["status"] = "missing_closes"
            continue
        reference = sum(changes[d] > 0 for d in prior) / WINDOW
        outcome = int(changes[day] > 0)
        score = (row["probability_up_pct"] / 100 - outcome) ** 2
        baseline = (reference - outcome) ** 2
        scores.append(score)
        references.append(baseline)
        row.update(status="scored", up=outcome, prior_up_pct=round(reference * 100),
                   brier=round(score, 4), reference_brier=round(baseline, 4))
    return {"available": True, "expected_sessions": len(rows), "scored_sessions": len(scores),
            "mean_brier": round(sum(scores) / len(scores), 4) if scores else None,
            "mean_reference_brier": round(sum(references) / len(scores), 4) if scores else None,
            "sessions": rows}
