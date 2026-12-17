"""Replay the paper ETF books over a price history and compare them.

Usage (prices and distributions are local files; nothing is fetched)::

    python -m backtest.etf_overlay --prices prices.csv --distributions dist.csv \
        --out output/etf-overlay [--capital C] [--recent-start D --recent-cash C --recent-shares N,M]

``prices.csv`` has ``date,069500,133690`` (unadjusted closes, oldest first).
``dist.csv`` has ``code,ex_date,record_date,pay_date,per_share_krw``.

Every book runs through ``src.services.etf_shadow``, the same code the daily
paper run uses, so the backtest and the daily report cannot drift apart. The
rules and windows were fixed before the combined rule was ever run; see the
module docstring of ``etf_shadow``. Results are in-sample history, not a
forecast, and are pre-tax.
"""

from __future__ import annotations

import argparse
import csv
import math
from collections import defaultdict
from datetime import date
from pathlib import Path
from statistics import stdev
from typing import Any, Sequence

from src.services.etf_shadow import CODES, MODES, Distribution, advance, new_group

WINDOWS = {
    "all": ("2016-01-01", "2026-12-17"),
    "to_2025": ("2016-01-01", "2025-12-31"),
    "late": ("2022-01-01", "2026-12-17"),
    "crash": ("2020-02-01", "2020-03-31"),
    "rebound": ("2020-04-01", "2020-06-30"),
}
LONG_START = "2015-12-30"
SHOCK_DAY = -0.03
SHOCK_HORIZON = 5
CORE = ("base", "vol", "trend", "dd", "combo")


def load_prices(path: Path | str) -> list[tuple[str, list[int | float]]]:
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            closes = []
            for code in CODES:
                value = float(row[code])
                closes.append(int(value) if value.is_integer() else value)
            rows.append((date.fromisoformat(row["date"]).isoformat(), closes))
    if [d for d, _ in rows] != sorted({d for d, _ in rows}):
        raise ValueError("price dates must be unique and ascending")
    return rows


def load_distributions(path: Path | str | None) -> list[Distribution]:
    if not path:
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [Distribution(r["code"], r["ex_date"], r["pay_date"], float(r["per_share_krw"]))
                for r in csv.DictReader(fh) if r["code"] in CODES]


def replay(prices: Sequence[tuple[str, Sequence[float]]], distributions: Sequence[Distribution], *,
           start: str, end: str, cash: float, shares: Sequence[int] = (0, 0), modes: Sequence[str] = CORE,
           cost_multiple: float = 1.0) -> dict[str, Any]:
    """Run every book from the close of ``start`` to the close of ``end``."""

    dates = [d for d, _ in prices]
    a, b = dates.index(start), dates.index(end)
    by_ex = defaultdict(list)
    for d in distributions:
        by_ex[d.ex_date].append(d)
    group = new_group(modes=modes, day=start, closes=prices[a][1], cash=cash, shares=shares,
                      warmup=prices[:a], next_session=dates[a + 1] if a + 1 < len(dates) else None,
                      cost_multiple=cost_multiple)
    daily: dict[str, list[dict[str, Any]]] = {m: [] for m in modes}
    orders: list[dict[str, Any]] = []
    signals = []
    for mode, book in group["books"].items():
        daily[mode].append(_row(book, start, 0.0, {}, group))
    for i in range(a + 1, b + 1):
        day, closes = prices[i]
        result = advance(group, day, closes, distributions=by_ex.get(day, ()),
                         next_session=dates[i + 1] if i + 1 < len(dates) else None)
        group = result["group"]
        for mode, book in group["books"].items():
            execution = result["executions"][mode]
            daily[mode].append(_row(book, day, execution["return"], execution, group))
            for fill in execution["fills"]:
                orders.append({"strategy": mode, **{k: v for k, v in fill.items() if k != "target"},
                               "target": fill["target"]})
        signal = group["signal"]
        signals.append({"date": day, "close_069500": closes[0], "close_133690": closes[1],
                        "vol20": signal["vol"], "raw_total": signal["raw_total"],
                        "ma120_069500": (signal["ma120"] or [None, None])[0],
                        "ma120_133690": (signal["ma120"] or [None, None])[1],
                        "trend_069500": signal["trend"][0], "trend_133690": signal["trend"][1],
                        "alarm_level": group["alarm"]["level"], "base_dd": group["alarm"]["dd"]})
    return {"daily": daily, "orders": orders, "signals": signals, "group": group}


def _row(book: dict[str, Any], day: str, ret: float, execution: dict[str, Any], group: dict[str, Any]) -> dict[str, Any]:
    nav = book["nav"]
    cash = book["settled_cash"] + sum(r["amount"] for r in book["receivables"])
    return {"date": day, "nav": nav, "ret": ret, "dd": nav / book["peak"] - 1,
            "q069500": book["shares"][0], "q133690": book["shares"][1],
            "settled_cash": book["settled_cash"], "receivables": cash - book["settled_cash"],
            "cash_weight": cash / nav, "target069500": book["targets"][0], "target133690": book["targets"][1],
            "fills": sum(1 for f in execution.get("fills", []) if f["filled"]),
            "fee": execution.get("fee", 0.0), "slip": execution.get("slip", 0.0),
            "distributions": execution.get("credit", 0.0)}


def summarize(rows: Sequence[dict[str, Any]], first: str, last: str) -> dict[str, Any]:
    """Window metrics on a continuing book, rebased to the close before ``first``."""

    inside = [r for r in rows if first <= r["date"] <= last]
    before = [r for r in rows if r["date"] < first]
    if not inside or not before:
        raise ValueError(f"window {first}..{last} needs a close before it and at least one inside")
    anchor = before[-1]
    navs = [anchor["nav"]] + [r["nav"] for r in inside]
    days = [anchor["date"]] + [r["date"] for r in inside]
    peak_value, peak_i = navs[0], 0
    worst, worst_peak, worst_trough = 0.0, 0, 0
    highs = []
    for i, nav in enumerate(navs):
        if nav >= peak_value - 1e-9:
            peak_value, peak_i = max(peak_value, nav), i
            highs.append(i)
        dd = nav / peak_value - 1
        if dd < worst - 1e-15:
            worst, worst_peak, worst_trough = dd, peak_i, i
    recovery = next((i for i in range(worst_trough, len(navs)) if navs[i] >= navs[worst_peak]), None) \
        if worst < 0 else None
    closed = [(e - s, s, e) for s, e in zip(highs[:-1], highs[1:]) if e - s > 1]
    longest = max(closed, default=(0, 0, 0))
    terminal = (len(navs) - 1 - highs[-1], highs[-1], len(navs) - 1)
    rets = [r["ret"] for r in inside]
    months: dict[str, float] = defaultdict(lambda: 1.0)
    for r in inside:
        months[r["date"][:7]] *= 1 + r["ret"]
    worst_month = min(months.items(), key=lambda kv: kv[1])
    gain = navs[-1] / navs[0]
    years = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days / 365.2425
    return {
        "anchor": days[0], "start": days[1], "end": days[-1], "sessions": len(inside),
        "total_pct": (gain - 1) * 100, "cagr_pct": (gain ** (1 / years) - 1) * 100 if years > 0 else None,
        "mdd_pct": worst * 100, "mdd_peak": days[worst_peak] if worst < 0 else "",
        "mdd_trough": days[worst_trough] if worst < 0 else "",
        "recovered": days[recovery] if recovery is not None else ("미회복" if worst < 0 else ""),
        "peak_to_recovery_sessions": recovery - worst_peak if recovery is not None else None,
        "unrecovered_sessions_to_end": len(navs) - 1 - worst_peak if worst < 0 and recovery is None else None,
        "longest_underwater_sessions": max(longest[0], terminal[0]),
        "longest_underwater_open": terminal[0] > longest[0],
        "worst_month": worst_month[0], "worst_month_pct": (worst_month[1] - 1) * 100,
        "vol_pct": stdev(rets) * math.sqrt(252) * 100 if len(rets) > 1 else None,
        "avg_cash_pct": sum(r["cash_weight"] for r in inside) / len(inside) * 100,
        "fills": sum(r["fills"] for r in inside), "fee": sum(r["fee"] for r in inside),
        "slip": sum(r["slip"] for r in inside), "cost": sum(r["fee"] + r["slip"] for r in inside),
        "distributions": sum(r["distributions"] for r in inside),
        "start_nav": navs[0], "final_nav": navs[-1],
    }


def missed_rebound(daily: dict[str, list[dict[str, Any]]], first: str, last: str,
                   *, threshold: float = SHOCK_DAY, horizon: int = SHOCK_HORIZON) -> dict[str, dict[str, Any]]:
    """After each live-rule day at or below ``threshold``, the next ``horizon``
    sessions' return of each book minus the live rule's (percentage points)."""

    base = daily["base"]
    index = {r["date"]: i for i, r in enumerate(base)}
    shocks = [r["date"] for r in base if first <= r["date"] <= last and r["ret"] <= threshold]
    out = {}
    for mode, rows in daily.items():
        gaps = []
        for day in shocks:
            i = index[day]
            if i + horizon >= len(rows):
                continue
            own = rows[i + horizon]["nav"] / rows[i]["nav"] - 1
            ref = base[i + horizon]["nav"] / base[i]["nav"] - 1
            gaps.append((own - ref) * 100)
        out[mode] = {"shock_days": len(gaps), "avg_gap_pp": sum(gaps) / len(gaps) if gaps else None,
                     "sum_gap_pp": sum(gaps)}
    return out


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        path.write_text("")
        return
    fields = list(rows[0])
    for row in rows[1:]:
        fields += [k for k in row if k not in fields]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--prices", required=True)
    parser.add_argument("--distributions")
    parser.add_argument("--out", required=True)
    parser.add_argument("--capital", type=float, default=1_000_000)
    parser.add_argument("--long-start", default=LONG_START)
    parser.add_argument("--end", default=WINDOWS["all"][1])
    parser.add_argument("--recent-start")
    parser.add_argument("--recent-cash", type=float)
    parser.add_argument("--recent-shares", default="0,0")
    args = parser.parse_args(argv)
    prices = load_prices(args.prices)
    dists = load_distributions(args.distributions)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    metrics, sensitivity, daily_rows, rebound = [], [], [], []
    cases = {}
    for name, multiple in (("default", 1.0), ("cost_x2", 2.0)):
        cases[name] = replay(prices, dists, start=args.long_start, end=args.end, cash=args.capital,
                             cost_multiple=multiple)
    run = cases["default"]
    for window, (first, last) in WINDOWS.items():
        for mode in CORE:
            metrics.append({"window": window, "strategy": mode, "label": MODES[mode],
                            **summarize(run["daily"][mode], first, min(last, args.end))})
    for name, case in cases.items():
        for mode in CORE:
            sensitivity.append({"scenario": name, "strategy": mode,
                                **summarize(case["daily"][mode], *WINDOWS["all"])})
    for mode, rows in run["daily"].items():
        daily_rows += [{"strategy": mode, **r} for r in rows]
    for window in ("all", "late", "crash", "rebound"):
        first, last = WINDOWS[window]
        for mode, value in missed_rebound(run["daily"], first, last).items():
            rebound.append({"window": window, "strategy": mode, **value})
    if args.recent_start:
        shares = tuple(int(x) for x in args.recent_shares.split(","))
        recent = replay(prices, dists, start=args.recent_start, end=args.end, cash=args.recent_cash or 0.0,
                        shares=shares)
        first = next(d for d, _ in prices if d > args.recent_start)
        for mode in CORE:
            metrics.append({"window": "recent", "strategy": mode, "label": MODES[mode],
                            **summarize(recent["daily"][mode], first, args.end)})
        _write(out / "recent_daily.csv", [{"strategy": m, **r} for m, rows in recent["daily"].items() for r in rows])
        _write(out / "recent_orders.csv", recent["orders"])
        for mode, value in missed_rebound(recent["daily"], first, args.end).items():
            rebound.append({"window": "recent", "strategy": mode, **value})
    _write(out / "metrics.csv", metrics)
    _write(out / "sensitivity.csv", sensitivity)
    _write(out / "daily.csv", daily_rows)
    _write(out / "orders.csv", run["orders"])
    _write(out / "signals.csv", run["signals"])
    _write(out / "missed_rebound.csv", rebound)
    for row in metrics:
        if row["window"] in ("all", "recent"):
            print(f"{row['window']:7} {row['strategy']:6} cagr={row['cagr_pct']:7.2f}% mdd={row['mdd_pct']:7.2f}% "
                  f"cash={row['avg_cash_pct']:6.2f}% fills={row['fills']:4} final={row['final_nav']:,.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
