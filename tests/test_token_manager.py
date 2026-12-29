"""Token expiry is Kiwoom's KST wall clock, whatever zone the process runs in."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("KIWOOM_APPKEY", "dummy-appkey")
os.environ.setdefault("KIWOOM_SECRETKEY", "dummy-secretkey")
os.environ.setdefault("KIWOOM_USE_MOCK", "false")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

config_module = importlib.import_module("src.config")
client_module = importlib.import_module("src.services.kiwoom_client")
token_module = importlib.import_module("src.services.token_manager")
models = importlib.import_module("src.models")

KST = timezone(timedelta(hours=9))


@pytest.fixture(params=["UTC", "Asia/Seoul"])
def process_zone(request):
    """Run the test as the pod (UTC) and as a laptop in Korea."""

    saved = os.environ.get("TZ")
    os.environ["TZ"] = request.param
    time.tzset()
    try:
        yield request.param
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@pytest.fixture
def issued(monkeypatch):
    """Replace the token endpoint; each issue hands out the next expiry."""

    expiries: list[str] = []
    tokens: list[str] = []

    class FakeClient:
        def __init__(self, settings):
            pass

        async def request_access_token(self):
            tokens.append(f"tok-{len(tokens) + 1}")
            return models.TokenIssueResponse(
                expires_dt=expiries[len(tokens) - 1],
                token_type="bearer",
                token=tokens[-1],
                return_code=0,
                return_msg="정상적으로 처리되었습니다",
            )

        async def close(self):
            pass

    monkeypatch.setattr(client_module, "KiwoomClient", FakeClient)
    return expiries, tokens


def _kst_in(delta: timedelta) -> str:
    return (datetime.now(KST) + delta).strftime("%Y%m%d%H%M%S")


def _manager():
    return token_module.TokenManager(config_module.Settings(_env_file=None))


def test_expiry_is_read_as_kst():
    """`20261224205909` is 20:59:09 in Korea, 11:59:09 UTC."""

    assert token_module.parse_kiwoom_expiry("20261224205909") == datetime(
        2026, 12, 24, 11, 59, 9, tzinfo=timezone.utc
    )


def test_an_expired_token_is_reissued_before_it_is_used(process_zone, issued):
    """Expired an hour ago by Kiwoom's clock: issue a new one, don't send it.

    Read naive against naive `now()` in the UTC pod, this token still had
    eight hours to live, so the watcher sent it and learnt of the expiry only
    from Kiwoom's refusal.
    """

    expiries, tokens = issued
    expiries += [_kst_in(-timedelta(hours=1)), _kst_in(timedelta(hours=24))]
    manager = _manager()

    async def run():
        first = await manager.get_valid_token()
        second = await manager.get_valid_token()
        return first, second

    assert asyncio.run(run()) == ("tok-1", "tok-2")
    assert manager.get_token_info()["is_valid"] is True


def test_a_token_inside_the_five_minute_margin_is_renewed(process_zone, issued):
    expiries, tokens = issued
    expiries += [_kst_in(timedelta(minutes=2)), _kst_in(timedelta(hours=24))]
    manager = _manager()

    async def run():
        return [await manager.get_valid_token() for _ in range(3)]

    assert asyncio.run(run()) == ["tok-1", "tok-2", "tok-2"]


def test_a_live_token_is_reused(process_zone, issued):
    """The fix must not turn into reissuing on every call."""

    expiries, tokens = issued
    expiries += [_kst_in(timedelta(hours=10))]
    manager = _manager()

    async def run():
        return [await manager.get_valid_token() for _ in range(3)]

    assert asyncio.run(run()) == ["tok-1"] * 3
    info = manager.get_token_info()
    assert 599 < info["expires_in_minutes"] <= 600
