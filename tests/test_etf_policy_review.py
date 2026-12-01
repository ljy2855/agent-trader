import asyncio
from datetime import date
import json

import pytest

from automation import etf_cash_topup_trial as trial, etf_policy_review as review


def paper_sample():
    return {
        "assets": 100_000, "target_pct": 47,
        "holdings": {"069500": 3, "133690": 2},
        "baseline": {"sells": [], "buys": []},
        "topup": {"status": "evaluated", "buys": [{"stock_code": "069500", "quantity": 1}]},
    }


@pytest.mark.parametrize("prefix", ["", "A"])
def test_whole_share_scenarios_use_one_domestic_position_and_preserve_cash(prefix):
    closes = {"069500": {"close": 13_000}, "133690": {"close": 15_000}, "379810": {"close": 5_000}}
    sample = paper_sample()
    sample["holdings"] = {prefix + code: qty for code, qty in sample["holdings"].items()}
    sample["topup"]["buys"][0]["stock_code"] = prefix + review.DOMESTIC
    result = review.closing_scenarios(sample, closes)
    # Four domestic shares use 52%; the common 6% reserve leaves 42%.
    assert result["common_domestic_qty"] == 4
    keep, swap = (result["positions"][c] for c in review.PAIR)
    assert (keep["target_qty_before_costs"], swap["target_qty_before_costs"]) == (2, 8)
    assert (keep["gap_pp"], swap["gap_pp"]) == (17, 7)
    assert (keep["nasdaq_trade_value_krw"], swap["nasdaq_trade_value_krw"]) == (0, 70_000)


def test_ambiguous_holding_aliases_do_not_hide_a_position():
    sample = paper_sample()
    sample["holdings"]["A069500"] = 6
    with pytest.raises(ValueError, match="duplicate ETF holding"):
        review.closing_scenarios(sample, {})


def test_pair_distinguishes_pre_sale_capacity_zero_from_unavailable(monkeypatch):
    day = date(2026, 12, 1)
    async def quote(client, *, stock_code):
        return {"success": True, "quote": {"date": "20261201", "tm": "152101", "cur_prc": "+10010",
                                          "buy_1bid": "+9995", "sel_1bid": "+10000"}}

    async def capacity(client, *, stk_cd, trde_tp, uv, exp_buy_unp):
        assert uv == exp_buy_unp == "10160"
        return {"success": True, "orderable_amount_data": [
            {"profa_100ord_alowq": "0", "profa_100ord_alow_amt": "0"},
        ]} if stk_cd == review.INCUMBENT else {"success": False}

    monkeypatch.setattr(review.market, "get_stock_quote", quote)
    monkeypatch.setattr(review.account, "get_orderable_amount", capacity)
    pair = asyncio.run(review.collect_pair(None, day, 1.5))
    assert pair[review.INCUMBENT]["cash_orderable_qty_before_sale"] == 0
    assert pair[review.CANDIDATE]["missing"] == ["cash_orderable_qty"]
    assert "cash_orderable_qty_before_sale" not in pair[review.CANDIDATE]
    stale = asyncio.run(review.collect_pair(None, date(2026, 12, 2), 1.5))
    assert stale[review.CANDIDATE]["missing"] == ["same_day_quote"]


def test_missing_close_is_reported_then_retried_without_touching_topup(tmp_path, monkeypatch, capsys):
    class Client:
        def __init__(self, settings): pass
        async def request_access_token(self): pass
        async def close(self): pass

    day = date(2026, 12, 1)
    candidate_day = "2026-11-30"
    async def quote(client, code):
        return {"date": candidate_day if code == review.CANDIDATE else day.isoformat(), "close": 10_000}

    monkeypatch.setattr(trial, "Settings", lambda: None)
    monkeypatch.setattr(trial, "KiwoomClient", Client)
    monkeypatch.setattr(trial, "get_etf_daily_trend", quote)
    path = tmp_path / "2026-12-01.json"
    trial._save_once(path, paper_sample())
    output = path.with_suffix(".review-close.json")
    with pytest.raises(RuntimeError, match="379810"):
        asyncio.run(trial._policy_close(path, day))
    assert not output.exists()
    first = json.loads(capsys.readouterr().out.removeprefix("ETF_REVIEW_CLOSE "))
    assert first["missing_closes"] == [review.CANDIDATE] and "scenarios" not in first
    candidate_day = day.isoformat()
    asyncio.run(trial._policy_close(path, day))
    assert json.loads(output.read_text())["scenarios"]["actual_incumbent_qty"] == 2
    assert json.loads(path.read_text()) == paper_sample()
