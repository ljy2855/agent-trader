#!/usr/bin/env python3
"""Paper-only ETF dynamic-cash book and drawdown report, run by hand after the close.

Nothing here places, cancels or changes an order, and nothing here reads or
writes the broker account or the order ledger. The books live in one JSON
state file the operator names; the only inputs are a CSV of closing prices,
an optional CSV of distributions and an optional CSV of account values. The
report is printed (and optionally written to a directory); it is never sent
anywhere. Nothing schedules this script: it runs when someone runs it.

Subcommands::

    # start the paper books at one close (same cash and shares in every book)
    python automation/etf_shadow_report.py init --state S.json --prices P.csv \\
        --date 2026-12-18 --cash 1000000 --shares 5,2 [--modes base,vol]
    # fold in every new close up to today (or --through) and print the report
    python automation/etf_shadow_report.py run --state S.json --prices P.csv \\
        [--distributions D.csv] [--account-csv A.csv] [--report-dir DIR] [--history-csv H.csv]
    python automation/etf_shadow_report.py show --state S.json      # print, change nothing
    python automation/etf_shadow_report.py pause --state S.json     # run does nothing until resume
    python automation/etf_shadow_report.py resume --state S.json
    # append confirmed closes read through an MCP server's read-only daily-bar tool
    python automation/etf_shadow_report.py fetch-closes --mcp-url URL --prices P.csv

``P.csv`` is ``date,069500,133690`` (unadjusted closes). ``D.csv`` is
``code,ex_date,record_date,pay_date,per_share_krw``. ``A.csv`` is
``date,nav[,net_flow][,cash]``; without it the drawdown alarm follows the
live rule's paper book. Running ``run`` twice on the same day changes
nothing the second time. A missing, non-positive or stale close stops the
books at the last good close and the report says which.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services import etf_shadow as es  # noqa: E402
from src.services.krx_calendar import KST, krx_day_status, krx_regular_session_status  # noqa: E402

#: The one MCP tool this script may call. It is a read of public daily bars.
READ_ONLY_TOOLS = frozenset({"get_stock_daily_bars"})
CLOSE_SETTLE_MINUTES = 10
HISTORY_KEEP = 4000


class ShadowStateError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------


def _check_state_path(path: Path) -> Path:
    if path.suffix != ".json":
        raise ShadowStateError(f"모의 상태 파일은 .json이어야 함: {path.name}")
    if "ledger" in path.name.lower():
        raise ShadowStateError("주문 원장과 혼동될 수 있는 이름은 모의 상태로 쓰지 않음")
    return path


def load_state(path: Path) -> dict[str, Any]:
    path = _check_state_path(path)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ShadowStateError(f"모의 상태 없음: {path} (먼저 init)") from None
    if not isinstance(state, dict) or state.get("kind") != "etf_shadow" or state.get("version") != es.STATE_VERSION:
        raise ShadowStateError(f"모의 상태 형식이 아님: {path}")
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Replace the file in one step, so a crash leaves the previous close's state."""

    path = _check_state_path(path)
    if path.exists():
        existing = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(existing, dict) or existing.get("kind") != "etf_shadow":
            raise ShadowStateError(f"모의 상태가 아닌 파일은 덮어쓰지 않음: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8", suffix=".tmp") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1, allow_nan=False)
        fh.flush()
        os.fsync(fh.fileno())
        pending = Path(fh.name)
    os.replace(pending, path)


def read_prices(path: Path) -> tuple[list[tuple[str, list[Any]]], list[str]]:
    """Rows in date order and the problems found. A bad cell becomes None."""

    rows, problems = [], []
    seen = set()
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            try:
                day = date.fromisoformat((raw.get("date") or "").strip()).isoformat()
            except ValueError:
                problems.append(f"날짜 형식 오류 행: {raw.get('date')!r}")
                continue
            if day in seen:
                problems.append(f"{day} 중복 행")
                continue
            seen.add(day)
            closes = []
            for code in es.CODES:
                cell = (raw.get(code) or "").strip()
                try:
                    value = float(cell)
                    closes.append(int(value) if value.is_integer() else value)
                except ValueError:
                    closes.append(None)
            rows.append((day, closes))
    rows.sort()
    return rows, problems


def read_distributions(path: Path | None) -> list[es.Distribution]:
    if not path:
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return [es.Distribution(r["code"], r["ex_date"], r["pay_date"], float(r["per_share_krw"]))
                for r in csv.DictReader(fh) if r.get("code") in es.CODES]


def read_account(path: Path | None) -> dict[str, dict[str, float]]:
    if not path:
        return {}
    out = {}
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            try:
                row = {"nav": float(r["nav"]), "net_flow": float(r.get("net_flow") or 0)}
                if r.get("cash"):
                    row["cash"] = float(r["cash"])
            except (KeyError, ValueError):
                continue
            out[date.fromisoformat(r["date"]).isoformat()] = row
    return out


# ---------------------------------------------------------------------------
# calendar
# ---------------------------------------------------------------------------


def session_close(day: date) -> datetime | None:
    status = krx_regular_session_status(datetime.combine(day, time(12, 0), tzinfo=KST))
    if status.closes_at is None:
        return None
    return datetime.combine(day, status.closes_at, tzinfo=KST)


def last_closed_session(now: datetime) -> str | None:
    """The latest verified trading day whose close is ``CLOSE_SETTLE_MINUTES`` behind ``now``."""

    now = now.astimezone(KST)
    day = now.date()
    for _ in range(20):
        status = krx_day_status(day)
        if not status.supported:
            return None
        if status.is_trading_day:
            closes = session_close(day)
            if closes and now >= closes + timedelta(minutes=CLOSE_SETTLE_MINUTES):
                return day.isoformat()
        day -= timedelta(days=1)
    return None


def missing_sessions(after: str, until: str) -> list[str]:
    """Verified trading days strictly between two dates (unsupported years are not judged)."""

    out = []
    day = date.fromisoformat(after) + timedelta(days=1)
    end = date.fromisoformat(until)
    while day < end:
        if krx_day_status(day).is_trading_day:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def next_calendar_session(day: str) -> str | None:
    current = date.fromisoformat(day)
    for _ in range(20):
        current += timedelta(days=1)
        status = krx_day_status(current)
        if status.is_trading_day:
            return current.isoformat()
        if status.state != "closed":
            return None
    return None


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    if state_path.exists() and not args.force:
        raise ShadowStateError(f"이미 있음: {state_path} (--force로 다시 시작)")
    rows, problems = read_prices(Path(args.prices))
    day = es.parse_day(args.date)
    known = [(d, c) for d, c in rows if d <= day]
    if not known or known[-1][0] != day:
        raise ShadowStateError(f"{day} 종가가 가격 파일에 없음")
    warm = [(d, c) for d, c in known[:-1] if all(es._valid_close(x) for x in c)]
    later = [d for d, _ in rows if d > day]
    shares = tuple(int(x) for x in args.shares.split(","))
    modes = tuple(m.strip() for m in args.modes.split(",") if m.strip())
    group = es.new_group(modes=modes, day=day, closes=known[-1][1], cash=args.cash, shares=shares, warmup=warm,
                         next_session=later[0] if later else next_calendar_session(day))
    group.update(enabled=True, history=[_history_entry(group, day, None)], notes=problems)
    save_state(state_path, group)
    print(render_report(group))
    return 0


def advance_state(state: dict[str, Any], rows: Sequence[tuple[str, list[Any]]], *,
                  distributions: Iterable[es.Distribution] = (), account: dict[str, dict[str, float]] | None = None,
                  through: str, expected_last: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fold every usable close after ``as_of`` up to ``through`` into the books.

    Stops at the first problem (a gap in the calendar, a missing or bad
    close) and says why; nothing after ``through`` is read.
    """

    distributions = list(distributions)
    account = account or {}
    usable = [(d, c) for d, c in rows if d <= through]
    new = [(d, c) for d, c in usable if d > state["as_of"]]
    status: dict[str, Any] = {"processed": [], "stopped": None, "stale": None, "already": not new}
    for index, (day, closes) in enumerate(new):
        previous = state["as_of"]
        gap = missing_sessions(previous, day)
        if gap:
            status["stopped"] = f"{', '.join(gap[:3])} 종가 누락 — {previous} 종가에서 모의 상태 동결"
            break
        if not all(es._valid_close(c) for c in closes):
            bad = [code for code, c in zip(es.CODES, closes) if not es._valid_close(c)]
            status["stopped"] = f"{day} {', '.join(bad)} 종가 없음·비정상 — {previous} 종가에서 모의 상태 동결"
            break
        following = new[index + 1][0] if index + 1 < len(new) else next_calendar_session(day)
        acct = account.get(day) if account else None
        if account and state.get("account_source") != "input":
            # The alarm moves from the paper book to the account series: the
            # account's own first value is the new baseline and peak.
            state = {**state, "alarm": es.DrawdownAlarm.new(), "account_source": "input"}
        carry = {k: state[k] for k in ("enabled", "history", "notes") if k in state}
        core = {k: v for k, v in state.items() if k not in carry}  # history is not the engine's
        result = es.advance(
            core, day, closes, distributions=distributions, next_session=following,
            account_nav=(acct["nav"] if acct else (float("nan") if account else None)),
            account_flow=acct["net_flow"] if acct else 0.0,
        )
        state = {**result["group"], **carry}
        state["history"] = (state.get("history") or []) + [_history_entry(state, day, result)]
        del state["history"][:-HISTORY_KEEP]
        if account:
            state["account_source"] = "input"
            if acct and "cash" in acct:
                state["account_cash_weight"] = acct["cash"] / acct["nav"]
        status["processed"].append(day)
    if expected_last and state["as_of"] < expected_last and not status["stopped"]:
        status["stale"] = f"가격 파일이 {state['as_of']}에서 멈춤 — 마지막 확정 거래일 {expected_last} 종가 없음"
    state["last_run"] = {k: v for k, v in status.items() if k != "processed"} | {
        "processed_count": len(status["processed"])}
    return state, status


def _history_entry(state: dict[str, Any], day: str, result: dict[str, Any] | None) -> dict[str, Any]:
    entry: dict[str, Any] = {"date": day, "alarm_level": state["alarm"]["level"], "alarm_dd": state["alarm"]["dd"],
                             "vol": state["signal"]["vol"], "raw_total": state["signal"]["raw_total"],
                             "trend": state["signal"]["trend"], "books": {}}
    for mode, book in state["books"].items():
        row = es.book_row(book, day)
        execution = (result or {}).get("executions", {}).get(mode, {})
        entry["books"][mode] = {
            "nav": row["nav"], "dd": row["dd"], "cash_weight": row["cash_weight"], "risk_weight": row["risk_weight"],
            "shares": row["shares"], "targets": row["targets"],
            "fills": [{k: f[k] for k in ("code", "side", "quantity", "filled", "close", "status")}
                      for f in execution.get("fills", []) if f["quantity"]],
        }
    entry["alarm_events"] = (result or {}).get("alarm_events", [])
    return entry


def cmd_run(args: argparse.Namespace) -> int:
    state_path = Path(args.state)
    state = load_state(state_path)
    if not state.get("enabled", True):
        print(f"모의 운용 중지 상태 — 바꾼 것 없음 ({state['as_of']} 종가에서 멈춤). 재개: resume --state {state_path}")
        return 0
    now = datetime.fromisoformat(args.now).astimezone(KST) if args.now else datetime.now(KST)
    expected = last_closed_session(now)
    through = es.parse_day(args.through) if args.through else (expected or now.date().isoformat())
    if expected and through > expected:
        through = expected
    rows, problems = read_prices(Path(args.prices))
    state, status = advance_state(
        state, rows, distributions=read_distributions(Path(args.distributions) if args.distributions else None),
        account=read_account(Path(args.account_csv) if args.account_csv else None), through=through,
        expected_last=expected if not args.through else None,
    )
    # One atomic write after the last close: a crash before it leaves the
    # previous run's state, and the next run simply folds the same closes in.
    if status["processed"]:
        state["notes"] = problems
        save_state(state_path, state)
    text = render_report(state, status=status, today=now.date().isoformat())
    print(text)
    if args.report_dir:
        out = Path(args.report_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{state['as_of']}.md").write_text(text + "\n", encoding="utf-8")
    if args.history_csv:
        write_history_csv(state, Path(args.history_csv))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    print(render_report(load_state(Path(args.state))))
    return 0


def cmd_toggle(args: argparse.Namespace, enabled: bool) -> int:
    path = Path(args.state)
    state = load_state(path)
    state["enabled"] = enabled
    save_state(path, state)
    print(f"모의 운용 {'재개' if enabled else '중지'} — {state['as_of']} 종가 상태 유지")
    return 0


def write_history_csv(state: dict[str, Any], path: Path) -> None:
    fields = ["date", "mode", "nav", "dd", "cash_weight", "risk_weight", "q069500", "q133690",
              "target069500", "target133690", "fills", "alarm_level", "alarm_dd", "vol20", "raw_total"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for entry in state.get("history", []):
            for mode, b in entry["books"].items():
                writer.writerow({
                    "date": entry["date"], "mode": mode, "nav": round(b["nav"], 2), "dd": b["dd"],
                    "cash_weight": b["cash_weight"], "risk_weight": b["risk_weight"],
                    "q069500": b["shares"][0], "q133690": b["shares"][1],
                    "target069500": b["targets"][0], "target133690": b["targets"][1],
                    "fills": ";".join(f"{f['code']}:{f['side']}:{f['filled']}/{f['quantity']}" for f in b["fills"]),
                    "alarm_level": es.LEVELS[entry["alarm_level"]], "alarm_dd": entry["alarm_dd"],
                    "vol20": entry["vol"], "raw_total": entry["raw_total"],
                })


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

_ICON = {0: "🟢", 1: "🟡", 2: "🔴"}


def _pct(value: float | None, digits: int = 1) -> str:
    return "—" if value is None or (isinstance(value, float) and math.isnan(value)) else f"{value * 100:.{digits}f}%"


def _pp(value: float) -> str:
    return f"{value * 100:+.1f}%p"


def _won(value: float) -> str:
    return f"{value:,.0f}원"


def _verdict(book: dict[str, Any], note: dict[str, Any], base_targets: Sequence[float]) -> tuple[str, list[str]]:
    """유지·축소·재진입 and the reasons, from the decision recorded at the close."""

    mode = book["mode"]
    lines = []
    total = sum(note["targets"])
    if mode in ("vol", "combo"):
        prior, adopted, raw, vol = note["prior_total"], note["adopted_total"], note["raw_total"], note["vol"]
        side = "변동성 쪽 " if mode == "combo" else ""
        if raw is None:
            lines.append("변동성 표본 부족(20거래일 미만) — 직전 채택 비중 유지")
        else:
            gap = raw - prior
            lines.append(f"20일 연환산 변동성 {_pct(vol)} → 산식 총목표 {_pct(raw)} (12% ÷ 변동성, 20~94%)")
            if abs(adopted - prior) > es.EPS:
                lines.append(f"{side}직전 채택 {_pct(prior)}와 차이 {_pp(gap)} ≥ 10%p → {_pp(adopted - prior)} 이동해 {_pct(adopted)} 채택")
            else:
                lines.append(f"{side}직전 채택 {_pct(prior)}와 차이 {_pp(gap)} < 10%p → 채택 {_pct(adopted)} 유지")
    if mode in ("trend", "combo"):
        for code, cap in zip(es.CODES, note["trend"]):
            lines.append(f"{code} 추세 상한 {_pct(cap)} ({'MA120 아래 2일 확인' if cap < es.BASE_WEIGHT else '평시'})")
    if mode == "dd":
        lines.append(f"주기 고점 대비 {_pct(note['cycle_dd'], 2)}, 현행 고점 대비 {_pct(note['reference_dd'], 2)}")
    changed = any(note["changed"])
    if changed and total < sum(book.get("_previous_targets", base_targets)) - es.EPS:
        word = "축소"
    elif changed:
        word = "재진입" if total > sum(book.get("_previous_targets", base_targets)) + es.EPS else "조정"
    else:
        word = "유지"
    return word, lines


def _next_conditions(book: dict[str, Any], note: dict[str, Any]) -> list[str]:
    mode = book["mode"]
    out = []
    if mode in ("vol", "combo"):
        bounds = es.vol_thresholds(note["adopted_total"])
        if bounds["raise_if_vol_at_most"] is not None:
            out.append(f"변동성 {_pct(bounds['raise_if_vol_at_most'])} 이하 → 총목표 상향(재진입, 한 번에 최대 20%p)")
        else:
            out.append("총목표가 상한 94% 부근 — 더 올라가지 않음")
        if bounds["cut_if_vol_at_least"] is not None:
            out.append(f"변동성 {_pct(bounds['cut_if_vol_at_least'])} 이상 → 총목표 축소(한 번에 최대 20%p)")
        else:
            out.append("총목표가 하한 20% 부근 — 더 줄지 않음")
    if mode in ("trend", "combo"):
        out.append("추세 상한: MA120 위 2거래일 연속이면 47%로 복귀, 아래 2거래일 연속이면 23.5%")
    if mode == "base":
        out.append("현행: 1~7일 체결일에 종목별 10%p 이상 이탈일 때만 조정")
    return out


def render_report(state: dict[str, Any], *, status: dict[str, Any] | None = None, today: str | None = None) -> str:
    books = state["books"]
    base = books["base"]
    shadows = [m for m in books if m != "base"]
    alarm = state["alarm"]
    day = state["as_of"]
    source = "입력 계좌 평가액" if state.get("account_source") == "input" else "현행 규칙 모의 계좌"
    lines = [f"# ETF 모의운용·위험 보고 — {day} 종가 기준",
             "> 모의 전용. 실제 주문·원장·계좌에 쓰지 않으며 외부로 보내지 않는다. 경보는 매도 신호가 아니다.", ""]
    if not state.get("enabled", True):
        lines += ["⏸ 모의 운용 중지 상태(resume으로 재개).", ""]
    level = alarm["level"]
    lines += [f"## 위험도: {_ICON[level]} {es.LEVELS[level]} ({source} 기준)",
              f"- 고점 대비 낙폭: {_pct(alarm['dd'], 2)} (고점 {alarm['peak_date'] or '—'}"
              + (f", 단계 시작 {alarm['since']})" if level and alarm.get("since") else ")"),
              "- 단계 기준(모의 초기값): −5% 주의 · −8% 경계 · −4% 이내로 회복하면 해제. 입출금은 낙폭에서 제외"]
    recent_events = [e for e in alarm["events"] if e["date"] == day]
    for event in recent_events:
        lines.append(f"- 오늘 경보: {event['text']}")
    if not recent_events and alarm["events"]:
        last = alarm["events"][-1]
        lines.append(f"- 마지막 경보: {last['date']} {last['text']}")
    lines.append("")

    rows = {m: es.book_row(b, day) for m, b in books.items()}
    head = "| 항목 | 현행 | " + " | ".join(es.MODES[m] for m in shadows) + " | " + \
        " | ".join(f"차이({es.MODES[m]}−현행)" for m in shadows) + " |"
    lines += ["## 현행 대 모의 (같은 종가·비용·결제 기준)", head,
              "|---|" + "---:|" * (1 + 2 * len(shadows))]

    def line(label, fn, diff):
        cells = [fn(rows["base"])] + [fn(rows[m]) for m in shadows]
        diffs = [diff(rows[m], rows["base"]) for m in shadows]
        lines.append(f"| {label} | " + " | ".join(cells + diffs) + " |")

    line("평가액", lambda r: _won(r["nav"]), lambda r, b: f"{r['nav'] - b['nav']:+,.0f}원")
    line("위험자산 비중", lambda r: _pct(r["risk_weight"]), lambda r, b: _pp(r["risk_weight"] - b["risk_weight"]))
    line("현금 비중(미결제 포함)", lambda r: _pct(r["cash_weight"]), lambda r, b: _pp(r["cash_weight"] - b["cash_weight"]))
    for j, code in enumerate(es.CODES):
        line(f"{code} 주수·비중", lambda r, j=j: f"{r['shares'][j]}주 {_pct(r['weights'][j])}",
             lambda r, b, j=j: f"{r['shares'][j] - b['shares'][j]:+d}주")
    line("고점 대비", lambda r: _pct(r["dd"], 2), lambda r, b: _pp(r["dd"] - b["dd"]))
    line("누적 체결·비용", lambda r: (lambda t: f"{t['fills']}건 {_won(t['fee'] + t['slip'])}")(books[r["mode"]]["totals"]),
         lambda r, b: f"{books[r['mode']]['totals']['fills'] - books['base']['totals']['fills']:+d}건")
    if "account_cash_weight" in state:
        lines.append(f"- 입력 계좌 현금 비중: {_pct(state['account_cash_weight'])}")
    lines.append("")

    decisions = state.get("decisions", {})
    for mode in shadows:
        note = decisions.get(mode)
        if not note:
            continue
        book = books[mode]
        prev = _previous_targets(state, mode)
        word, reasons = _verdict({**book, "_previous_targets": prev}, note, base["targets"])
        lines.append(f"## {es.MODES[mode]} 판단: {word} (총 위험자산 목표 {_pct(sum(note['targets']))})")
        lines += [f"- {r}" for r in reasons]
        actual = rows[mode]["risk_weight"]
        gap = actual - sum(note["targets"])
        if abs(gap) >= 0.005:
            lines.append(f"- 실제 위험자산 {_pct(actual)} (목표와 {_pp(gap)}: 체결 전이거나 정수 주·매수 한도·현금 부족)")
        lines.append("- 다음 판단 조건:")
        lines += [f"  - {c}" for c in _next_conditions(book, note)]
        lines.append("")

    lines.append("## 다음 모의 체결 (실제 주문 아님)")
    any_order = False
    for mode, book in books.items():
        pending = book.get("pending") or {}
        for order in pending.get("orders", []):
            if not order["quantity"] and not order["wanted"]:
                continue
            any_order = True
            when = pending.get("for_session") or "다음 거래일"
            limit = f", 한도 {order['limit']:,}원" if order["limit"] else ""
            short = "" if order["quantity"] >= order["wanted"] else f" (목표 {order['wanted']}주, 현금 부족)"
            lines.append(f"- {es.MODES[mode]}: {when} 종가 {order['code']} "
                         f"{'매수' if order['side'] == 'buy' else '매도'} {order['quantity']}주{short}{limit}")
    if not any_order:
        lines.append("- 없음")
    lines.append("")

    signal = state.get("signal") or {}
    lines.append("## 자료")
    lines.append(f"- 종가 기준: {day} (정규장 종가, 다음 체결은 그다음 거래일 종가)")
    lines.append(f"- 표본: 변동성 {min(len(state['signals']['returns']), es.VOL_WINDOW)}/{es.VOL_WINDOW}일, "
                 f"MA120 {signal.get('sessions_seen', 0)}/{es.MA_WINDOW}일")
    issues = list(state.get("notes") or [])
    if status:
        if status.get("stopped"):
            issues.append(status["stopped"])
        if status.get("stale"):
            issues.append(status["stale"])
        if status.get("already") and not status.get("stopped"):
            issues.append(f"새 종가 없음(휴장이거나 이미 처리) — {day} 상태 그대로")
    if any(e["kind"] == "data" and e["date"] == day for e in alarm["events"]):
        issues.append("계좌 평가액 이상 — 경보 단계는 직전 값 유지")
    residual = {m: b["settled_cash"] for m, b in books.items()}
    lines.append("- 정수 주 잔돈·미결제: " + ", ".join(
        f"{es.MODES[m]} 가용 {_won(residual[m])}·미결제 {_won(es.receivable_total(books[m]))}" for m in books))
    lines.append("- 누락·이상: " + ("; ".join(issues) if issues else "없음"))
    return "\n".join(lines)


def _previous_targets(state: dict[str, Any], mode: str) -> list[float]:
    history = state.get("history") or []
    if len(history) >= 2 and mode in history[-2]["books"]:
        return history[-2]["books"][mode]["targets"]
    return [es.BASE_WEIGHT, es.BASE_WEIGHT]


# ---------------------------------------------------------------------------
# read-only close fetch through MCP
# ---------------------------------------------------------------------------


class McpReader:
    """A minimal MCP streamable-HTTP client that can call only ``READ_ONLY_TOOLS``."""

    def __init__(self, url: str, client: Any = None):
        import httpx

        self._url = url
        self._http = client or httpx.Client(timeout=20, trust_env=False, follow_redirects=False)
        self._headers = {"Accept": "application/json, text/event-stream"}
        self._id = 0

    def _post(self, message: dict[str, Any]) -> Any:
        response = self._http.post(self._url, json=message, headers=self._headers)
        response.raise_for_status()
        return response

    @staticmethod
    def _decode(response: Any) -> dict[str, Any]:
        if "text/event-stream" in response.headers.get("content-type", ""):
            for line in response.text.splitlines():
                if line.startswith("data: "):
                    return json.loads(line[6:])
            raise ValueError("MCP 응답에 data 없음")
        return response.json()

    def open(self) -> None:
        self._id += 1
        init = self._post({"jsonrpc": "2.0", "id": self._id, "method": "initialize",
                           "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                      "clientInfo": {"name": "etf-shadow-report", "version": "1"}}})
        payload = self._decode(init)["result"]
        self._headers["MCP-Protocol-Version"] = payload["protocolVersion"]
        if "mcp-session-id" in init.headers:
            self._headers["Mcp-Session-Id"] = init.headers["mcp-session-id"]
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name not in READ_ONLY_TOOLS:
            raise PermissionError(f"읽기 전용 도구만 호출: {name}")
        self._id += 1
        result = self._decode(self._post({"jsonrpc": "2.0", "id": self._id, "method": "tools/call",
                                          "params": {"name": name, "arguments": arguments}}))["result"]
        obj = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        return obj.get("result", obj) if isinstance(obj, dict) else obj


def confirmed_bars(bars: Iterable[dict[str, Any]], now: datetime) -> dict[str, float]:
    """Closes of finished sessions only: today's bar counts after the close settles."""

    now = now.astimezone(KST)
    out = {}
    for bar in bars:
        raw = str(bar.get("date") or "")
        try:
            day = datetime.strptime(raw, "%Y%m%d").date() if len(raw) == 8 else date.fromisoformat(raw)
        except ValueError:
            continue
        close = bar.get("close")
        if not es._valid_close(close):
            continue
        if day > now.date():
            continue
        if day == now.date():
            closes = session_close(day)
            if not closes or now < closes + timedelta(minutes=CLOSE_SETTLE_MINUTES):
                continue
        out[day.isoformat()] = close
    return out


def merge_closes(path: Path, fetched: dict[str, dict[str, float]]) -> list[str]:
    """Append dates both ETFs have. A different value for a stored date stops the merge."""

    rows, _ = read_prices(path) if path.exists() else ([], [])
    existing = {d: c for d, c in rows}
    common = sorted(set.intersection(*(set(v) for v in fetched.values())))
    for day in common:
        new = [fetched[code][day] for code in es.CODES]
        if day in existing and existing[day] != new:
            raise ShadowStateError(f"{day} 기존 종가 {existing[day]}와 새 종가 {new}가 다름 — 파일 그대로")
    added = [d for d in common if d not in existing]
    for day in added:
        existing[day] = [fetched[code][day] for code in es.CODES]
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["date", *es.CODES])
        for day in sorted(existing):
            writer.writerow([day, *existing[day]])
        pending = Path(fh.name)
    os.replace(pending, path)
    return added


def cmd_fetch(args: argparse.Namespace, reader: McpReader | None = None) -> int:
    now = datetime.fromisoformat(args.now).astimezone(KST) if args.now else datetime.now(KST)
    session = krx_regular_session_status(now)
    if session.is_open and not args.allow_session_reads:
        raise ShadowStateError("정규장 중에는 읽지 않음(--allow-session-reads로 허용). 확정 종가는 마감 뒤에 읽는다")
    reader = reader or McpReader(args.mcp_url)
    reader.open()
    fetched = {}
    for code in es.CODES:
        obj = reader.call("get_stock_daily_bars", {"stock_code": code, "limit": 30})
        if not obj.get("success") or obj.get("stock_code") != code:
            raise ShadowStateError(f"{code} 일봉 조회 실패: {obj.get('error')}")
        fetched[code] = confirmed_bars(obj.get("bars") or [], now)
    added = merge_closes(Path(args.prices), fetched)
    print(f"추가한 종가 {len(added)}일: {', '.join(added) if added else '없음'}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init")
    p.add_argument("--state", required=True)
    p.add_argument("--prices", required=True)
    p.add_argument("--date", required=True)
    p.add_argument("--cash", type=float, required=True)
    p.add_argument("--shares", default="0,0")
    p.add_argument("--modes", default="base,vol")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("run")
    p.add_argument("--state", required=True)
    p.add_argument("--prices", required=True)
    p.add_argument("--distributions")
    p.add_argument("--account-csv")
    p.add_argument("--through")
    p.add_argument("--now", help="KST ISO time to judge staleness against (default: now)")
    p.add_argument("--report-dir")
    p.add_argument("--history-csv")
    for name in ("show", "pause", "resume"):
        sub.add_parser(name).add_argument("--state", required=True)
    p = sub.add_parser("fetch-closes")
    p.add_argument("--mcp-url", required=True)
    p.add_argument("--prices", required=True)
    p.add_argument("--now")
    p.add_argument("--allow-session-reads", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return cmd_init(args)
        if args.command == "run":
            return cmd_run(args)
        if args.command == "show":
            return cmd_show(args)
        if args.command in ("pause", "resume"):
            return cmd_toggle(args, args.command == "resume")
        return cmd_fetch(args)
    except (ShadowStateError, es.ShadowDataError) as error:
        print(f"중단: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
