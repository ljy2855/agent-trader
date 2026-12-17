"""Paper-only ETF overlay books: dynamic cash, trend cap, drawdown alarm.

This module never places, cancels or changes an order and never reads or
writes the account or the order ledger. It imports nothing that talks to the
broker. Everything it knows comes in as closing prices and distributions the
caller passes, and everything it changes is the plain JSON state it returns.
``tests/test_etf_shadow.py`` pins that: importing it must not import the
order, ledger, watcher, client or account modules.

One *group* holds several *books* that see the same closes, the same costs
and the same settlement rules, so the live rule and the paper rules are
compared on one basis:

- ``base``  — the live rule: 47 % in each ETF, seed when empty, adjust only on
  calendar days 1–7 when a holding is 10 %p or more off its target.
- ``vol``   — dynamic cash: the equal-weight daily return of the two ETFs over
  the last 20 sessions, annualised (sample std × √252). Raw total target is
  12 % ÷ volatility, clipped to 20–94 %. The adopted total moves only when the
  raw target is 10 %p or more away, and then by at most 20 %p. Split evenly.
- ``trend`` — per ETF 47 %, or 23.5 % after two consecutive closes below the
  120-session moving average (back to 47 % after two consecutive closes above).
- ``dd``    — the account-drawdown defence of the earlier study (reference).
- ``combo`` — per ETF the smaller of the ``vol`` half and the ``trend`` cap.

A target decided at close *D* becomes orders for the next session and fills
only at that session's close. Planning sees close *D* and nothing later.
Fills are whole shares, buys carry a limit of the reference close + 1.5 %
rounded down to the 5-won ETF tick and are skipped if the close is above it.
Sale proceeds become usable two sessions later; distributions are credited on
the ex-date to the shares held the session before and paid on the pay date.
Commission and slippage are charged on every fill.

The drawdown alarm (``DrawdownAlarm``) is a report, not a signal: nothing in
this module or its callers turns it into an order.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from datetime import date
from statistics import fmean, stdev
from typing import Any, Iterable, Sequence

CODES: tuple[str, str] = ("069500", "133690")
NAMES = {"069500": "KODEX 200", "133690": "TIGER 미국나스닥100"}

BASE_WEIGHT = 0.47
VOL_TARGET = 0.12
VOL_WINDOW = 20
ANNUALISE = 252
MIN_TOTAL = 0.20
MAX_TOTAL = 0.94
ADOPT_BAND = 0.10
MAX_STEP = 0.20
MA_WINDOW = 120
TREND_WEAK = 0.235
REBALANCE_BAND = 0.10
MONTHLY_LAST_DAY = 7
COMMISSION = 0.00015
SLIPPAGE = 0.0006
SETTLEMENT_SESSIONS = 2
DD_CAUTION = -0.05
DD_ALERT = -0.08
DD_RECOVER = -0.04
EPS = 1e-12

MODES = {
    "base": "현행",
    "vol": "동적 현금",
    "trend": "추세 상한",
    "dd": "계좌 낙폭 방어",
    "combo": "변동성·추세 결합",
}
STATE_VERSION = 1


class ShadowDataError(ValueError):
    """Input the paper books cannot use. The state is left unchanged."""


# ---------------------------------------------------------------------------
# signals
# ---------------------------------------------------------------------------


def _valid_close(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def check_closes(closes: Sequence[Any]) -> list[int | float]:
    if len(closes) != len(CODES) or not all(_valid_close(c) for c in closes):
        raise ShadowDataError(f"두 ETF 종가가 모두 양수여야 함: {list(closes)!r}")
    return list(closes)


def new_signals() -> dict[str, Any]:
    return {"closes": [], "returns": [], "relative_sign": None, "trend": [BASE_WEIGHT, BASE_WEIGHT],
            "date": None}


def update_signals(signals: dict[str, Any], day: str, closes: Sequence[float]) -> dict[str, Any]:
    """Fold one close into the rolling indicators (in place) and return a snapshot.

    The moving-average comparison is exact: ``close × 120`` against the sum
    of the last 120 closes, so a close equal to its average is neither above
    nor below it.
    """

    closes = check_closes(closes)
    history = signals["closes"]
    if history:
        previous = history[-1]
        signals["returns"].append(fmean(c / p - 1 for c, p in zip(closes, previous)))
        del signals["returns"][:-VOL_WINDOW]
    history.append(list(closes))
    del history[:-MA_WINDOW]
    sign = None
    if len(history) == MA_WINDOW:
        sign = []
        for j in range(len(CODES)):
            total = sum(row[j] for row in history)
            diff = closes[j] * MA_WINDOW - total
            sign.append(0 if abs(diff) <= EPS * max(1.0, abs(total)) else (1 if diff > 0 else -1))
        prior = signals["relative_sign"]
        if prior is not None:
            for j, (now, before) in enumerate(zip(sign, prior)):
                if now < 0 and before < 0:
                    signals["trend"][j] = TREND_WEAK
                elif now > 0 and before > 0:
                    signals["trend"][j] = BASE_WEIGHT
    signals["relative_sign"] = sign
    signals["date"] = day
    return snapshot(signals)


def snapshot(signals: dict[str, Any]) -> dict[str, Any]:
    returns = signals["returns"]
    vol = stdev(returns) * math.sqrt(ANNUALISE) if len(returns) == VOL_WINDOW else None
    history = signals["closes"]
    ma = [sum(r[j] for r in history) / MA_WINDOW for j in range(len(CODES))] if len(history) == MA_WINDOW else None
    return {"date": signals["date"], "vol": vol, "raw_total": raw_total(vol), "ma120": ma,
            "relative_sign": signals["relative_sign"], "trend": list(signals["trend"]),
            "sessions_seen": len(history)}


def raw_total(vol: float | None) -> float | None:
    """12 % ÷ volatility, clipped. Zero volatility is the cap, unknown is None."""

    if vol is None or not math.isfinite(vol):
        return None
    if vol <= 0:
        return MAX_TOTAL
    return min(MAX_TOTAL, max(MIN_TOTAL, VOL_TARGET / vol))


def adopt_total(adopted: float, raw: float | None) -> float:
    if raw is None:
        return adopted
    delta = raw - adopted
    if abs(delta) >= ADOPT_BAND - EPS:
        return adopted + min(MAX_STEP, max(-MAX_STEP, delta))
    return adopted


def vol_thresholds(adopted: float) -> dict[str, float | None]:
    """Volatility levels at which the adopted total would next move."""

    up = adopted + ADOPT_BAND
    down = adopted - ADOPT_BAND
    return {
        "raise_if_vol_at_most": VOL_TARGET / up if up <= MAX_TOTAL + EPS else None,
        "cut_if_vol_at_least": VOL_TARGET / down if down >= MIN_TOTAL - EPS else None,
    }


# ---------------------------------------------------------------------------
# books
# ---------------------------------------------------------------------------


def new_book(mode: str, *, cash: float, shares: Sequence[int], closes: Sequence[float]) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"unknown paper mode {mode!r}")
    if not all(isinstance(q, int) and q >= 0 for q in shares) or len(shares) != len(CODES):
        raise ValueError("paper shares must be non-negative integers for both ETFs")
    if not (math.isfinite(cash) and cash >= 0):
        raise ValueError("paper cash must be finite and non-negative")
    closes = check_closes(closes)
    nav = cash + sum(q * p for q, p in zip(shares, closes))
    if nav <= 0:
        raise ValueError("paper book needs positive starting value")
    return {
        "mode": mode, "settled_cash": float(cash), "receivables": [], "shares": list(shares),
        "targets": [BASE_WEIGHT, BASE_WEIGHT], "vol_total": 2 * BASE_WEIGHT,
        "repeat": [False, False], "guarded": False, "cycle_peak": nav, "peak": nav, "nav": nav,
        "last_close": list(closes), "pending": None,
        "totals": {"fills": 0, "fee": 0.0, "slip": 0.0, "distributions": 0.0},
    }


def receivable_total(book: dict[str, Any]) -> float:
    return sum(r["amount"] for r in book["receivables"])


def _release(book: dict[str, Any], day: str) -> float:
    released = 0.0
    keep = []
    for item in book["receivables"]:
        if item["kind"] == "sale":
            item["sessions_left"] -= 1
            due = item["sessions_left"] <= 0
        else:
            due = item["pay_date"] <= day
        if due:
            released += item["amount"]
        else:
            keep.append(item)
    book["receivables"] = keep
    book["settled_cash"] += released
    return released


def _anticipated_release(book: dict[str, Any], next_session: str | None) -> float:
    total = 0.0
    for item in book["receivables"]:
        if item["kind"] == "sale" and item["sessions_left"] <= 1:
            total += item["amount"]
        elif item["kind"] == "distribution" and next_session and item["pay_date"] <= next_session:
            total += item["amount"]
    return total


def buy_limit(reference_close: float) -> int:
    """Reference close + 1.5 %, rounded down to the 5-won ETF tick."""

    return math.floor(reference_close * 1015 / 5000) * 5


def plan_orders(*, targets: Sequence[float], shares: Sequence[int], reference: Sequence[float], nav: float,
                available: float, monthly: bool, force: Sequence[bool], cost_rate: float) -> list[dict[str, Any]]:
    """Whole-share orders toward ``targets`` priced at the reference close.

    Every buy reserves cash (limit × (1 + costs)) before any fill is seen, in
    code order. Sales never fund same-session buys (T+2).
    """

    orders = []
    for j, code in enumerate(CODES):
        qty, px, weight = shares[j], reference[j], targets[j]
        current = qty * px / nav
        reason = "target" if force[j] else ("seed" if qty == 0 else "band")
        if not (force[j] or qty == 0 or (monthly and abs(weight - current) >= REBALANCE_BAND - EPS)):
            continue
        delta = math.floor(nav * weight / px + EPS) - qty
        if not delta:
            continue
        cap = buy_limit(px)
        if delta > 0:
            remaining = max(0.0, math.floor(nav * weight) - qty * px)
            unit = cap * (1 + cost_rate)
            wanted = min(delta, math.floor(remaining / unit))
            count = min(wanted, math.floor(max(0.0, available) / unit))
            available -= count * unit
        else:
            wanted = count = -delta
        orders.append({"code": code, "side": "buy" if delta > 0 else "sell", "reason": reason,
                       "desired_delta": delta, "wanted": wanted, "quantity": count,
                       "reference_close": px, "limit": cap if delta > 0 else None, "target": weight})
    return orders


def _decide(book: dict[str, Any], signal: dict[str, Any], reference_dd: float) -> dict[str, Any]:
    """Next targets from information at this close only. Returns the reasoning."""

    mode = book["mode"]
    before = list(book["targets"])
    note: dict[str, Any] = {"mode": mode}
    if mode in ("vol", "combo"):
        prior = book["vol_total"]
        book["vol_total"] = adopt_total(prior, signal["raw_total"])
        note.update(vol=signal["vol"], raw_total=signal["raw_total"], prior_total=prior,
                    adopted_total=book["vol_total"])
    if mode == "vol":
        book["targets"] = [book["vol_total"] / 2] * 2
    elif mode == "trend":
        book["targets"] = list(signal["trend"])
    elif mode == "combo":
        book["targets"] = [min(book["vol_total"] / 2, t) for t in signal["trend"]]
    elif mode == "dd":
        own = book["nav"] / book["cycle_peak"] - 1
        guarded = book["guarded"]
        if guarded:
            guarded = reference_dd < DD_RECOVER
        elif own <= DD_ALERT:
            guarded = True
        if book["guarded"] and not guarded:
            book["cycle_peak"] = book["nav"]
        book["guarded"] = guarded
        book["targets"] = [TREND_WEAK, TREND_WEAK] if guarded else [BASE_WEIGHT, BASE_WEIGHT]
        note.update(cycle_dd=own, reference_dd=reference_dd, guarded=guarded)
    if mode in ("trend", "combo"):
        note["trend"] = list(signal["trend"])
    note["changed"] = [abs(a - b) > EPS for a, b in zip(before, book["targets"])]
    note["targets"] = list(book["targets"])
    return note


def _plan_next(book: dict[str, Any], signal_day: str, next_session: str | None, cost_rate: float,
               force: Sequence[bool]) -> dict[str, Any]:
    available = book["settled_cash"] + _anticipated_release(book, next_session)
    monthly = bool(next_session) and int(next_session[8:10]) <= MONTHLY_LAST_DAY
    orders = plan_orders(targets=book["targets"], shares=book["shares"], reference=book["last_close"],
                         nav=book["nav"], available=available, monthly=monthly, force=force,
                         cost_rate=cost_rate)
    return {"signal_date": signal_day, "for_session": next_session, "force": list(force),
            "available": available, "orders": orders, "targets": list(book["targets"])}


def _execute(book: dict[str, Any], day: str, closes: Sequence[float], ex_rows: Iterable[dict[str, Any]],
             cost_multiple: float) -> dict[str, Any]:
    commission, slip = COMMISSION * cost_multiple, SLIPPAGE * cost_multiple
    rate = commission + slip
    old_nav = book["nav"]
    old_shares = list(book["shares"])
    previous = list(book["last_close"])
    released = _release(book, day)
    pending = book["pending"]
    replanned = False
    if pending is None or pending["for_session"] != day:
        # The session differs from the one assumed at the signal close (a
        # gap, or no calendar). Re-plan from the same close's information.
        force = pending["force"] if pending else list(book["repeat"])
        signal_day = pending["signal_date"] if pending else None
        targets = pending["targets"] if pending else book["targets"]
        monthly = int(day[8:10]) <= MONTHLY_LAST_DAY
        orders = plan_orders(targets=targets, shares=book["shares"], reference=previous, nav=book["nav"],
                             available=book["settled_cash"], monthly=monthly, force=force, cost_rate=rate)
        pending = {"signal_date": signal_day, "for_session": day, "orders": orders, "targets": targets,
                   "force": force, "available": book["settled_cash"]}
        replanned = True
    book["repeat"] = [False, False]
    credit = 0.0
    for row in ex_rows:
        j = CODES.index(row["code"])
        gross = row["per_share"] * old_shares[j]
        if gross:
            credit += gross
            book["receivables"].append({"kind": "distribution", "amount": gross, "pay_date": row["pay_date"],
                                        "code": row["code"]})
    fills = []
    fee = impact = 0.0
    for order in pending["orders"]:
        j = CODES.index(order["code"])
        buy = order["side"] == "buy"
        px = closes[j]
        qty = order["quantity"]
        blocked = buy and qty > 0 and px > order["limit"]
        filled = 0 if blocked else qty
        if order["reason"] == "target" and (blocked or qty < order["wanted"]):
            book["repeat"][j] = True
        gross = filled * px
        fee += gross * commission
        impact += gross * slip
        if filled:
            if buy:
                book["settled_cash"] -= gross * (1 + rate)
                book["shares"][j] += filled
            else:
                proceeds = gross * (1 - rate)
                book["receivables"].append({"kind": "sale", "amount": proceeds,
                                            "sessions_left": SETTLEMENT_SESSIONS, "code": order["code"]})
                book["shares"][j] -= filled
        status = ("limit" if blocked else "cash" if qty < order["wanted"]
                  else "whole_share" if not order["wanted"] else "filled")
        fills.append({**order, "signal_date": pending["signal_date"], "date": day, "close": px,
                      "filled": filled, "status": status, "fee": gross * commission, "slip": gross * slip})
    if book["settled_cash"] < -1e-6 or any(q < 0 for q in book["shares"]):
        raise AssertionError("paper book went negative")
    nav = book["settled_cash"] + receivable_total(book) + sum(q * p for q, p in zip(book["shares"], closes))
    move = sum(q * (new - old) for q, new, old in zip(old_shares, closes, previous))
    if abs(nav - (old_nav + move + credit - fee - impact)) > 1e-6 * max(1.0, abs(old_nav)):
        raise AssertionError("paper book value does not reconcile")
    book["nav"] = nav
    book["peak"] = max(book["peak"], nav)
    book["cycle_peak"] = max(book["cycle_peak"], nav)
    book["last_close"] = list(closes)
    totals = book["totals"]
    totals["fills"] += sum(1 for f in fills if f["filled"])
    totals["fee"] += fee
    totals["slip"] += impact
    totals["distributions"] += credit
    book["pending"] = None
    return {"fills": fills, "released": released, "credit": credit, "fee": fee, "slip": impact,
            "return": nav / old_nav - 1, "replanned": replanned}


def book_row(book: dict[str, Any], day: str) -> dict[str, Any]:
    nav = book["nav"]
    receivables = receivable_total(book)
    risk = [q * p / nav for q, p in zip(book["shares"], book["last_close"])]
    return {"date": day, "mode": book["mode"], "nav": nav, "dd": nav / book["peak"] - 1,
            "settled_cash": book["settled_cash"], "receivables": receivables,
            "cash_weight": (book["settled_cash"] + receivables) / nav, "risk_weight": sum(risk),
            "weights": risk, "shares": list(book["shares"]), "targets": list(book["targets"])}


# ---------------------------------------------------------------------------
# groups
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Distribution:
    code: str
    ex_date: str
    pay_date: str
    per_share: float


def new_group(*, modes: Sequence[str], day: str, closes: Sequence[float], cash: float, shares: Sequence[int],
              warmup: Iterable[tuple[str, Sequence[float]]] = (), next_session: str | None = None,
              cost_multiple: float = 1.0) -> dict[str, Any]:
    """Start every book with the same cash and shares at the close of ``day``.

    ``warmup`` are the closes before ``day`` (oldest first) that the
    indicators may learn from; nothing after ``day`` is accepted.
    """

    if "base" not in modes:
        raise ValueError("a paper group always carries the live rule (base) as its reference")
    signals = new_signals()
    for warm_day, warm_closes in warmup:
        if warm_day >= day:
            raise ShadowDataError(f"warm-up close {warm_day} is not before the start {day}")
        update_signals(signals, warm_day, warm_closes)
    signal = update_signals(signals, day, closes)
    group = {"version": STATE_VERSION, "kind": "etf_shadow", "start": day, "as_of": day,
             "cost_multiple": cost_multiple, "signals": signals,
             "books": {m: new_book(m, cash=cash, shares=shares, closes=closes) for m in modes},
             "decisions": {}, "alarm": DrawdownAlarm.new()}
    _signal_close(group, day, signal, next_session)
    DrawdownAlarm.update(group["alarm"], day, group["books"]["base"]["nav"])
    return group


def _signal_close(group: dict[str, Any], day: str, signal: dict[str, Any], next_session: str | None) -> None:
    books = group["books"]
    base = books["base"]
    reference_dd = base["nav"] / base["peak"] - 1
    rate = (COMMISSION + SLIPPAGE) * group["cost_multiple"]
    decisions = {}
    for book in books.values():
        note = _decide(book, signal, reference_dd)
        force = [a or b for a, b in zip(book["repeat"], note["changed"])]
        book["pending"] = _plan_next(book, day, next_session, rate, force)
        decisions[book["mode"]] = note
    group["decisions"] = decisions
    group["signal"] = signal


def advance(group: dict[str, Any], day: str, closes: Sequence[Any], *, distributions: Iterable[Distribution] = (),
            next_session: str | None = None, account_nav: float | None = None,
            account_flow: float = 0.0) -> dict[str, Any]:
    """Process one session close and return what happened. Pure: ``group`` is not modified.

    A day at or before ``as_of`` is a re-run and returns ``{"status": "already"}``
    with the group unchanged. Unusable closes raise ``ShadowDataError`` and
    change nothing.
    """

    if day <= group["as_of"]:
        return {"status": "already", "group": group, "day": day}
    closes = check_closes(closes)
    state = copy.deepcopy(group)
    ex_rows = [{"code": d.code, "per_share": d.per_share, "pay_date": d.pay_date}
               for d in distributions if d.ex_date == day]
    executions = {}
    for mode, book in state["books"].items():
        executions[mode] = _execute(book, day, closes, ex_rows, state["cost_multiple"])
    signal = update_signals(state["signals"], day, closes)
    _signal_close(state, day, signal, next_session)
    alarm_events = DrawdownAlarm.update(
        state["alarm"], day, account_nav if account_nav is not None else state["books"]["base"]["nav"],
        flow=account_flow,
    )
    state["as_of"] = day
    return {"status": "advanced", "group": state, "day": day, "executions": executions,
            "rows": {m: book_row(b, day) for m, b in state["books"].items()}, "alarm_events": alarm_events}


# ---------------------------------------------------------------------------
# drawdown alarm
# ---------------------------------------------------------------------------

LEVELS = {0: "정상", 1: "주의", 2: "경계"}
ANOMALY_MOVE = 0.15


class DrawdownAlarm:
    """Peak-to-date drawdown stages on a flow-adjusted unit value.

    Entering: −5 % → 주의, −8 % → 경계. A stage is held until the drawdown is
    back within −4 %, then it clears to 정상 (no step down from 경계 to 주의,
    so the level does not flap around a threshold). Deposits and withdrawals
    buy or redeem units at the day's pre-flow value, so they move neither the
    peak nor the drawdown. A day the value moves more than 15 % without a
    recorded flow is held out as a data anomaly until a second day confirms
    it. Events are emitted only on a change of stage and at most once per day.
    """

    @staticmethod
    def new() -> dict[str, Any]:
        return {"units": None, "unit_value": None, "peak_unit": None, "peak_date": None, "level": 0,
                "since": None, "last_date": None, "dd": 0.0, "events": [], "suspect": None}

    @staticmethod
    def update(alarm: dict[str, Any], day: str, nav: float | None, *, flow: float = 0.0) -> list[dict[str, Any]]:
        if alarm["last_date"] is not None and day <= alarm["last_date"]:
            return []
        if nav is None or not isinstance(nav, (int, float)) or not math.isfinite(nav) or nav <= 0 \
                or not math.isfinite(flow):
            alarm["last_date"] = day
            return [DrawdownAlarm._event(alarm, day, "data", "계좌 평가액 없음·비정상 — 단계 유지")]
        if alarm["units"] is None:
            alarm.update(units=nav / 1000.0, unit_value=1000.0, peak_unit=1000.0, peak_date=day,
                         last_date=day, dd=0.0)
            return []
        before = nav - flow
        if before <= 0:
            alarm["last_date"] = day
            return [DrawdownAlarm._event(alarm, day, "data", "입출금 반영 전 평가액이 0 이하 — 단계 유지")]
        unit = before / alarm["units"]
        move = unit / alarm["unit_value"] - 1
        if abs(move) > ANOMALY_MOVE and not flow:
            suspect = alarm["suspect"]
            if suspect is None or abs(unit / suspect["unit"] - 1) > 0.02:
                alarm["suspect"] = {"date": day, "unit": unit}
                alarm["last_date"] = day
                return [DrawdownAlarm._event(
                    alarm, day, "data", f"하루 {move * 100:+.1f}% 변동, 입출금 기록 없음 — 확인 전까지 단계 유지")]
        alarm["suspect"] = None
        alarm["units"] += flow / unit
        alarm["unit_value"] = unit
        if unit >= alarm["peak_unit"]:
            alarm["peak_unit"], alarm["peak_date"] = unit, day
        dd = unit / alarm["peak_unit"] - 1
        alarm["dd"] = dd
        alarm["last_date"] = day
        level = alarm["level"]
        new = level
        if dd <= DD_ALERT + EPS:
            new = 2
        elif dd <= DD_CAUTION + EPS and level == 0:
            new = 1
        elif level and dd > DD_RECOVER:
            new = 0
        if new == level:
            return []
        alarm["level"], alarm["since"] = new, day
        kind = "recover" if new == 0 else "enter"
        text = (f"{LEVELS[level]} 해제 — 고점 대비 {dd * 100:.2f}% (−4% 이내 회복)" if new == 0
                else f"{LEVELS[new]} 진입 — 고점({alarm['peak_date']}) 대비 {dd * 100:.2f}%")
        return [DrawdownAlarm._event(alarm, day, kind, text)]

    @staticmethod
    def _event(alarm: dict[str, Any], day: str, kind: str, text: str) -> dict[str, Any]:
        event = {"date": day, "kind": kind, "level": LEVELS[alarm["level"]], "text": text}
        if not any(e["date"] == day and e["kind"] == kind and e["text"] == text for e in alarm["events"]):
            alarm["events"].append(event)
            del alarm["events"][:-200]
        return event


def parse_day(value: str) -> str:
    return date.fromisoformat(value).isoformat()
