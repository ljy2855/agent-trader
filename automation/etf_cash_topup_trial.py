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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Settings
from src.services.etf_allocation import KST, MODE, plan_etf_allocation
from src.services.kiwoom_client import KiwoomClient
from src.services.market_context import get_etf_daily_trend
from src.services.krx_calendar import (
    closing_auction_start, krx_day_status, krx_regular_session_status, session_close_datetime,
)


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


async def sample(month: date, directory: Path) -> None:
    now = datetime.now(KST)
    day = now.date()
    if day.replace(day=1) != month or day.day > 7 or not krx_day_status(day).is_trading_day:
        print(f"{day} outside trial sessions")
        return
    path = directory / f"{day}.json"
    close = session_close_datetime(krx_regular_session_status(now))
    if close and now > close:
        await _compare_close(path, day)
        return
    if path.exists():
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
        plan = await plan_etf_allocation(
            client, settings, now=now, paper_cash_topup=True,
            stale_price_delta_pct=config["stale_price_delta_pct"],
            position_budget_pct=config["position_budget_pct"], max_positions=config["max_positions"],
        )
    finally:
        await client.close()
    if not plan["success"]:
        raise RuntimeError(f"불완전한 배분 자료: {plan['degraded_sources']}")
    finished = datetime.now(KST)
    if finished.date() != day or not _in_auction(finished):
        raise RuntimeError("자료 조회 중 동시호가 제출 시간 종료")
    report = {
        "sampled_at": finished.isoformat(), "mode": "paper", "assets": plan["portfolio"]["estimated_assets"],
        "prices": plan["allocation_prices"],
        "holdings": {h["stock_code"]: h["quantity"] for h in plan["holdings"]},
        "baseline": plan["allocation"], "topup": plan["paper_cash_topup"],
    }
    _save_once(path, report)
    print(f"{day} {report['topup']['status']}, paper top-up proposals: {len(report['topup']['buys'])}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True, type=lambda s: datetime.strptime(s, "%Y-%m").date())
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(sample(args.month, args.directory))
