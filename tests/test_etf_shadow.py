"""Paper ETF books, drawdown alarm, daily report CLI and overlay backtest.

Every price here is synthetic. The tests pin the promises the paper path
makes: no order/account code is reachable, a close decides only the next
session's fills, re-runs and restarts change nothing, and bad or missing
input freezes the books instead of guessing.
"""

from __future__ import annotations

import copy
import csv
import importlib
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from backtest import etf_overlay
from src.services import etf_shadow as es
from src.services.krx_calendar import KST, krx_day_status

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "automation"))
cli = importlib.import_module("etf_shadow_report")
pc = importlib.import_module("post_close_check")


def trading_days(n: int, start: date = date(2026, 1, 2)) -> list[str]:
    out, day = [], start
    while len(out) < n:
        if krx_day_status(day).is_trading_day:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def synthetic(n: int = 200, shock: int = 150) -> list[tuple[str, list[int]]]:
    """Calm drift, a fifteen-session slide, then a rebound."""

    a, b = 10_000.0, 20_000.0
    rows = []
    for i, day in enumerate(trading_days(n)):
        if i < shock:
            a *= 1 + 0.004 * (-1) ** i + 0.0006
            b *= 1 + 0.005 * (-1) ** (i // 2) + 0.0007
        elif i < shock + 15:
            a *= 0.975
            b *= 0.965
        else:
            a *= 1.012
            b *= 1.015
        rows.append((day, [int(a), int(b)]))
    return rows


def write_prices(path: Path, rows) -> Path:
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", *es.CODES])
        for day, closes in rows:
            w.writerow([day, *["" if c is None else c for c in closes]])
    return path


# --- the paper path cannot reach an order ------------------------------------


def test_paper_modules_import_nothing_that_can_trade():
    code = (
        "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n"
        "import src.services.etf_shadow, backtest.etf_overlay, etf_shadow_report\n"
        "bad = ['src.services.order', 'src.services.order_ledger', 'src.services.watcher',\n"
        "       'src.services.kiwoom_client', 'src.services.account', 'src.services.realtime_orders',\n"
        "       'src.trade_engine', 'src.mcp_server', 'src.services.token_manager']\n"
        "print([m for m in bad if m in sys.modules])"
    ) % (str(ROOT), str(ROOT / "automation"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_paper_sources_name_no_order_endpoint():
    for path in ("src/services/etf_shadow.py", "automation/etf_shadow_report.py", "backtest/etf_overlay.py"):
        text = (ROOT / path).read_text()
        for word in ("kt10000", "kt10001", "kt10002", "kt10003", "place_stock", "cancel_stock",
                     "modify_stock", "order_ledger", "execute_orders"):
            assert word not in text, (path, word)


def test_mcp_reader_refuses_any_tool_but_daily_bars():
    reader = cli.McpReader("http://mcp.invalid/mcp", client=httpx.Client(transport=httpx.MockTransport(
        lambda request: pytest.fail("no request may be sent"))))
    for name in ("place_stock_buy_order", "cancel_stock_order", "get_account_evaluation", "get_order_ledger"):
        with pytest.raises(PermissionError):
            reader.call(name, {})


@pytest.mark.parametrize("name", ["state.sqlite3", "order_ledger.json", "state.txt"])
def test_state_path_must_be_a_plain_json_file(tmp_path, name):
    with pytest.raises(cli.ShadowStateError):
        cli.save_state(tmp_path / name, {"kind": "etf_shadow"})


def test_state_never_overwrites_a_foreign_json(tmp_path):
    other = tmp_path / "config.json"
    other.write_text(json.dumps({"entry_mode": "etf_allocation"}))
    with pytest.raises(cli.ShadowStateError):
        cli.save_state(other, {"kind": "etf_shadow"})
    assert json.loads(other.read_text()) == {"entry_mode": "etf_allocation"}


# --- signal rules -------------------------------------------------------------


def test_volatility_target_band_step_and_clip():
    assert es.raw_total(None) is None
    assert es.raw_total(0.0) == es.MAX_TOTAL  # zero volatility is the cap, not a division error
    assert es.raw_total(1.0) == es.MIN_TOTAL
    assert es.raw_total(0.24) == pytest.approx(0.5)
    assert es.adopt_total(0.94, 0.85) == 0.94  # 9 %p: keep
    assert es.adopt_total(0.94, 0.84) == pytest.approx(0.84)  # 10 %p: move
    assert es.adopt_total(0.94, 0.30) == pytest.approx(0.74)  # at most 20 %p
    assert es.adopt_total(0.30, 0.94) == pytest.approx(0.50)
    assert es.adopt_total(0.50, None) == 0.50  # no sample: keep
    bounds = es.vol_thresholds(0.50)
    assert bounds["raise_if_vol_at_most"] == pytest.approx(0.2)
    assert bounds["cut_if_vol_at_least"] == pytest.approx(0.3)


def test_trend_cap_needs_two_closes_on_the_same_side():
    signals = es.new_signals()
    days = trading_days(126)
    for day in days[:120]:
        es.update_signals(signals, day, [100, 100])
    assert es.update_signals(signals, days[120], [99, 101])["trend"] == [0.47, 0.47]
    assert es.update_signals(signals, days[121], [99, 101])["trend"] == [0.235, 0.47]
    assert es.update_signals(signals, days[122], [101, 101])["trend"] == [0.235, 0.47]
    assert es.update_signals(signals, days[123], [101, 101])["trend"] == [0.47, 0.47]


def test_flat_prices_have_zero_volatility_and_the_full_cap():
    signals = es.new_signals()
    for day in trading_days(25):
        snap = es.update_signals(signals, day, [100, 100])
    assert snap["vol"] == 0 and snap["raw_total"] == es.MAX_TOTAL


def test_short_history_holds_the_target():
    rows = synthetic(10)
    group = es.new_group(modes=("base", "vol"), day=rows[0][0], closes=rows[0][1], cash=1_000_000, shares=(0, 0))
    assert group["signal"]["vol"] is None
    assert group["books"]["vol"]["vol_total"] == es.MAX_TOTAL


@pytest.mark.parametrize("bad", [[None, 100], [0, 100], [float("nan"), 100], [100, -1], [True, 100]])
def test_unusable_close_changes_nothing(bad):
    rows = synthetic(5)
    group = es.new_group(modes=("base", "vol"), day=rows[0][0], closes=rows[0][1], cash=1_000_000, shares=(0, 0))
    before = copy.deepcopy(group)
    with pytest.raises(es.ShadowDataError):
        es.advance(group, rows[1][0], bad)
    assert group == before


# --- books -------------------------------------------------------------------


def _replay(rows, start_index=130, end_index=None, **kwargs):
    end_index = len(rows) - 1 if end_index is None else end_index
    return etf_overlay.replay(rows, kwargs.pop("dists", []), start=rows[start_index][0], end=rows[end_index][0],
                              cash=kwargs.pop("cash", 1_000_000), **kwargs)


def test_signal_at_one_close_fills_only_at_the_next():
    rows = synthetic()
    run = _replay(rows)
    orders = [o for o in run["orders"] if o["strategy"] == "vol" and o["filled"]]
    assert orders
    dates = [d for d, _ in rows]
    for order in orders:
        assert dates.index(order["date"]) == dates.index(order["signal_date"]) + 1
        assert order["close"] == rows[dates.index(order["date"])][1][es.CODES.index(order["code"])]


def test_later_closes_never_change_an_earlier_decision():
    rows = synthetic()
    cut = 170
    short = _replay(rows, end_index=cut)
    full = _replay(rows)
    for mode in etf_overlay.CORE:
        assert short["daily"][mode] == full["daily"][mode][: len(short["daily"][mode])]
    bumped = copy.deepcopy(rows)
    bumped[cut + 1] = (bumped[cut + 1][0], [c * 2 for c in bumped[cut + 1][1]])
    a = _replay(rows, end_index=cut)["group"]
    b = _replay(bumped, end_index=cut)["group"]
    assert a == b  # including tomorrow's planned orders


def test_whole_shares_leave_cash_and_sales_settle_two_sessions_later():
    rows = synthetic()
    run = _replay(rows, modes=("base", "vol"))
    vol = run["daily"]["vol"]
    assert all(isinstance(r["q069500"], int) and isinstance(r["q133690"], int) for r in vol)
    sale_days = sorted({o["date"] for o in run["orders"] if o["strategy"] == "vol" and o["side"] == "sell"
                        and o["filled"]})
    assert sale_days
    index = {r["date"]: i for i, r in enumerate(vol)}
    i = index[sale_days[0]]
    assert vol[i]["receivables"] > 0
    assert vol[i + 2]["settled_cash"] > vol[i]["settled_cash"] or vol[i + 2]["receivables"] < vol[i]["receivables"]


def test_buy_above_the_limit_is_skipped_and_retried():
    rows = synthetic(140)
    days = [d for d, _ in rows]
    group = es.new_group(modes=("base", "trend"), day=days[130], closes=rows[130][1], cash=1_000_000,
                         shares=(0, 0), warmup=rows[:130], next_session=days[131])
    order = group["books"]["base"]["pending"]["orders"][0]
    assert order["side"] == "buy" and order["reason"] == "seed"
    gap = [order["limit"] + 5, rows[131][1][1]]
    result = es.advance(group, days[131], gap, next_session=days[132])
    fill = result["executions"]["base"]["fills"][0]
    assert fill["filled"] == 0 and fill["status"] == "limit"
    again = result["group"]["books"]["base"]["pending"]["orders"]
    assert any(o["code"] == es.CODES[0] and o["side"] == "buy" for o in again)


def test_forced_target_order_is_retried_after_a_limit_block():
    rows = synthetic(140)
    days = [d for d, _ in rows]
    group = es.new_group(modes=("base", "vol"), day=days[130], closes=rows[130][1], cash=0,
                         shares=(40, 20), warmup=rows[:130], next_session=days[131])
    book = group["books"]["vol"]
    book["targets"] = [0.30, 0.30]
    book["pending"] = es._plan_next(book, days[130], days[131], es.COMMISSION + es.SLIPPAGE, [True, True])
    result = es.advance(group, days[131], rows[131][1], next_session=days[132])
    assert any(f["filled"] for f in result["executions"]["vol"]["fills"])


def test_distribution_goes_to_shares_held_before_the_ex_date_and_pays_later():
    rows = synthetic(140)
    days = [d for d, _ in rows]
    group = es.new_group(modes=("base",), day=days[130], closes=rows[130][1], cash=0, shares=(10, 0),
                         warmup=rows[:130], next_session=days[131])
    dist = [es.Distribution(es.CODES[0], days[131], days[133], 100.0)]
    r1 = es.advance(group, days[131], rows[131][1], distributions=dist, next_session=days[132])
    book = r1["group"]["books"]["base"]
    assert r1["executions"]["base"]["credit"] == 1000.0
    assert es.receivable_total(book) == pytest.approx(1000.0 + sum(
        r["amount"] for r in book["receivables"] if r["kind"] == "sale"))
    g = r1["group"]
    for i in (132, 133):
        g = es.advance(g, days[i], rows[i][1], distributions=dist, next_session=days[i + 1])["group"]
    assert not [r for r in g["books"]["base"]["receivables"] if r["kind"] == "distribution"]


def test_same_day_rerun_returns_the_group_unchanged():
    rows = synthetic(140)
    group = es.new_group(modes=("base", "vol"), day=rows[130][0], closes=rows[130][1], cash=1_000_000,
                         shares=(0, 0), warmup=rows[:130])
    result = es.advance(group, rows[130][0], rows[130][1])
    assert result["status"] == "already" and result["group"] is group


def test_combined_book_takes_the_smaller_of_volatility_and_trend():
    rows = synthetic()
    run = _replay(rows)
    signals = {s["date"]: s for s in run["signals"]}
    for row in run["daily"]["combo"][1:]:
        sig = signals[row["date"]]
        assert row["target069500"] <= sig["trend_069500"] + 1e-12
        assert row["target133690"] <= sig["trend_133690"] + 1e-12
    assert run["group"]["books"]["combo"]["targets"] == [
        min(run["group"]["books"]["combo"]["vol_total"] / 2, t) for t in run["group"]["signal"]["trend"]]


# --- drawdown alarm ------------------------------------------------------------


def _alarm(values, flows=None):
    alarm = es.DrawdownAlarm.new()
    events = []
    for i, nav in enumerate(values):
        events += es.DrawdownAlarm.update(alarm, f"2026-01-{i + 1:02d}", nav, flow=(flows or {}).get(i, 0.0))
    return alarm, events


def test_alarm_enters_escalates_holds_and_clears_once_each():
    alarm, events = _alarm([100, 96, 94.9, 94, 91.9, 93, 95, 95.5, 96.1, 96.2])
    assert [(e["date"][-2:], e["kind"], e["level"]) for e in events] == [
        ("03", "enter", "주의"), ("05", "enter", "경계"), ("09", "recover", "정상")]
    assert "경계 해제" in events[-1]["text"]
    assert alarm["level"] == 0


def test_alarm_ignores_deposits_and_withdrawals():
    alarm, events = _alarm([100, 50, 150], flows={1: -50, 2: 100})
    assert events == [] and alarm["dd"] == pytest.approx(0)


def test_alarm_holds_a_suspect_jump_until_a_second_day_confirms_it():
    alarm, events = _alarm([100, 60, 100])
    assert events[0]["kind"] == "data" and alarm["level"] == 0
    alarm, events = _alarm([100, 60, 60.5])
    assert [e["kind"] for e in events] == ["data", "enter"] and alarm["level"] == 2


def test_alarm_keeps_its_stage_when_the_account_value_is_missing():
    alarm, _ = _alarm([100, 94])
    events = es.DrawdownAlarm.update(alarm, "2026-01-03", None)
    assert events[0]["kind"] == "data" and alarm["level"] == 1
    assert es.DrawdownAlarm.update(alarm, "2026-01-03", 99) == []  # same day again: nothing


# --- daily CLI -----------------------------------------------------------------


def _init(tmp_path, rows, start=130, modes="base,vol"):
    prices = write_prices(tmp_path / "prices.csv", rows)
    state = tmp_path / "state.json"
    assert cli.main(["init", "--state", str(state), "--prices", str(prices), "--date", rows[start][0],
                     "--cash", "1000000", "--shares", "0,0", "--modes", modes]) == 0
    return prices, state


def _run(state, prices, now, *extra):
    return cli.main(["run", "--state", str(state), "--prices", str(prices), "--now", now, *extra])


def _after_close(day: str) -> str:
    return f"{day}T16:00:00+09:00"


def test_cli_run_twice_on_one_day_changes_nothing(tmp_path, capsys):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    assert _run(state, prices, _after_close(rows[135][0])) == 0
    first = state.read_text()
    report = capsys.readouterr().out
    assert _run(state, prices, _after_close(rows[135][0])) == 0
    assert state.read_text() == first
    again = capsys.readouterr().out
    assert "새 종가 없음" in again
    for heading in ("위험도", "현행 대 모의", "판단:", "다음 판단 조건", "다음 모의 체결", "누락·이상"):
        assert heading in report


def test_cli_restart_matches_an_uninterrupted_run(tmp_path):
    rows = synthetic(180)
    one = tmp_path / "one"
    two = tmp_path / "two"
    one.mkdir()
    two.mkdir()
    p1, s1 = _init(one, rows)
    p2, s2 = _init(two, rows)
    for i in (140, 150, 179):  # three separate processes
        _run(s1, p1, _after_close(rows[i][0]))
    _run(s2, p2, _after_close(rows[179][0]))
    a, b = json.loads(s1.read_text()), json.loads(s2.read_text())
    for state in (a, b):
        state.pop("last_run")
    assert a["books"] == b["books"] and a["alarm"] == b["alarm"] and a["signals"] == b["signals"]
    assert [h["date"] for h in a["history"]] == [h["date"] for h in b["history"]]


def test_cli_on_a_holiday_reports_no_new_close(tmp_path, capsys):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    last = date.fromisoformat(rows[-1][0])
    _run(state, prices, _after_close(last.isoformat()))
    weekend = last + timedelta(days=(5 - last.weekday()) % 7 or 7)
    capsys.readouterr()
    _run(state, prices, _after_close(weekend.isoformat()))
    assert "새 종가 없음" in capsys.readouterr().out


def test_cli_missing_close_freezes_at_the_last_good_day(tmp_path, capsys):
    rows = synthetic(140)
    broken = copy.deepcopy(rows)
    broken[134] = (broken[134][0], [None, broken[134][1][1]])
    prices, state = _init(tmp_path, broken)
    _run(state, prices, _after_close(rows[139][0]))
    out = capsys.readouterr().out
    assert json.loads(state.read_text())["as_of"] == rows[133][0]
    assert f"{rows[134][0]} 069500 종가 없음" in out


def test_cli_gap_in_the_calendar_stops_before_it(tmp_path, capsys):
    rows = synthetic(140)
    gapped = rows[:134] + rows[135:]
    prices, state = _init(tmp_path, gapped)
    _run(state, prices, _after_close(rows[139][0]))
    assert json.loads(state.read_text())["as_of"] == rows[133][0]
    assert f"{rows[134][0]} 종가 누락" in capsys.readouterr().out


def test_cli_stale_price_file_is_reported(tmp_path, capsys):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows[:136])
    _run(state, prices, _after_close(rows[139][0]))
    assert "가격 파일이" in capsys.readouterr().out
    assert json.loads(state.read_text())["as_of"] == rows[135][0]


def test_cli_ignores_closes_after_now(tmp_path):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    _run(state, prices, f"{rows[134][0]}T15:00:00+09:00")  # session still open on day 134
    assert json.loads(state.read_text())["as_of"] == rows[133][0]


def test_cli_pause_and_resume(tmp_path, capsys):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    assert cli.main(["pause", "--state", str(state)]) == 0
    _run(state, prices, _after_close(rows[139][0]))
    assert "중지 상태" in capsys.readouterr().out
    assert json.loads(state.read_text())["as_of"] == rows[130][0]
    cli.main(["resume", "--state", str(state)])
    _run(state, prices, _after_close(rows[139][0]))
    assert json.loads(state.read_text())["as_of"] == rows[139][0]


def test_cli_alarm_follows_an_input_account_series(tmp_path, capsys):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    account = tmp_path / "account.csv"
    with open(account, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "nav", "net_flow"])
        for i, nav in zip(range(131, 136), [1_200_000, 1_152_000, 1_128_000, 2_188_000, 2_000_000]):
            w.writerow([rows[i][0], nav, 1_060_000 if i == 134 else 0])
    _run(state, prices, _after_close(rows[135][0]), "--account-csv", str(account))
    out = capsys.readouterr().out
    saved = json.loads(state.read_text())
    assert "입력 계좌 평가액 기준" in out
    assert saved["alarm"]["level"] == 2
    # the account series starts its own peak: no jump from the paper book's value
    assert [e["level"] for e in saved["alarm"]["events"] if e["kind"] == "enter"] == ["주의", "경계"]
    assert not [e for e in saved["alarm"]["events"] if e["kind"] == "data"]


def test_cli_writes_history_and_daily_reports(tmp_path):
    rows = synthetic(160)
    prices, state = _init(tmp_path, rows, modes="base,vol,combo")
    _run(state, prices, _after_close(rows[159][0]), "--report-dir", str(tmp_path / "r"),
         "--history-csv", str(tmp_path / "h.csv"))
    with open(tmp_path / "h.csv") as fh:
        history = list(csv.DictReader(fh))
    assert {h["mode"] for h in history} == {"base", "vol", "combo"}
    assert len(history) == 3 * 30
    assert (tmp_path / "r" / f"{rows[159][0]}.md").exists()


# --- read-only close fetch -------------------------------------------------------


def _mcp_transport(bars_by_code, calls):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body.get("method") + ":" + str(body.get("params", {}).get("name", "")))
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"protocolVersion": "2025-03-26"}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        code = body["params"]["arguments"]["stock_code"]
        payload = {"success": True, "stock_code": code, "bars": bars_by_code[code]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": {"structuredContent": payload}})
    return httpx.MockTransport(handler)


def test_fetch_appends_only_finished_sessions_through_the_read_tool(tmp_path, capsys):
    days = trading_days(3, date(2026, 12, 14))
    bars = {es.CODES[0]: [{"date": d.replace("-", ""), "close": 100 + i} for i, d in enumerate(days)],
            es.CODES[1]: [{"date": d.replace("-", ""), "close": 200 + i} for i, d in enumerate(days)]}
    calls = []
    reader = cli.McpReader("http://mcp.invalid/mcp", client=httpx.Client(transport=_mcp_transport(bars, calls)))
    prices = write_prices(tmp_path / "p.csv", [(days[0], [100, 200])])
    args = cli.argparse.Namespace(prices=str(prices), now=f"{days[-1]}T16:30:00+09:00",
                                  allow_session_reads=False, mcp_url="")
    assert cli.cmd_fetch(args, reader) == 0
    assert {c for c in calls if c.startswith("tools/call")} == {"tools/call:get_stock_daily_bars"}
    rows, _ = cli.read_prices(prices)
    assert [d for d, _ in rows] == days


def test_fetch_drops_todays_bar_before_the_close_settles():
    day = "2026-12-16"
    bars = [{"date": "20261216", "close": 101}, {"date": "20261215", "close": 100}]
    assert cli.confirmed_bars(bars, datetime(2026, 12, 16, 15, 35, tzinfo=KST)) == {"2026-12-15": 100}
    assert cli.confirmed_bars(bars, datetime(2026, 12, 16, 15, 45, tzinfo=KST)) == {day: 101, "2026-12-15": 100}


def test_fetch_refuses_a_different_close_for_a_stored_day(tmp_path):
    prices = write_prices(tmp_path / "p.csv", [("2026-12-15", [100, 200])])
    with pytest.raises(cli.ShadowStateError):
        cli.merge_closes(prices, {es.CODES[0]: {"2026-12-15": 101}, es.CODES[1]: {"2026-12-15": 200}})
    assert cli.read_prices(prices)[0] == [("2026-12-15", [100, 200])]


def test_fetch_will_not_read_during_the_session(tmp_path):
    args = cli.argparse.Namespace(prices=str(tmp_path / "p.csv"), now="2026-12-16T11:00:00+09:00",
                                  allow_session_reads=False, mcp_url="")
    with pytest.raises(cli.ShadowStateError):
        cli.cmd_fetch(args, reader=object())


# --- post-close check hook --------------------------------------------------------


def test_post_close_check_adds_the_paper_section_only_as_information(tmp_path):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    _run(state, prices, _after_close(rows[139][0]))
    report = pc.Report(date.fromisoformat(rows[139][0]))
    pc.check_etf_shadow(report, str(state))
    assert [f.grade for f in report.findings] == [pc.INFO]
    assert report.verdict == "정상"
    assert "모의 전용" in report.findings[0].text
    assert report.data["etf_shadow_report"].startswith("# ETF 모의운용·위험 보고")


@pytest.mark.parametrize("with_state", [False, True])
def test_post_close_check_prints_the_paper_section_only_when_asked(tmp_path, monkeypatch, capsys, with_state):
    rows = synthetic(140)
    prices, state = _init(tmp_path, rows)
    _run(state, prices, _after_close(rows[139][0]))
    capsys.readouterr()
    monkeypatch.setattr(pc, "check_api_server_cert", lambda kube, report, now: None)
    monkeypatch.setattr(pc, "check_cronjobs", lambda kube, report: None)
    monkeypatch.setattr(pc, "check_watcher", lambda kube, report, opens, closes: None)
    argv = ["--date", rows[139][0], "--skip-dashboard"] + (["--etf-shadow-state", str(state)] if with_state else [])
    assert pc.main(argv) == 0
    out = capsys.readouterr().out
    assert ("ETF 모의운용·위험 보고" in out) is with_state
    assert ("[etf-shadow]" in out) is with_state


# --- backtest metrics --------------------------------------------------------------


def test_summary_reports_drawdown_recovery_and_open_underwater():
    navs = [100, 110, 99, 105, 111, 100]
    rows = [{"date": f"2026-01-{i + 1:02d}", "nav": v, "ret": (v / navs[i - 1] - 1) if i else 0.0,
             "cash_weight": 0.1, "fills": 0, "fee": 0.0, "slip": 0.0, "distributions": 0.0}
            for i, v in enumerate(navs)]
    s = etf_overlay.summarize(rows, "2026-01-02", "2026-01-06")
    assert s["mdd_pct"] == pytest.approx(-10) and s["recovered"] == "2026-01-05"
    assert s["peak_to_recovery_sessions"] == 3 and s["longest_underwater_sessions"] == 3
    assert not s["longest_underwater_open"]
    s = etf_overlay.summarize(rows, "2026-01-02", "2026-01-04")
    assert s["mdd_pct"] == pytest.approx(-10)
    assert s["recovered"] == "미회복" and s["unrecovered_sessions_to_end"] == 2 and s["longest_underwater_open"]


def test_missed_rebound_compares_each_book_with_the_live_rule():
    base = [{"date": f"d{i}", "nav": v, "ret": r} for i, (v, r) in enumerate(
        [(100, 0), (90, -0.1), (95, 0.0556), (99, 0.042)])]
    calm = [{"date": f"d{i}", "nav": v, "ret": 0} for i, v in enumerate([100, 95, 96, 97])]
    out = etf_overlay.missed_rebound({"base": base, "vol": calm}, "d0", "d9", horizon=2)
    assert out["vol"]["shock_days"] == 1
    assert out["vol"]["avg_gap_pp"] == pytest.approx(((97 / 95) - (99 / 90)) * 100)
