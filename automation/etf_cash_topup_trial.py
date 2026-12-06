"""Record one independent ETF cash top-up proposal per auction day in a trial month."""
from __future__ import annotations

import argparse
import asyncio
from datetime import date, datetime, timedelta
import json
from math import isfinite
import os
from pathlib import Path
import sys
import tempfile
from urllib.request import urlopen

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Settings
from src.services.etf_allocation import KST, MODE, plan_etf_allocation
from src.services.kiwoom_client import KiwoomClient
from src.services.market_context import get_etf_daily_trend
from src.services.krx_calendar import (
    closing_auction_start, krx_day_status, krx_regular_session_status, session_close_datetime,
)
from automation.etf_policy_review import DOMESTIC, PAIR, closing_scenarios, collect_pair


def _in_auction(now: datetime) -> bool:
    session = krx_regular_session_status(now)
    start, close = closing_auction_start(session), session_close_datetime(session)
    return bool(session.is_open and start and close and start <= now < close - timedelta(minutes=2))


def _save_once(path: Path, report: dict) -> None:
    """Publish a complete sample once even if two attempts finish together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                     delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            json.dump(report, tmp, ensure_ascii=False, indent=2, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(pending, path)
            except FileExistsError:
                pass
        finally:
            pending.unlink()


async def _compare_close(path: Path, day: date) -> None:
    result_path = path.with_suffix(".close.json")
    if result_path.exists():
        return
    report = json.loads(path.read_text(encoding="utf-8"))
    comparisons = []
    if report["topup"]["buys"]:
        client = KiwoomClient(Settings())
        try:
            await client.request_access_token()
            for buy in report["topup"]["buys"]:
                quote = await get_etf_daily_trend(client, buy["stock_code"])
                close = quote["close"]
                if quote["date"] != day.isoformat() or not close or not isfinite(close) or close <= 0:
                    raise ValueError(f"{buy['stock_code']} 당일 ETF 종가 확인 불가")
                comparisons.append({**buy, "close": close, "within_limit": close <= buy["limit_price"]})
        finally:
            await client.close()
    _save_once(result_path, {"date": day.isoformat(), "comparisons": comparisons})
    print(f"{day} compared {len(comparisons)} paper limits to the close")


def _emit_review(kind: str, record: dict) -> None:
    # The PM reads only these lines from the paper CronJob pods.
    print(f"ETF_REVIEW_{kind} " + json.dumps(record, ensure_ascii=False, allow_nan=False))


async def _policy_close(path: Path, day: date) -> None:
    output = path.with_suffix(".review-close.json")
    if output.exists():
        _emit_review("CLOSE", json.loads(output.read_text()))
        return
    sample = json.loads(path.read_text())
    if "target_pct" not in sample:  # A cash-only sample from the original trial format.
        return
    quotes = {}
    missing = []
    client = KiwoomClient(Settings())
    try:
        await client.request_access_token()
        for code in (DOMESTIC, *PAIR):
            try:
                row = await get_etf_daily_trend(client, code)
                price = row.get("close")
                if row["date"] != day.isoformat() or not price or not isfinite(price) or price <= 0:
                    raise ValueError("same-day close unavailable")
                quotes[code] = {k: row.get(k) for k in ("close", "date", "nav", "premium_pct")}
            except (ValueError, KeyError, RuntimeError, httpx.HTTPError):
                missing.append(code)
    finally:
        await client.close()
    report = {"date": day.isoformat(), "closes": quotes, "missing_closes": missing,
              "topup_status": sample["topup"]["status"]}
    if missing:
        _emit_review("CLOSE", report)
        raise RuntimeError(f"{day} ETF 비교 종가 미확인: {missing}")
    if sample["topup"]["status"] == "evaluated":
        report["scenarios"] = closing_scenarios(sample, quotes)
    _save_once(output, report)
    _emit_review("CLOSE", json.loads(output.read_text()))


async def sample(month: date, directory: Path) -> None:
    now = datetime.now(KST)
    day = now.date()
    if day.replace(day=1) != month or day.day > 7 or not krx_day_status(day).is_trading_day:
        print(f"{day} outside trial sessions")
        return
    path = directory / f"{day}.json"
    close = session_close_datetime(krx_regular_session_status(now))
    if close and now > close:
        try:
            await _compare_close(path, day)
        finally:
            await _policy_close(path, day)
        return
    book_path = path.with_suffix(".book.json")
    if book_path.exists():
        _emit_review("AUCTION", json.loads(book_path.read_text()))
        return
    if path.exists() and "target_pct" not in json.loads(path.read_text()):
        print(f"{day} already sampled")
        return
    if not _in_auction(now):
        raise RuntimeError("동시호가 제출 시간 밖")

    base = os.environ.get("WATCHER_BASE_URL", "http://kiwoom-watcher:8001")
    with urlopen(f"{base}/state", timeout=5) as response:
        config = json.load(response)["config"]
    if config["entry_mode"] != MODE or config["entry_execution"] != "close_auction":
        raise RuntimeError("운영 ETF 동시호가 배분 설정 불일치")

    settings = Settings()
    client = KiwoomClient(settings)
    try:
        await client.request_access_token()
        if not path.exists():
            plan = await plan_etf_allocation(
                client, settings, now=now, paper_cash_topup=True,
                stale_price_delta_pct=config["stale_price_delta_pct"],
                position_budget_pct=config["position_budget_pct"], max_positions=config["max_positions"],
            )
            if not plan["success"]:
                raise RuntimeError(f"불완전한 배분 자료: {plan['degraded_sources']}")
            finished = datetime.now(KST)
            if finished.date() != day or not _in_auction(finished):
                raise RuntimeError("자료 조회 중 동시호가 제출 시간 종료")
            report = {
                "sampled_at": finished.isoformat(), "mode": "paper",
                "target_pct": config["position_budget_pct"], "assets": plan["portfolio"]["estimated_assets"],
                "prices": plan["allocation_prices"],
                "holdings": {h["stock_code"]: h["quantity"] for h in plan["holdings"]},
                "baseline": plan["allocation"], "topup": plan["paper_cash_topup"],
            }
            _save_once(path, report)
            print(f"{day} {report['topup']['status']}, paper top-up proposals: {len(report['topup']['buys'])}")
        start = datetime.now(KST)
        quotes = await collect_pair(client, day, config["stale_price_delta_pct"])
        finished = datetime.now(KST)
        if start.date() != day or finished.date() != day or not _in_auction(start) or not _in_auction(finished):
            raise RuntimeError("ETF 비교 호가가 동시호가 제출 시간 밖")
        book = {"date": day.isoformat(), "started_at": start.isoformat(), "finished_at": finished.isoformat(),
                "quotes": quotes}
        # A transient failure can be retried within the auction. Keep the dated
        # observation in logs, but do not freeze it as the day's final book.
        if any("ka10007" in row["missing"] or "cash_orderable_qty" in row["missing"] for row in quotes.values()):
            _emit_review("AUCTION", book)
            raise RuntimeError("ETF 비교 조회 일부 실패")
        _save_once(book_path, book)
        _emit_review("AUCTION", json.loads(book_path.read_text()))
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True, type=lambda s: datetime.strptime(s, "%Y-%m").date())
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(sample(args.month, args.directory))
