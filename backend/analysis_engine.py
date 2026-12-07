from __future__ import annotations

import math
from statistics import mean
from typing import Any


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0) for x in changes[-period:]]
    losses = [max(-x, 0) for x in changes[-period:]]
    avg_gain, avg_loss = mean(gains), mean(losses)
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def atr(candles: list[dict], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        trs.append(max(cur["high"] - cur["low"], abs(cur["high"] - prev["close"]), abs(cur["low"] - prev["close"])))
    return mean(trs[-period:]) if trs else 0.0


def pin_bar(candle: dict, max_body_fraction: float = 0.32, wick_body_ratio: float = 2.0) -> dict | None:
    span = candle["high"] - candle["low"]
    if span <= 0:
        return None
    body = abs(candle["close"] - candle["open"])
    upper = candle["high"] - max(candle["open"], candle["close"])
    lower = min(candle["open"], candle["close"]) - candle["low"]
    if body > span * max_body_fraction:
        return None
    minimum_body = max(body, span * 0.02)
    if lower >= minimum_body * wick_body_ratio and lower > upper * 1.3:
        return {"side": "BUY", "high": candle["high"], "low": candle["low"], "level": candle["low"], "label": "Bullish Pin Bar"}
    if upper >= minimum_body * wick_body_ratio and upper > lower * 1.3:
        return {"side": "SELL", "high": candle["high"], "low": candle["low"], "level": candle["high"], "label": "Bearish Pin Bar"}
    return None


def swings(candles: list[dict], depth: int = 2) -> tuple[list[dict], list[dict]]:
    highs, lows = [], []
    for i in range(depth, len(candles) - depth):
        window = candles[i - depth:i + depth + 1]
        item = candles[i]
        if item["high"] == max(c["high"] for c in window):
            highs.append({"index": i, "price": item["high"], "time": item["time"]})
        if item["low"] == min(c["low"] for c in window):
            lows.append({"index": i, "price": item["low"], "time": item["time"]})
    return highs, lows


def _zones(candles: list[dict], depth: int = 3) -> dict:
    highs, lows = swings(candles, depth)
    return {"highs": highs, "lows": lows, "resistance": highs[-1]["price"] if highs else None, "support": lows[-1]["price"] if lows else None}


def analyze_timeframe(candles: list[dict]) -> dict[str, Any]:
    if len(candles) < 60:
        raise ValueError("At least 60 MT5 candles are needed for this timeframe.")
    close = [c["close"] for c in candles]
    e9, e20, e50, e200 = ema(close, 9), ema(close, 20), ema(close, 50), ema(close, 200)
    macd_line = [a - b for a, b in zip(ema(close, 12), ema(close, 26))]
    macd_signal = ema(macd_line, 9)
    momentum = rsi(close)
    vol = atr(candles)
    current = candles[-1]
    zones = _zones(candles[:-1])
    prior_high, prior_low = zones["resistance"], zones["support"]
    structure = "RANGE"
    if len(zones["highs"]) >= 2 and len(zones["lows"]) >= 2:
        h0, h1 = zones["highs"][-2]["price"], zones["highs"][-1]["price"]
        l0, l1 = zones["lows"][-2]["price"], zones["lows"][-1]["price"]
        if h1 > h0 and l1 > l0:
            structure = "BULLISH"
        elif h1 < h0 and l1 < l0:
            structure = "BEARISH"
    bos = "NONE"
    if prior_high is not None and current["close"] > prior_high:
        bos = "BOS_UP" if structure != "BEARISH" else "CHOCH_UP"
    elif prior_low is not None and current["close"] < prior_low:
        bos = "BOS_DOWN" if structure != "BULLISH" else "CHOCH_DOWN"

    sweep = "NONE"
    if prior_high is not None and current["high"] > prior_high and current["close"] < prior_high:
        sweep = "BUY_SIDE_LIQUIDITY"
    if prior_low is not None and current["low"] < prior_low and current["close"] > prior_low:
        sweep = "SELL_SIDE_LIQUIDITY"

    fvg = None
    if len(candles) >= 3:
        left, right = candles[-3], candles[-1]
        if right["low"] > left["high"]:
            fvg = {"type": "BULLISH_FVG", "low": left["high"], "high": right["low"]}
        elif right["high"] < left["low"]:
            fvg = {"type": "BEARISH_FVG", "low": right["high"], "high": left["low"]}

    pin = pin_bar(current)
    volume_baseline = mean([c["volume"] for c in candles[-21:-1]]) if len(candles) > 21 else 0
    volume_spike = bool(volume_baseline and current["volume"] > volume_baseline * 1.8)
    fib = {}
    if prior_high is not None and prior_low is not None and prior_high > prior_low:
        width = prior_high - prior_low
        fib = {"0.382": prior_high - 0.382 * width, "0.5": prior_high - 0.5 * width, "0.618": prior_high - 0.618 * width}

    technical_side = "WAIT"
    technical_strength = 0
    if e20[-1] > e50[-1] and macd_line[-1] > macd_signal[-1] and momentum is not None and 45 <= momentum <= 72:
        technical_side, technical_strength = "BUY", 100
    elif e20[-1] < e50[-1] and macd_line[-1] < macd_signal[-1] and momentum is not None and 28 <= momentum <= 55:
        technical_side, technical_strength = "SELL", 100
    elif e20[-1] > e50[-1] and momentum is not None and momentum < 75:
        technical_side, technical_strength = "BUY", 55
    elif e20[-1] < e50[-1] and momentum is not None and momentum > 25:
        technical_side, technical_strength = "SELL", 55

    smc_side = "BUY" if bos.endswith("UP") or structure == "BULLISH" else "SELL" if bos.endswith("DOWN") or structure == "BEARISH" else "WAIT"
    smc_strength = 100 if bos != "NONE" else 65 if structure != "RANGE" else 0
    smart_side = "BUY" if sweep == "SELL_SIDE_LIQUIDITY" else "SELL" if sweep == "BUY_SIDE_LIQUIDITY" else (pin["side"] if pin else "WAIT")
    smart_strength = 100 if sweep != "NONE" else 60 if pin else 35 if volume_spike else 0
    if fib:
        near_fib = min(abs(current["close"] - p) for p in fib.values()) <= max(vol * 0.25, 1e-12)
        maths_side = "BUY" if structure == "BULLISH" else "SELL" if structure == "BEARISH" else "WAIT"
        maths_strength = 70 if near_fib and maths_side != "WAIT" else 40 if maths_side != "WAIT" else 0
    else:
        maths_side, maths_strength = "WAIT", 0

    return {
        "price": current["close"], "trend": structure, "bos_choch": bos,
        "liquidity_sweep": sweep, "fvg": fvg, "pin_bar": pin,
        "support": prior_low, "resistance": prior_high, "fib": fib,
        "ema9": e9[-1], "ema20": e20[-1], "ema50": e50[-1], "ema200": e200[-1], "rsi": momentum,
        "macd": macd_line[-1], "macd_signal": macd_signal[-1], "atr": vol,
        "volume_spike": volume_spike,
        "components": {
            "smc": {"side": smc_side, "strength": smc_strength},
            "smart_money": {"side": smart_side, "strength": smart_strength},
            "maths": {"side": maths_side, "strength": maths_strength},
            "technical": {"side": technical_side, "strength": technical_strength},
        },
    }


def score_multi_timeframe(data: dict[str, dict], weights: dict[str, float]) -> dict:
    total_weight = sum(float(weights.get(k, 0)) for k in ("smc", "smart_money", "maths", "technical"))
    if not math.isclose(total_weight, 80.0, abs_tol=0.01):
        raise ValueError("Core weights must total exactly 80 points.")
    bull, bear = 0.0, 0.0
    breakdown = {"smc": 0.0, "smart_money": 0.0, "maths": 0.0, "technical": 0.0}
    reasons = []
    for tf, result in data.items():
        tf_weight = 1.0 if tf == "15m" else 0.75 if tf == "5m" else 0.85 if tf == "1h" else 0.65
        for name, item in result["components"].items():
            points = float(weights.get(name, 0)) * float(item["strength"]) / 100 * tf_weight
            if item["side"] == "BUY":
                bull += points
                breakdown[name] += points
            elif item["side"] == "SELL":
                bear += points
                breakdown[name] += points
            if item["side"] != "WAIT" and item["strength"]:
                reasons.append(f"{tf} {name.replace('_',' ')} {item['side']}")
    # Keep displayed score in the documented 0–80 core range despite TF multipliers.
    tf_scale = sum((1.0 if tf == "15m" else 0.75 if tf == "5m" else 0.85 if tf == "1h" else 0.65) for tf in data)
    if tf_scale <= 0:
        tf_scale = 1.0
    bull, bear = bull / tf_scale, bear / tf_scale
    breakdown = {name: round(value / tf_scale, 1) for name, value in breakdown.items()}
    side = "BUY" if bull > bear else "SELL" if bear > bull else "WAIT"
    winning = max(bull, bear)
    opposition = min(bull, bear)
    core = max(0.0, min(80.0, winning - opposition * 0.55))
    total = bull + bear
    return {"side": side, "core_score": round(core, 1), "bull_points": round(bull, 1), "bear_points": round(bear, 1), "components": {k: round(v, 1) for k, v in breakdown.items()}, "agreement": round(winning / total * 100, 1) if total else 0, "reasons": reasons, "timeframes": data}


def predictive_trend(candles: list[dict]) -> dict:
    """Bounded heuristic trend strength from historical candles; confidence is not probability."""
    if len(candles) < 30:
        return {"side": "WAIT", "trend_score": 0, "confidence": 0, "method": "EMA/slope heuristic", "reason": "At least 30 candles are needed."}
    closes = [float(c["close"]) for c in candles if float(c.get("close", 0)) > 0]
    if len(closes) < 30:
        return {"side": "WAIT", "trend_score": 0, "confidence": 0, "method": "EMA/slope heuristic", "reason": "Candle data is incomplete."}
    fast = ema(closes, 9)[-1]
    slow = ema(closes, 21)[-1]
    base = ema(closes, 50)[-1] if len(closes) >= 50 else ema(closes, len(closes) - 1)[-1]
    recent = closes[-1] / closes[-11] - 1
    spread = (fast - slow) / max(closes[-1], 1e-12)
    signed = max(-1.0, min(1.0, spread * 500 + recent * 30 + (1 if closes[-1] >= base else -1) * 0.15))
    side = "BUY" if signed > 0.08 else "SELL" if signed < -0.08 else "WAIT"
    strength = round(abs(signed) * 100)
    return {"side": side, "trend_score": round(signed * 100, 1), "confidence": max(0, min(100, strength)), "method": "EMA 9/21/50 alignment + 10-candle return", "reason": "Historical trend strength only; not a forecast guarantee."}


def build_levels(side: str, entry: float, analysis: dict, min_rr: float = 1.5, pip_size: float | None = None, settings: dict | None = None) -> dict:
    cfg = settings or {}
    atr_value = max(float(analysis.get("atr") or 0), entry * 0.00001)
    pip = float(pip_size or entry * 0.0001)
    stop_distance = atr_value * float(cfg.get("atr_sl_multiplier", 1.5))
    stop_distance = max(float(cfg.get("min_sl_pips", 15)) * pip, min(float(cfg.get("max_sl_pips", 30)) * pip, stop_distance))
    target_distance = max(atr_value * float(cfg.get("atr_tp_multiplier", 3.0)), stop_distance * min_rr)
    stop = entry - stop_distance if side == "BUY" else entry + stop_distance
    target = entry + target_distance if side == "BUY" else entry - target_distance
    return {"entry": entry, "stop_loss": stop, "take_profit": target, "risk_reward": round(target_distance / stop_distance, 2), "stop_distance": stop_distance, "target_distance": target_distance}

