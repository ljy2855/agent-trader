import asyncio
from datetime import date, datetime

from src import agent_overview
from src.services import etf_forecasts as forecasts, market_context
from src.services.etf_allocation import KST, TARGETS


def _comment(**fields):
    return {"type": "comment", "author_type": "agent", "id": "one", "source_task_id": "task",
            "created_at": "2026-11-29T23:41:33Z", "updated_at": "2026-11-29T23:41:33Z",
            "revision": 1, "content": "ETF_UP_PROB=75\n<!-- ACTION: BRIEF_DONE -->", **fields}


def test_only_the_unedited_preopen_brief_from_the_original_task_counts():
    run = {"task_id": "task", "issue_id": "brief"}
    def read(*comments):
        return forecasts.read_forecast(date(2026, 11, 30), run, comments)
    assert read(_comment())["probability_up_pct"] == 75
    assert read(_comment(source_task_id="other"))["status"] == "missing_brief"
    assert read(_comment(revision=2))["status"] == "late_or_edited"
    assert read(_comment(created_at="2026-11-30T00:00:00Z"))["status"] == "late_or_edited"
    for line in ("관망", "ETF_UP_PROB=101", "ETF_UP_PROB=10\nETF_UP_PROB=80"):
        assert read(_comment(content=line+"\n<!-- ACTION: BRIEF_DONE -->"))["status"] == "missing_probability"
    assert forecasts.completed_sessions(datetime(2026, 11, 19, 16, 0, tzinfo=KST),
                                        date(2026, 11, 1))[-1] == date(2026, 11, 18)


def test_wrap_scores_same_sessions_against_prior_frequency_and_exposes_missing_days(monkeypatch):
    day = date(2026, 11, 30)
    start = date(2026, 11, 27)
    now = datetime(2026, 11, 30, 16, tzinfo=KST)
    sessions = forecasts.completed_sessions(now, start)
    prices = {code: {d.isoformat(): 100 - i for i, d in enumerate(sessions)} for code in TARGETS}
    for series in prices.values():
        series[day.isoformat()] = 200
    run = {"triggered_at": "2026-11-29T23:40:00Z", "issue_id": "brief", "task_id": "task"}
    monkeypatch.setattr(agent_overview, "_run_cli", lambda *_: {"runs": [run]})
    monkeypatch.setattr(agent_overview, "_fetch_comments", lambda *_: [_comment()])
    async def closes(*args, **kwargs):
        assert kwargs["confirmed_krx"]
        return prices
    monkeypatch.setattr(market_context, "fetch_daily_closes", closes)
    def collect():
        return asyncio.run(agent_overview._collect_etf_scorecard(None, "preopen", start, now))
    result = collect()
    assert (result["expected_sessions"], result["scored_sessions"]) == (2, 1)
    assert result["mean_brier"] == 0.0625 and result["mean_reference_brier"] == 1
    assert result["sessions"][0]["status"] == "missing_brief"
    del prices["069500"][sessions[-2].isoformat()]
    result = collect()
    assert result["sessions"][-1]["status"] == "missing_closes" and result["mean_brier"] is None


def test_cached_intraday_quote_cannot_grade_a_close(monkeypatch):
    async def chart(*_, **kwargs):
        return {"last_date": "2026-11-19", "as_of": "2026-11-19T15:30+09:00",
                "bars": [("2026-11-18", 100), ("2026-11-19", 110)]}
    monkeypatch.setattr(market_context, "_yahoo_chart", chart)
    result = asyncio.run(market_context.fetch_daily_closes({"kr": "069500.KS"}, http=object(),
                                                          confirmed_krx=True))
    assert result == {"kr": {"2026-11-18": 100}}
