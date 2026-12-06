from __future__ import annotations

import os
import sys
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("KIWOOM_APPKEY", "dummy-appkey")
os.environ.setdefault("KIWOOM_SECRETKEY", "dummy-secretkey")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Settings
from src.services import krx_calendar
from src.services.krx_calendar import (
    DAY_UNCERTAIN,
    SESSION_OPEN,
    SESSION_UNCERTAIN,
    SUPPORTED_KRX_CALENDAR_YEARS,
    KrxSessionStatus,
    closing_auction_start,
    is_krx_regular_session_open,
    is_krx_trading_day,
    krx_day_status,
    krx_regular_session_status,
    market_holiday_name,
    session_close_datetime,
)
from src.services.order_ledger import OrderLedger
from src.services.watcher import WatcherConfig, IntradayWatcher
from src.trade_engine import (
    CALENDAR_PROTECTIVE_ONLY,
    _calendar_cycle_mode,
)

KST = ZoneInfo("Asia/Seoul")


class StubNotifier:
    async def info(self, title: str, description: str) -> None:
        pass

    async def success(self, title: str, description: str) -> None:
        pass

    async def warn(self, title: str, description: str) -> None:
        pass

    async def error(self, title: str, description: str) -> None:
        pass


def _settings() -> Settings:
    return Settings(
        KIWOOM_USE_MOCK="true",
        KIWOOM_MOCK_APPKEY="mock-key",
        KIWOOM_MOCK_SECRETKEY="mock-secret",
    )


def test_childrens_day_2026_is_non_trading_day():
    day = datetime(2026, 5, 5, 10, 0, tzinfo=KST)

    assert market_holiday_name(day) == "어린이날"
    assert not is_krx_trading_day(day)
    assert not is_krx_regular_session_open(day)


def test_regular_weekday_session_is_open():
    assert is_krx_regular_session_open(datetime(2026, 5, 4, 10, 0, tzinfo=KST))


def test_substitute_and_election_holidays_are_closed():
    assert not is_krx_regular_session_open(datetime(2026, 5, 25, 10, 0, tzinfo=KST))
    assert not is_krx_regular_session_open(datetime(2026, 6, 3, 10, 0, tzinfo=KST))


def test_2026_year_end_closure_is_explicit():
    assert market_holiday_name(date(2026, 12, 31)) == "연말 휴장일"
    assert not is_krx_trading_day(date(2026, 12, 31))


def test_2026_constitution_day_was_closed():
    """Back as a public holiday in 2026; KRX closed on Friday 2026-07-17."""

    assert market_holiday_name(date(2026, 7, 17)) == "제헌절"
    assert not is_krx_trading_day(date(2026, 7, 17))
    assert is_krx_trading_day(date(2026, 7, 16))


# The weekday closures of 「2027년 월력요항」 (우주항공청, 2026-06-29) and the
# KRX year-end closure, written out independently of the calendar module.
_OFFICIAL_2027_WEEKDAY_CLOSURES = {
    date(2027, 1, 1),    # 신정 (금)
    date(2027, 2, 8),    # 설날 연휴 (월) — 설날은 2/7(일)
    date(2027, 2, 9),    # 설날 대체공휴일 (화)
    date(2027, 3, 1),    # 삼일절 (월)
    date(2027, 5, 3),    # 노동절 대체공휴일 (월) — 노동절은 5/1(토)
    date(2027, 5, 5),    # 어린이날 (수)
    date(2027, 5, 13),   # 부처님오신날 (목)
    date(2027, 7, 19),   # 제헌절 대체공휴일 (월) — 제헌절은 7/17(토)
    date(2027, 8, 16),   # 광복절 대체공휴일 (월)
    date(2027, 9, 14),   # 추석 연휴 (화)
    date(2027, 9, 15),   # 추석 (수)
    date(2027, 9, 16),   # 추석 연휴 (목)
    date(2027, 10, 4),   # 개천절 대체공휴일 (월)
    date(2027, 10, 11),  # 한글날 대체공휴일 (월)
    date(2027, 12, 27),  # 기독탄신일 대체공휴일 (월)
    date(2027, 12, 31),  # KRX 연말 휴장일 (금)
}


def test_2027_weekday_closures_match_the_official_almanac():
    listed = {d for d in krx_calendar.KRX_WEEKDAY_HOLIDAYS if d.year == 2027}

    assert listed == _OFFICIAL_2027_WEEKDAY_CLOSURES
    for day in listed:
        assert day.weekday() < 5, day  # a weekend entry would be a typo
        assert krx_day_status(day).state == "closed", day
    assert market_holiday_name(date(2027, 2, 9)) == "설날 대체공휴일"
    assert market_holiday_name(date(2027, 12, 31)) == "연말 휴장일"


def test_2027_days_beside_the_closures_trade():
    for day in (
        date(2027, 1, 5),    # first day after the uncertain opening day
        date(2027, 2, 5),    # Friday before the 설 weekend
        date(2027, 2, 10),
        date(2027, 5, 4),
        date(2027, 6, 7),    # 현충일 is Sunday 6/6 and has no substitute
        date(2027, 7, 16),
        date(2027, 9, 13),
        date(2027, 9, 17),
        date(2027, 12, 30),  # last session of 2027
    ):
        assert is_krx_trading_day(day), day
        assert is_krx_regular_session_open(
            datetime.combine(day, time(10, 0), tzinfo=KST)
        ), day


def test_2027_first_session_waits_for_the_krx_opening_notice():
    """2026-01-02 opened at 10:00; 2027's hours are not announced yet."""

    status = krx_day_status(date(2027, 1, 4))
    session = krx_regular_session_status(datetime(2027, 1, 4, 10, 0, tzinfo=KST))

    assert status.state == DAY_UNCERTAIN
    assert status.supported is True
    assert "개장" in status.reason
    assert session.state == SESSION_UNCERTAIN
    assert not is_krx_regular_session_open(session.observed_at)
    # 12/31 and 1/1 are closed and 1/2-1/3 is a weekend: the next open is
    # 1/4, flagged as uncertain rather than skipped.
    assert krx_calendar.next_regular_session_open(
        datetime(2026, 12, 30, 16, 0, tzinfo=KST)
    ) == (datetime(2027, 1, 4, 9, 0, tzinfo=KST), True)


def test_past_2027_there_is_no_next_open():
    assert krx_calendar.next_regular_session_open(
        datetime(2027, 12, 30, 16, 0, tzinfo=KST)
    ) is None


def test_supported_years_are_explicit_and_unsupported_weekday_is_uncertain():
    assert SUPPORTED_KRX_CALENDAR_YEARS == frozenset({2026, 2027})

    day = date(2028, 1, 3)  # Monday, but no reviewed 2028 KRX calendar.
    status = krx_day_status(day)
    session = krx_regular_session_status(
        datetime(2028, 1, 3, 10, 0, tzinfo=KST)
    )

    assert status.state == DAY_UNCERTAIN
    assert status.supported is False
    assert "unsupported" in status.reason
    assert is_krx_trading_day(day) is False
    assert session.state == SESSION_UNCERTAIN
    assert is_krx_regular_session_open(session.observed_at) is False


def test_confirmed_2026_new_year_special_session_uses_delayed_open():
    assert not is_krx_regular_session_open(
        datetime(2026, 1, 2, 9, 30, tzinfo=KST)
    )
    assert is_krx_regular_session_open(
        datetime(2026, 1, 2, 10, 0, tzinfo=KST)
    )


def test_confirmed_2026_csat_session_opens_and_closes_an_hour_late():
    """KRX announced 10:00-16:30 for 2026-11-19 on 2026-11-05."""

    assert is_krx_trading_day(date(2026, 11, 19))
    assert not is_krx_regular_session_open(datetime(2026, 11, 19, 9, 30, tzinfo=KST))
    assert is_krx_regular_session_open(datetime(2026, 11, 19, 10, 0, tzinfo=KST))
    # Open through the hour a regular day has already closed.
    assert is_krx_regular_session_open(datetime(2026, 11, 19, 16, 0, tzinfo=KST))
    assert is_krx_regular_session_open(datetime(2026, 11, 19, 16, 30, tzinfo=KST))
    assert not is_krx_regular_session_open(datetime(2026, 11, 19, 16, 31, tzinfo=KST))

    status = krx_regular_session_status(datetime(2026, 11, 19, 16, 0, tzinfo=KST))
    assert session_close_datetime(status) == datetime(2026, 11, 19, 16, 30, tzinfo=KST)
    assert closing_auction_start(status) == datetime(2026, 11, 19, 16, 20, tzinfo=KST)


def test_unverified_special_session_is_uncertain_not_regular_open(monkeypatch):
    # No date is waiting on an announcement right now, so park one.
    monkeypatch.setitem(
        krx_calendar.KRX_UNCERTAIN_SESSION_DATES,
        date(2026, 11, 20),
        "정규장 시간 공식 검증 대기",
    )
    at = datetime(2026, 11, 20, 10, 0, tzinfo=KST)
    status = krx_regular_session_status(at)

    assert status.state == SESSION_UNCERTAIN
    assert status.day_status.supported is True
    assert "공식 검증 대기" in status.reason
    assert not is_krx_regular_session_open(at)


def test_watcher_market_open_uses_krx_holiday_calendar():
    watcher = IntradayWatcher(
        _settings(),
        WatcherConfig(),
        dispatcher=object(),  # type: ignore[arg-type]
        client=object(),
        notifier=StubNotifier(),  # type: ignore[arg-type]
        ledger=OrderLedger(None),  # in-memory; keep the repo's output/ clean
    )

    assert not watcher._is_market_open(datetime(2026, 5, 5, 10, 0, tzinfo=KST))
    assert watcher._is_market_open(datetime(2026, 5, 4, 10, 0, tzinfo=KST))


def test_calendar_uncertainty_keeps_protective_cycles_alive_but_not_open():
    watcher = IntradayWatcher(
        _settings(),
        WatcherConfig(),
        dispatcher=object(),  # type: ignore[arg-type]
        client=object(),
        notifier=StubNotifier(),  # type: ignore[arg-type]
        ledger=OrderLedger(None),
    )
    unsupported = datetime(2028, 1, 3, 10, 0, tzinfo=KST)

    assert watcher._is_market_open(unsupported) is False
    assert watcher._should_run_tick(unsupported) is True
    assert _calendar_cycle_mode(unsupported) == CALENDAR_PROTECTIVE_ONLY


def test_closing_auction_starts_ten_minutes_before_a_regular_close():
    status = krx_regular_session_status(datetime(2026, 9, 4, 10, 0, tzinfo=KST))

    assert session_close_datetime(status) == datetime(2026, 9, 4, 15, 30, tzinfo=KST)
    assert closing_auction_start(status) == datetime(2026, 9, 4, 15, 20, tzinfo=KST)


def test_closing_auction_follows_a_moved_close():
    """A special session moves the close; the auction keeps its ten minutes."""

    regular = krx_regular_session_status(datetime(2026, 9, 4, 10, 0, tzinfo=KST))
    late = KrxSessionStatus(
        observed_at=datetime(2026, 11, 19, 16, 0, tzinfo=KST),
        state=SESSION_OPEN,
        reason="test",
        day_status=regular.day_status,
        opens_at=time(10, 0),
        closes_at=time(16, 30),
    )

    assert closing_auction_start(late) == datetime(2026, 11, 19, 16, 20, tzinfo=KST)


def test_no_closing_auction_without_a_session():
    holiday = krx_regular_session_status(datetime(2026, 9, 25, 10, 0, tzinfo=KST))

    assert session_close_datetime(holiday) is None
    assert closing_auction_start(holiday) is None
