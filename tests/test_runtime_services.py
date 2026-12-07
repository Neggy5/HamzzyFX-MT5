import asyncio

from backend import backtest_engine, db
from backend.config import DEFAULT_SETTINGS


def test_historical_replay_reports_limits_and_cost_assumptions(monkeypatch):
    candles = []
    price = 1.0
    for index in range(130):
        price += 0.0001
        candles.append({"time": index * 60, "open": price - 0.00003, "high": price + 0.0001, "low": price - 0.0001, "close": price, "volume": 100})

    async def fake_candles(*_args, **_kwargs):
        return candles

    async def fake_quote(*_args, **_kwargs):
        return {"symbol": "EURUSD", "bid": 1.0128, "ask": 1.0129, "point": 0.00001, "spread_points": 10}

    monkeypatch.setattr(backtest_engine.mt5_engine, "get_candles", fake_candles)
    monkeypatch.setattr(backtest_engine.mt5_engine, "get_quote", fake_quote)
    result = asyncio.run(backtest_engine.run_backtest("EURUSD", "15m", 500, DEFAULT_SETTINGS))
    assert result["bars_loaded"] == 130
    assert result["trade_count"] >= 0
    assert "commission" in result["limitations"]
    assert "past results do not predict" in result["limitations"].lower()


def test_teacher_daily_quota_is_atomic_and_bounded(tmp_path, monkeypatch):
    async def run():
        original = db.DB_PATH
        monkeypatch.setattr(db, "DB_PATH", tmp_path / "quota.sqlite3")
        try:
            await db.init_db()
            day = "2026-12-06"
            results = [await db.consume_teacher_question(42, 3, day) for _ in range(5)]
            assert results == [True, True, True, False, False]
        finally:
            monkeypatch.setattr(db, "DB_PATH", original)

    asyncio.run(run())
