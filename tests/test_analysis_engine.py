import math

import pytest

from backend import analysis_engine
from backend.config import DEFAULT_SETTINGS


def test_bullish_pin_bar_is_detected():
    candle = {"open": 1.1010, "close": 1.1012, "high": 1.1014, "low": 1.0990}
    pin = analysis_engine.pin_bar(candle)
    assert pin is not None
    assert pin["side"] == "BUY"
    assert pin["label"] == "Bullish Pin Bar"


def test_flat_candle_is_not_a_pin_bar():
    candle = {"open": 1.1, "close": 1.1008, "high": 1.1010, "low": 1.0998}
    assert analysis_engine.pin_bar(candle) is None


def test_core_score_stays_within_documented_80_points():
    components = {
        "smc": {"side": "BUY", "strength": 100},
        "smart_money": {"side": "BUY", "strength": 100},
        "maths": {"side": "BUY", "strength": 100},
        "technical": {"side": "BUY", "strength": 100},
    }
    data = {"15m": {"components": components}, "1h": {"components": components}}
    result = analysis_engine.score_multi_timeframe(data, DEFAULT_SETTINGS["core_weights"])
    assert result["side"] == "BUY"
    assert result["core_score"] == 80
    assert result["core_score"] <= 80


def test_core_weight_validation_rejects_non_80_total():
    data = {"15m": {"components": {}}}
    with pytest.raises(ValueError, match="exactly 80"):
        analysis_engine.score_multi_timeframe(data, {"smc": 25, "smart_money": 20, "maths": 20, "technical": 14})


def test_trade_levels_always_put_sl_and_tp_on_correct_side():
    buy = analysis_engine.build_levels("BUY", 100.0, {"atr": 2.0, "support": 97.0, "resistance": 101.0})
    sell = analysis_engine.build_levels("SELL", 100.0, {"atr": 2.0, "support": 99.0, "resistance": 103.0})
    assert buy["stop_loss"] < buy["entry"] < buy["take_profit"]
    assert sell["take_profit"] < sell["entry"] < sell["stop_loss"]
    assert buy["risk_reward"] >= 1.5
    assert sell["risk_reward"] >= 1.5
