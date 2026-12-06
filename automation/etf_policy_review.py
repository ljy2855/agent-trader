"""Paired, read-only observations for a paper ETF substitution review."""
from __future__ import annotations

import asyncio
from datetime import datetime

from src.services import account, market
from src.services.etf_allocation import KST, normalized_code
from src.services.krx_ticks import floor_to_etf_tick
from src.services.strategy import to_price


DOMESTIC = "069500"
INCUMBENT = "133690"
CANDIDATE = "379810"
PAIR = (INCUMBENT, CANDIDATE)


async def _quote(client, code):
    result = await market.get_stock_quote(client, stock_code=code)
    received = datetime.now(KST).isoformat(timespec="milliseconds")
    if not result.get("success") or result.get("warning"):
        return {"received_at": received, "missing": ["ka10007"]}
    raw = result["quote"]
    return {
        "received_at": received, "quote_date": raw.get("date"), "quote_time": raw.get("tm"),
        "last": to_price(raw.get("cur_prc")), "upper_limit": to_price(raw.get("upl_pric")),
        "bid": to_price(raw.get("buy_1bid")), "ask": to_price(raw.get("sel_1bid")),
        "indicative_price": to_price(raw.get("exp_cntr_pric")),
        "indicative_bid": to_price(raw.get("exp_buy_pri_bid")),
        "indicative_ask": to_price(raw.get("exp_sel_pri_bid")),
    }


async def collect_pair(client, day, cap_pct):
    # Request both books before the slower, paced account reads.
    quotes = dict(zip(PAIR, await asyncio.gather(*(_quote(client, code) for code in PAIR))))
    for code, row in quotes.items():
        missing = row.setdefault("missing", [])
        if str(row.get("quote_date", "")).replace("-", "") != day.strftime("%Y%m%d"):
            missing.append("same_day_quote")
            continue
        if not row.get("bid") or not row.get("ask"):
            missing.append("two_sided_book")
        last = row.get("last")
        if not last:
            missing.append("last")
            continue
        cap = floor_to_etf_tick(last * (1 + cap_pct / 100))
        limit = max(last, min(cap, row.get("upper_limit") or cap))
        row["buy_limit"] = limit
        result = await account.get_orderable_amount(
            client, stk_cd=code, trde_tp="2", uv=str(limit), exp_buy_unp=str(limit),
        )
        rows = result.get("orderable_amount_data")
        try:
            if not result.get("success") or result.get("warning") or len(rows or []) != 1:
                raise ValueError
            qty = int(rows[0]["profa_100ord_alowq"])
            cash = int(rows[0]["profa_100ord_alow_amt"])
            if min(qty, cash) < 0 or (qty == 0 and cash >= limit * 1.00015):
                raise ValueError
            row["cash_orderable_qty_before_sale"] = qty
        except (TypeError, ValueError, KeyError):
            missing.append("cash_orderable_qty")
    return quotes


def closing_scenarios(sample, closes):
    """Compare theoretical whole-share weights. Sale proceeds are not broker buying power."""
    assets = sample["assets"]
    target = sample["target_pct"]
    holdings = {normalized_code(code): qty for code, qty in sample["holdings"].items()}
    if len(holdings) != len(sample["holdings"]):
        raise ValueError("duplicate ETF holding after code normalization")
    domestic_qty = holdings.get(DOMESTIC, 0)
    for orders, sign in ((sample["baseline"]["sells"], -1), (sample["baseline"]["buys"], 1),
                         (sample["topup"]["buys"], 1)):
        domestic_qty += sign * sum(
            o["quantity"] for o in orders if normalized_code(o["stock_code"]) == DOMESTIC
        )
    domestic_value = domestic_qty * closes[DOMESTIC]["close"]
    budget = max(0, min(assets * target // 100, assets * (2 * target) // 100 - domestic_value))
    positions = {}
    held = holdings.get(INCUMBENT, 0)
    for code in PAIR:
        price = closes[code]["close"]
        qty = int(budget // price)
        weight = qty * price / assets * 100
        turnover = abs(qty - held) * price if code == INCUMBENT else (
            held * closes[INCUMBENT]["close"] + qty * price
        )
        positions[code] = {
            "target_qty_before_costs": qty, "weight_pct": round(weight, 3),
            "gap_pp": round(target - weight, 3),
            "equity_weight_pct": round((domestic_value + qty * price) / assets * 100, 3),
            "nasdaq_trade_value_krw": turnover,
            "estimated_commission_krw_at_1_5bp": round(turnover * 0.00015, 2),
        }
    return {"target_pct": target, "actual_domestic_qty": holdings.get(DOMESTIC, 0),
            "actual_incumbent_qty": held, "common_domestic_qty": domestic_qty, "positions": positions}
