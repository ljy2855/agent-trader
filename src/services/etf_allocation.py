"""Low-turnover index allocation, independent of the legacy entry score.

This is market exposure, not a claim of monthly alpha. Orders still belong to
the watcher's ledger/reconciliation path. No order API is imported here.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from math import floor, isfinite
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..constants import API_BY_ID
from .kiwoom_client import ACCOUNT_QUERY_SPACING_SECONDS
from .krx_ticks import floor_to_etf_tick

MODE = "etf_allocation"
TARGETS = {"069500": "KODEX 200", "133690": "TIGER 미국나스닥100"}
TARGET_PCT = 47
BAND_PCT = 10
KST = ZoneInfo("Asia/Seoul")
log = logging.getLogger(__name__)

# Exactly the read endpoints used to build one ETF plan. Order submission and
# broker reconciliation use the original client outside this scope.
_PLAN_READ_IDS = {
    "kt00004", "ka10075", "ka20001", "ka20003", "ka10027", "ka10030",
    "ka10032", "ka10007", "ka10004", "ka10005",
}


class _PlannerReadClient:
    """Spend at most one extra transient-error retry across the entire plan."""

    def __init__(self, client):
        self._client = client
        self._retry_used = False

    async def post(self, path, *, headers, json):
        api_id = headers["api-id"]
        if api_id not in _PLAN_READ_IDS or path != API_BY_ID[api_id].url:
            raise ValueError(f"unexpected ETF planner endpoint: {api_id}")
        try:
            response = await self._client.post(path, headers=headers, json=json)
        except httpx.HTTPStatusError as error:
            if self._retry_used or api_id != "kt00004" or error.response.status_code != 502:
                raise
            reason = "HTTP 502"
        else:
            if self._retry_used:
                return response
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("return_code") in (None, 0, "0"):
                return response
            message = str(payload.get("return_msg") or "")
            if "fail to getConnection ax_fid" not in message or (
                "[3003]" not in message and str(payload["return_code"]) != "3003"
            ):
                return response
            reason = "Kiwoom 3003"

        self._retry_used = True
        log.info("ETF planner retrying read %s after %s", api_id, reason)
        await asyncio.sleep(ACCOUNT_QUERY_SPACING_SECONDS)
        response = await self._client.post(path, headers=headers, json=json)
        payload = response.json()
        if isinstance(payload, dict) and str(payload.get("return_code")) == "0":
            log.info("ETF planner read %s recovered after %s", api_id, reason)
        return response


def normalized_code(value: Any) -> str:
    code = str(value or "").strip()
    return code[1:] if len(code) == 7 and code.startswith("A") else code


def verified_assets(summary: dict) -> int:
    """Account NAV has a real sign, unlike signed Kiwoom quote prices."""
    try:
        assets = int(str(summary.get("prsm_dpst_aset_amt")).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("결제 기준 총 추정자산 확인 불가") from None
    if assets <= 0:
        raise ValueError("결제 기준 총 추정자산은 양수여야 함")
    return assets


def _cause(*failed_reads: Any) -> str:
    """The first failed read's own account of itself, as a message suffix.

    A read that cannot be used stops the plan with an exception, and the
    exception text is all the watcher records. Three single ticks stopped on
    the account read on 2026-11-12 and nothing could say whether Kiwoom had
    timed out, dropped the connection or answered with an error: the read's
    result carried the reason, and the message left it out.
    """
    for read in failed_reads:
        if isinstance(read, dict):
            for key in ("error", "warning"):
                if read.get(key):
                    return f" — {str(read[key])[:200]}"
    return ""


def allocation_orders(
    *, assets: float, holdings: list[dict], prices: dict[str, float], now: datetime,
) -> dict[str, list[dict]]:
    """Integer-share target deltas. Seed missing ETFs; rebalance in days 1–7.

    A held ETF is adjusted only outside a ten-percentage-point band. Shares
    remaining in that band are left alone, including after a restart. Legacy
    securities are a migration, not an invitation to exceed the two slots.
    """
    if not isfinite(assets) or assets <= 0:
        raise ValueError("ETF allocation requires verified positive account assets")
    if any(not isfinite(prices.get(c, 0)) or prices.get(c, 0) <= 0 for c in TARGETS):
        raise ValueError("ETF allocation requires both current ETF prices")
    owned = {}
    for h in holdings:
        code = normalized_code(h.get("stock_code"))
        qty = h.get("quantity")
        if not code or not isinstance(qty, int) or qty < 0 or code in owned:
            raise ValueError("invalid/duplicate allocation holding")
        if qty:
            owned[code] = h
    sells, buys = [], []
    for code, h in owned.items():
        if code not in TARGETS:
            sells.append({**h, "stock_code": code, "reason": "ETF 배분으로 전환"})
    monthly_window = now.astimezone(KST).day <= 7
    for code, name in TARGETS.items():
        price = prices[code]
        quantity = owned.get(code, {}).get("quantity", 0)
        current_pct = quantity * price / assets * 100
        target_quantity = floor(assets * TARGET_PCT / 100 / price)
        if quantity and (not monthly_window or abs(current_pct - TARGET_PCT) < BAND_PCT):
            continue
        delta = target_quantity - quantity
        item = {
            "stock_code": code, "stock_name": name, "quantity": abs(delta),
            "current_price": price, "target_quantity": target_quantity,
            "reason": "초기 ETF 배분" if not quantity else "월초 ETF 비중 조정",
        }
        if delta > 0:
            buys.append(item)
        elif delta < 0:
            sells.append(item)
    return {"sells": sells, "buys": buys}


async def _paper_cash_topups(client, *, assets, holdings, prices, limits, settled_cash,
                             allocation, open_orders, now):
    """Size incremental paper buys. Ordinary planned buys have first claim on cash."""
    from . import account

    if now.astimezone(KST).day > 7:
        return {"status": "outside_monthly_window", "buys": []}
    if open_orders:
        return {"status": "open_orders", "buys": []}
    owned = {normalized_code(h["stock_code"]): h["quantity"] for h in holdings}
    # During migration an outstanding legacy sale can change tomorrow's cash.
    if owned.keys() - TARGETS.keys():
        return {"status": "legacy_holdings", "buys": []}

    budget = assets * TARGET_PCT // 100
    reserve = assets - assets * (len(TARGETS) * TARGET_PCT) // 100
    try:
        cash_d2 = int(str(settled_cash).replace(",", ""))
    except ValueError:
        raise ValueError("모의 보충용 D+2 예수금 확인 불가") from None
    cash = min(cash_d2, assets - sum(qty * prices[c] for c, qty in owned.items()))
    # Reserve 1.5bp commission on the whole order, rounded up to a won.
    def cost(code, qty):
        return (qty * limits[code] * 100_015 + 99_999) // 100_000

    regular = {r["stock_code"]: r["quantity"] for r in allocation["buys"]}
    committed = sum(cost(c, q) for c, q in regular.items())
    report = {"status": "evaluated", "buys": [], "cash": cash, "reserve": reserve,
              "regular_buy_commitment": committed, "broker_limits": {}}
    for code in TARGETS:
        if not owned.get(code) or code in regular:
            continue
        deficit = budget - owned[code] * prices[code]
        free = min(deficit, cash - reserve - committed)
        if free < cost(code, 1):
            continue
        limit = limits[code]
        read = await account.get_orderable_amount(
            client, stk_cd=code, trde_tp="2", uv=str(limit), exp_buy_unp=str(limit),
        )
        rows = read.get("orderable_amount_data")
        if not read.get("success") or read.get("warning") or not isinstance(rows, list) or len(rows) != 1:
            raise ValueError(f"{code} 모의 보충용 주문가능현금 조회 불완전")
        cash_qty = int(rows[0]["profa_100ord_alowq"])
        cash_amt = int(rows[0]["profa_100ord_alow_amt"])
        if min(cash_qty, cash_amt) < 0 or (cash_qty == 0 and cash_amt >= cost(code, 1)):
            raise ValueError(f"{code} 주문가능현금과 수량 불일치")
        report["broker_limits"][code] = {
            "limit_price": limit, "orderable_cash": cash_amt, "orderable_quantity": cash_qty,
        }
        free = min(free, cash_amt - reserve - committed)
        qty = min(cash_qty, max(0, free) * 100_000 // (limit * 100_015))
        if qty:
            committed += cost(code, qty)
            report["buys"].append({
                "stock_code": code, "quantity": qty, "current_price": prices[code],
                "limit_price": limit, "max_cost": cost(code, qty),
            })
    return report


async def plan_etf_allocation(client, settings, *, holding_observer=None,
                              position_budget_pct=TARGET_PCT, max_positions=2,
                              stock_detail_cache_ttl_seconds=75, now=None,
                              paper_cash_topup=False, stale_price_delta_pct=1.5, **_):
    """Publish a read-only plan in the shape consumed by IntradayWatcher."""
    from . import account, market
    from .strategy import (
        _normalize_holding_rows, _build_market_regime, _to_price, _extract_open_order_codes,
        _degraded_sources,
    )

    if position_budget_pct != TARGET_PCT or max_positions != 2:
        raise ValueError("etf_allocation requires position_budget_pct=47 and max_positions=2")
    now = now or datetime.now(KST)
    reads = _PlannerReadClient(client)
    evaluation = await account.get_account_evaluation(reads)
    summary, holdings = _normalize_holding_rows(evaluation)
    if holding_observer is not None and evaluation.get("success"):
        await holding_observer(holdings)
    if not evaluation.get("success") or evaluation.get("warning"):
        raise ValueError("ETF 배분을 위한 계좌 조회 불완전" + _cause(evaluation))
    raw = evaluation.get("evaluation_data")
    if (not isinstance(raw, list) or len(raw) != 1 or not isinstance(raw[0], dict)
            or not isinstance(raw[0].get("stk_acnt_evlt_prst"), list)):
        raise ValueError("ETF 배분을 위한 계좌 원본 형식 불완전")
    # Normalization must not silently drop a malformed, nonzero position.
    source_positions = []
    for row in raw[0]["stk_acnt_evlt_prst"]:
        if not isinstance(row, dict):
            raise ValueError("ETF 배분 보유종목 행 형식 오류")
        quantity = int(str(row.get("rmnd_qty")).replace(",", ""))
        if quantity < 0:
            raise ValueError("ETF 배분 보유 수량은 음수일 수 없음")
        if quantity:
            source_positions.append(row)
    if len(source_positions) != len(holdings):
        raise ValueError("ETF 배분 보유종목 누락")
    assets = verified_assets(summary)
    orders = await account.get_unexecuted_orders(reads, "0", "0", "1")
    snapshot = await market.get_market_snapshot(
        reads, watchlist=list(TARGETS), leaders_limit=1,
        stock_detail_cache_ttl_seconds=stock_detail_cache_ttl_seconds,
        leaders_market_tp="001",
    )
    regime = _build_market_regime(snapshot, leaders_market_tp="001")
    details = {normalized_code(d.get("stock_code")): d for d in snapshot.get("watchlist_details", [])}
    prices = {c: _to_price((details.get(c, {}).get("quote") or {}).get("cur_prc")) or 0 for c in TARGETS}
    unread = [c for c in TARGETS if details.get(c, {}).get("success") is not True]
    if unread:
        bundle = details.get(unread[0], {})
        parts = (bundle.get(k) for k in ("quote_result", "orderbook_result", "daily_bars_result"))
        raise ValueError(
            f"ETF 시세 조회 불완전({', '.join(unread)})"
            + _cause(*(p for p in parts if isinstance(p, dict) and not p.get("success")))
        )
    deltas = allocation_orders(assets=assets, holdings=holdings, prices=prices, now=now)
    orders_complete = bool(
        orders.get("success") and not orders.get("warning")
        and isinstance(orders.get("unexecuted_orders_data"), list)
    )
    healthy = bool(snapshot.get("success") and orders_complete and regime.get("market_data_complete"))
    # Say which read held the plan back. Without this the watcher records
    # only "success=false (no source breakdown)" — every open tick since the
    # switch — and a plan skipped at 15:20 on a rebalancing day would read
    # the same.
    degraded: list[dict[str, Any]] = []
    if not healthy:
        deltas = {"buys": [], "sells": []}  # routine rebalancing waits; hard exits ran above
        degraded = _degraded_sources(evaluation, snapshot)
        if not orders_complete:
            cause = orders.get("warning") or orders.get("error") or orders.get("return_msg")
            degraded.append({"source": "unexecuted_orders", "error": cause or "응답 불완전"})
        if not degraded:
            # Every read answered, yet the index data is not usable — the
            # open tick, before the exchange has counted rising and falling
            # issues, looks like this.
            degraded.append(
                {"source": "market_regime", "error": "지수·등락 종목 수 불완전"}
                if not regime.get("market_data_complete") else {"source": "market_snapshot"}
            )
    result = {
        "success": healthy, "strategy_name": MODE, "regime": regime,
        "degraded_sources": degraded,
        "portfolio": {
            "estimated_assets": assets, "position_budget": floor(assets * TARGET_PCT / 100),
            "max_positions": 2, "max_new_positions": 2, "holding_count": len(holdings),
            "open_order_count": len(_extract_open_order_codes(orders)),
            "cash_d2": _to_price(summary.get("d2_entra")),
            "daily_pl_krw": summary.get("tdy_lspft"),
        },
        "holdings": holdings, "allocation": deltas, "allocation_prices": prices,
        "candidate_rows": [
            # Always eligible: a crash day does not veto an allocation buy, and
            # incomplete market data has already emptied `deltas` above.
            {**r, "eligible": True, "score": 100,
             "entry_price": str(int(r["current_price"])), "entry_order_type_code": "0"}
            for r in deltas["buys"]
        ],
    }
    if paper_cash_topup and healthy:
        limits = {}
        for code, price in prices.items():
            cap = floor_to_etf_tick(price * (1 + stale_price_delta_pct / 100))
            upper = _to_price(details[code]["quote"].get("upl_pric"))
            limits[code] = max(price, min(cap, upper) if upper else cap)
        result["paper_cash_topup"] = await _paper_cash_topups(
            client, assets=assets, holdings=holdings, prices=prices, limits=limits,
            settled_cash=summary.get("d2_entra"), allocation=deltas,
            open_orders=orders["unexecuted_orders_data"], now=now,
        )
    return result
