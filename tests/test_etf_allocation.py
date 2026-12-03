"""Allocation properties: cash reserve, whole shares, timing and bad data."""
from collections import Counter
from datetime import datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo
import asyncio
import math
import httpx
import pytest

from src.services.etf_allocation import allocation_orders, plan_etf_allocation, verified_assets
from src.services.krx_ticks import floor_to_etf_tick

KST = ZoneInfo("Asia/Seoul")
PRICES = {"069500": 100_000, "133690": 180_000}


def plan(holdings=(), day=5, assets=1_200_000, prices=None):
    return allocation_orders(assets=assets, holdings=list(holdings), prices=prices or PRICES,
                             now=datetime(2026, 10, day, 15, 20, tzinfo=KST))


def held(code, quantity):
    return {"stock_code": code, "stock_name": code, "quantity": quantity, "current_price": 100_000}


def test_seed_whole_shares_with_reserve_even_outside_monthly_window():
    p = plan(day=15)
    assert [(r["stock_code"], r["quantity"]) for r in p["buys"]] == [("069500", 5), ("133690", 3)]
    assert sum(r["quantity"] * r["current_price"] for r in p["buys"]) <= 1_200_000 * .94


def test_restart_or_small_price_drift_does_not_top_up_or_churn():
    assert plan([held("A069500", 5), held("133690", 3)]) == {"buys": [], "sells": []}


def test_held_positions_rebalance_only_in_monthly_window_and_outside_band():
    holdings = [held("069500", 8), held("133690", 1)]
    assert plan(holdings, day=15) == {"buys": [], "sells": []}
    p = plan(holdings)
    assert [(r["stock_code"], r["quantity"]) for r in p["sells"]] == [("069500", 3)]
    assert [(r["stock_code"], r["quantity"]) for r in p["buys"]] == [("133690", 2)]


def test_legacy_positions_are_explicit_migration_sells():
    p = plan([held("A005930", 1)], day=15)
    assert p["sells"][0]["stock_code"] == "005930"
    assert p["sells"][0]["quantity"] == 1


@pytest.mark.parametrize("assets", [0, -1, float("nan"), float("inf")])
def test_invalid_nav_blocks_allocation(assets):
    with pytest.raises(ValueError):
        plan(assets=assets)


def test_missing_quote_duplicate_holdings_and_fractional_quantities_block():
    with pytest.raises(ValueError):
        plan(prices={"069500": 100_000})
    with pytest.raises(ValueError):
        plan([held("069500", 1), held("A069500", 1)])
    with pytest.raises(ValueError):
        plan([held("069500", .5)])


def test_etf_price_units_are_not_stock_price_units():
    assert floor_to_etf_tick(105_658.9) == 105_655
    assert floor_to_etf_tick(1999.9) == 1999
    assert floor_to_etf_tick(2002) == 2000
    with pytest.raises(ValueError):
        floor_to_etf_tick(math.inf)


@pytest.mark.parametrize("value", [None, "", "-1200000", "0", "nan", "1.5"])
def test_broker_nav_cannot_be_missing_negative_or_coerced_from_invalid_data(value):
    with pytest.raises(ValueError):
        verified_assets({"prsm_dpst_aset_amt": value})


def test_broker_nav_accepts_zero_padding_and_separators():
    assert verified_assets({"prsm_dpst_aset_amt": "000001200000"}) == 1_200_000


@pytest.mark.parametrize("faults, success, account_calls, sector_calls", [
    ({"kt00004": [502]}, True, 2, 1),
    ({"ka20003": [3003]}, True, 1, 2),
    ({"ka10075": [3003]}, True, 1, 1),
    ({"ka20003": [3003, 3003]}, False, 1, 2),
    ({"kt00004": [502], "ka20003": [3003]}, False, 2, 1),
    ({"ka20003": [1511]}, False, 1, 1),
    ({"kt00004": [502, 502]}, False, 2, 0),
])
def test_plan_retries_only_the_failed_read_once_per_tick(
    monkeypatch, faults, success, account_calls, sector_calls,
):
    from src.services import etf_allocation

    sleep = AsyncMock()
    monkeypatch.setattr(etf_allocation.asyncio, "sleep", sleep)
    calls = Counter()
    observed = []

    class Broker:
        async def post(self, path, *, headers, json):
            api_id = headers["api-id"]
            calls[api_id] += 1
            errors = faults.get(api_id, [])
            code = errors[calls[api_id] - 1] if calls[api_id] <= len(errors) else 0
            if code == 502:
                response = httpx.Response(502, request=httpx.Request("POST", "https://example.invalid" + path))
                response.raise_for_status()
            if code:
                message = "error[3003](-995:fail to getConnection ax_fid)" if code == 3003 else "invalid input"
                return httpx.Response(200, json={"return_code": 3, "return_msg": message})
            return httpx.Response(200, json={
                "return_code": 0, "prsm_dpst_aset_amt": "1200000", "stk_acnt_evlt_prst": [],
                "oso": [], "rising": "500", "fall": "500", "flu_rt": "0", "cur_prc": "100000",
            })

    async def observe(holdings):
        observed.append(holdings)

    run = plan_etf_allocation(Broker(), None, holding_observer=observe, stock_detail_cache_ttl_seconds=0)
    if not sector_calls:
        with pytest.raises(ValueError, match="502"):
            asyncio.run(run)
        assert not observed
    else:
        result = asyncio.run(run)
        assert result["success"] is success
        assert bool(result["allocation"]["buys"]) is success
        assert observed == [[]]
    assert (calls["kt00004"], calls["ka20003"]) == (account_calls, sector_calls)
    assert calls["ka10075"] == (2 if "ka10075" in faults else int(bool(sector_calls)))
    assert sleep.await_count == int(account_calls == 2 or sector_calls == 2 or "ka10075" in faults)


@pytest.mark.parametrize("api_id,path", [
    ("kt10000", "/api/dostk/ordr"), ("kt00004", "/api/dostk/ordr"),
])
def test_planner_transport_rejects_writes_before_sending(api_id, path):
    from src.services.etf_allocation import _PlannerReadClient

    broker = AsyncMock()
    with pytest.raises(ValueError, match="unexpected ETF planner endpoint"):
        asyncio.run(_PlannerReadClient(broker).post(path, headers={"api-id": api_id}, json={}))
    broker.post.assert_not_awaited()


def test_unfilled_order_retry_keeps_the_page_cursor_and_previous_rows(monkeypatch):
    from src.services import account, etf_allocation

    monkeypatch.setattr(etf_allocation.asyncio, "sleep", AsyncMock())
    broker = AsyncMock()
    broker.post.side_effect = [
        httpx.Response(200, headers={"cont-yn": "Y", "next-key": "second"},
                       json={"return_code": 0, "oso": [{"ord_no": "one"}]}),
        httpx.Response(200, json={"return_code": 3003, "return_msg": "fail to getConnection ax_fid"}),
        httpx.Response(200, json={"return_code": 0, "oso": [{"ord_no": "two"}]}),
    ]
    client = etf_allocation._PlannerReadClient(broker)
    result = asyncio.run(account.get_unexecuted_orders(client, "0", "0", "1"))
    assert result["unexecuted_orders_data"] == [{"ord_no": "one"}, {"ord_no": "two"}]
    first, failed, retry = broker.post.await_args_list
    assert "next-key" not in first.kwargs["headers"]
    assert failed.kwargs["headers"]["next-key"] == "second"
    assert retry == failed
    assert verified_assets({"prsm_dpst_aset_amt": "1,200,000"}) == 1_200_000


def stub_plan_sources(monkeypatch, *, holdings=None, orders=None, market_success=True, prices=PRICES):
    from src.services import account, market

    async def evaluation(*args, **kwargs):
        return {"success": True, "evaluation_data": [{
            "prsm_dpst_aset_amt": "000001200000", "d2_entra": "000001000000",
            "stk_acnt_evlt_prst": holdings if holdings is not None else [{
                "stk_cd": "A005930", "stk_nm": "legacy", "rmnd_qty": "000000000001",
                "cur_prc": "000000100000", "avg_prc": "000000099000",
            }],
        }]}

    async def unfilled(*args, **kwargs):
        return orders if orders is not None else {"success": True, "unexecuted_orders_data": []}

    async def snapshot(*args, **kwargs):
        return {"success": market_success,
                "indices": {m: {"rising": "500", "fall": "500", "flu_rt": "0"}
                            for m in ("kospi", "kosdaq")},
                "watchlist_details": [{"stock_code": code, "success": True,
                                       "quote": {"cur_prc": str(price)}}
                                      for code, price in prices.items()]}

    monkeypatch.setattr(account, "get_account_evaluation", evaluation)
    monkeypatch.setattr(account, "get_unexecuted_orders", unfilled)
    monkeypatch.setattr(market, "get_market_snapshot", snapshot)


def test_planner_reads_broker_shaped_rows_and_preserves_protective_observation(monkeypatch):
    observed = []
    stub_plan_sources(monkeypatch)

    async def observe(rows):
        observed.extend(rows)

    result = asyncio.run(plan_etf_allocation(None, None, holding_observer=observe))
    assert result["success"] is True
    assert result["portfolio"]["estimated_assets"] == 1_200_000
    assert result["allocation"]["sells"][0]["stock_code"] == "005930"
    assert observed[0]["quantity"] == 1


@pytest.mark.parametrize("orders, market_success, named", [
    ({"success": False, "unexecuted_orders_data": []}, True, "unexecuted_orders"),
    ({"success": True}, True, "unexecuted_orders"),
    ({"success": True, "unexecuted_orders_data": [], "warning": "pagination incomplete"}, True, "unexecuted_orders"),
    ({"success": True, "unexecuted_orders_data": []}, False, "market_snapshot"),
])
def test_incomplete_market_or_orders_blocks_routine_migration_but_observes_holdings(monkeypatch, orders, market_success, named):
    observed = []
    stub_plan_sources(monkeypatch, orders=orders, market_success=market_success)

    async def observe(rows):
        observed.extend(rows)

    result = asyncio.run(plan_etf_allocation(None, None, holding_observer=observe))
    assert result["success"] is False
    assert result["allocation"] == {"sells": [], "buys": []}
    assert observed[0]["quantity"] == 1
    # The plan names the read that held it back; the watcher's failure
    # detail is built from this and said "no source breakdown" without it.
    assert [entry["source"] for entry in result["degraded_sources"]] == [named]


def test_a_healthy_plan_names_no_degraded_source(monkeypatch):
    stub_plan_sources(monkeypatch)

    result = asyncio.run(plan_etf_allocation(None, None))

    assert result["success"] is True and result["degraded_sources"] == []


def test_the_watcher_failure_detail_names_the_etf_plans_failed_read(monkeypatch):
    from src.services.watcher import _describe_degraded_sources

    stub_plan_sources(monkeypatch, orders={
        "success": True, "unexecuted_orders_data": [], "warning": "pagination incomplete",
    })

    result = asyncio.run(plan_etf_allocation(None, None))

    assert _describe_degraded_sources(result) == (
        "planner degraded — unexecuted_orders: pagination incomplete"
    )


class _Kiwoom:
    """A client whose every request ends the way `outcome` says: an httpx
    error raised, or a body answered. The reads under test are the real ones,
    so the failure reaches the planner in the shape production gives it."""

    def __init__(self, outcome):
        self.outcome = outcome

    async def post(self, *args, **kwargs):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return httpx.Response(200, json=self.outcome)


@pytest.mark.parametrize("outcome, named", [
    (httpx.ReadTimeout(""), "ReadTimeout"),  # httpx timeouts stringify to ""
    (httpx.RemoteProtocolError("Server disconnected without sending a response."), "Server disconnected"),
    ({"return_code": 3, "return_msg": "인증에 실패했습니다[8001:App Key와 Secret Key 검증에 실패했습니다]"},
     "인증에 실패했습니다[8001"),
])
def test_a_failed_account_read_says_why(outcome, named):
    """Three single ticks stopped here on 2026-11-12 with "계좌 조회 불완전" and
    nothing else: the log could not tell a timeout from a dropped connection
    from a broker error, because the read's own reason was left behind."""

    with pytest.raises(ValueError, match="계좌 조회 불완전 — ") as raised:
        asyncio.run(plan_etf_allocation(_Kiwoom(outcome), None))

    assert named in str(raised.value)


def test_a_failed_etf_quote_names_the_etf_and_the_reason(monkeypatch):
    from src.services import market

    stub_plan_sources(monkeypatch, holdings=[])

    async def snapshot(client, **kwargs):
        # The second ETF's quote, orderbook and daily bars all time out.
        failed = await market.get_stock_detail_bundle(_Kiwoom(httpx.ReadTimeout("")), stock_code="133690")
        return {"success": False, "indices": {}, "watchlist_details": [
            {"stock_code": "069500", "success": True, "quote": {"cur_prc": "100000"}}, failed,
        ]}

    monkeypatch.setattr(market, "get_market_snapshot", snapshot)

    with pytest.raises(ValueError, match=r"ETF 시세 조회 불완전\(133690\) — ReadTimeout"):
        asyncio.run(plan_etf_allocation(None, None))


@pytest.mark.parametrize("holdings", [
    [{"stk_cd": "A005930", "rmnd_qty": "-1"}],
    [{"stk_cd": "", "rmnd_qty": "1"}],
    ["invalid row"],
])
def test_malformed_broker_holdings_never_produce_allocation_orders(monkeypatch, holdings):
    stub_plan_sources(monkeypatch, holdings=holdings)
    with pytest.raises(ValueError):
        asyncio.run(plan_etf_allocation(None, None))


def _trial_fixture(monkeypatch, *, first_qty=12, cash=240_000, orders=None):
    from src.services import account

    prices = {"069500": 40_000, "133690": 60_000}
    quantities = [first_qty, 8]
    holdings = [
        {"stk_cd": "A" + code, "rmnd_qty": str(q), "cur_prc": str(price)}
        for (code, price), q in zip(prices.items(), quantities)
    ]
    stub_plan_sources(monkeypatch, holdings=holdings, prices=prices, orders=orders)
    calls = []

    async def orderable(client, *, stk_cd, uv, exp_buy_unp, trde_tp):
        assert uv == exp_buy_unp and trde_tp == "2"
        calls.append(stk_cd)
        return {"success": True, "orderable_amount_data": [{
            "profa_100ord_alowq": str(cash // int(uv)), "profa_100ord_alow_amt": str(cash),
        }]}

    monkeypatch.setattr(account, "get_orderable_amount", orderable)
    return calls


def _trial_plan(*, day=1, paper=True):
    return asyncio.run(plan_etf_allocation(
        None, None, now=datetime(2026, 12, day, 15, 21, tzinfo=KST), paper_cash_topup=paper,
    ))


def test_trial_keeps_live_orders_separate_and_does_not_reuse_shared_cash(monkeypatch):
    calls = _trial_fixture(monkeypatch, cash=172_000)
    live = _trial_plan(paper=False)
    assert live["allocation"] == {"buys": [], "sells": []} and calls == []
    trial = _trial_plan()
    assert trial["allocation"] == live["allocation"] and trial["candidate_rows"] == []
    report = trial["paper_cash_topup"]
    assert report["reserve"] == 72_000
    assert calls == ["069500", "133690"]
    assert [(r["stock_code"], r["quantity"]) for r in report["buys"]] == [("069500", 2)]
    assert report["buys"][0]["max_cost"] <= 172_000 - report["reserve"]


def test_trial_prioritizes_existing_rebalance_and_respects_fee(monkeypatch):
    _trial_fixture(monkeypatch, first_qty=2, cash=600_000)
    result = _trial_plan()
    assert result["allocation"]["buys"][0]["stock_code"] == "069500"
    assert result["paper_cash_topup"]["regular_buy_commitment"] > 480_000
    assert result["paper_cash_topup"]["buys"] == []

    cap = floor_to_etf_tick(40_000 * 1.015)
    _trial_fixture(monkeypatch, cash=72_000 + cap)
    assert _trial_plan()["paper_cash_topup"]["buys"] == []


def test_trial_monthly_window_and_working_orders(monkeypatch):
    calls = _trial_fixture(monkeypatch)
    assert _trial_plan(day=8)["paper_cash_topup"]["status"] == "outside_monthly_window"
    assert not calls
    calls = _trial_fixture(monkeypatch, orders={
        "success": True, "unexecuted_orders_data": [{"stk_cd": "069500"}],
    })
    assert _trial_plan()["paper_cash_topup"] == {"status": "open_orders", "buys": []}
    assert not calls


def test_paper_read_failure_only_affects_the_trial(monkeypatch):
    from src.services import account

    _trial_fixture(monkeypatch)
    async def failed(client, **kwargs):
        return {"success": False, "orderable_amount_data": []}

    monkeypatch.setattr(account, "get_orderable_amount", failed)
    with pytest.raises(ValueError, match="주문가능현금 조회 불완전"):
        _trial_plan()
    assert _trial_plan(paper=False)["success"]


def test_paper_report_is_per_session_and_first_complete_sample_wins(tmp_path, monkeypatch):
    from datetime import date
    import json
    from automation import etf_cash_topup_trial as trial

    at = datetime(2026, 12, 1, 15, 21, tzinfo=KST)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    monkeypatch.setattr(trial, "datetime", Clock)
    assert trial._in_auction(at)
    assert not trial._in_auction(at.replace(minute=28))
    assert not trial._in_auction(at.replace(day=5))
    asyncio.run(trial.sample(date(2026, 11, 1), tmp_path))
    assert list(tmp_path.iterdir()) == []
    path = tmp_path / "2026-12-01.json"
    trial._save_once(path, {"first": True})
    trial._save_once(path, {"first": False})
    asyncio.run(trial.sample(date(2026, 12, 1), tmp_path))
    assert json.loads(path.read_text()) == {"first": True}


def test_trial_compares_only_same_day_closes_and_preserves_limits(tmp_path, monkeypatch):
    from datetime import date
    import json
    from automation import etf_cash_topup_trial as trial

    class ReadClient:
        async def request_access_token(self): pass
        async def close(self): pass

    day = date(2026, 12, 1)
    path = tmp_path / "2026-12-01.json"
    trial._save_once(path, {"topup": {"buys": [
        {"stock_code": "069500", "quantity": 1, "limit_price": 50_000},
        {"stock_code": "133690", "quantity": 1, "limit_price": 75_000},
    ]}})
    quote_day = "2026-11-30"
    async def quote(_, code):
        return {"date": quote_day, "close": 50_000 if code == "069500" else 75_005}

    monkeypatch.setattr(trial, "Settings", lambda: None)
    monkeypatch.setattr(trial, "KiwoomClient", lambda _: ReadClient())
    monkeypatch.setattr(trial, "get_etf_daily_trend", quote)
    with pytest.raises(ValueError, match="당일 ETF 종가"):
        asyncio.run(trial._compare_close(path, day))
    assert not path.with_suffix(".close.json").exists()
    quote_day = day.isoformat()
    asyncio.run(trial._compare_close(path, day))
    rows = json.loads(path.with_suffix(".close.json").read_text())["comparisons"]
    assert [r["within_limit"] for r in rows] == [True, False]
