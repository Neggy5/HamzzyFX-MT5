from __future__ import annotations

from typing import Any

from . import ai_engine, analysis_engine, db, mt5_engine, news_engine, strategy_engine


def _pin_hitted(candles: list[dict]) -> dict | None:
    if len(candles) < 3:
        return None
    pin = analysis_engine.pin_bar(candles[-2])
    if not pin:
        return None
    current = candles[-1]
    if pin["side"] == "BUY" and current["low"] <= pin["high"] and current["close"] > pin["high"]:
        return {**pin, "status": "PIN HITTED", "retest_time": current["time"]}
    if pin["side"] == "SELL" and current["high"] >= pin["low"] and current["close"] < pin["low"]:
        return {**pin, "status": "PIN HITTED", "retest_time": current["time"]}
    return None


async def analyze_pair(pair: str, requested_timeframes: list[str] | None = None, save: bool = True, include_ai: bool = True, selected_strategies: list[str] | None = None) -> dict[str, Any]:
    settings = await db.get_settings()
    pair = pair.strip().upper()
    if pair not in settings["pairs"]:
        raise ValueError(f"{pair} is not in the active Admin watchlist.")
    timeframes = requested_timeframes or settings["timeframes"]
    if any(tf not in settings["timeframes"] for tf in timeframes):
        raise ValueError("One or more selected timeframes are disabled in Admin Settings.")
    candles_by_tf: dict[str, list[dict]] = {}
    analyses = {}
    for timeframe in timeframes:
        candles_by_tf[timeframe] = await mt5_engine.get_candles(pair, timeframe, 220, settings)
        analysis = analysis_engine.analyze_timeframe(candles_by_tf[timeframe])
        if not settings["features"].get("pin_bar", True):
            analysis["pin_bar"] = None
            analysis["components"]["smart_money"]["strength"] = min(analysis["components"]["smart_money"]["strength"], 35)
            if analysis["components"]["smart_money"]["side"] in {"BUY", "SELL"} and analysis["liquidity_sweep"] == "NONE":
                analysis["components"]["smart_money"]["side"] = "WAIT"
        analyses[timeframe] = analysis

    core = analysis_engine.score_multi_timeframe(analyses, settings["core_weights"])
    strategy_selection = selected_strategies if selected_strategies is not None else settings.get("strategy_defaults", {"ict": True, "trend": True, "ftmo_safe": True})
    strategy_result = strategy_engine.evaluate(analyses, candles_by_tf, strategy_selection, pair)
    core_side = core["side"] if core["core_score"] >= 35 else "WAIT"
    if strategy_result["side"] != core_side or strategy_result["side"] == "WAIT":
        core_side = "WAIT"
    main_tf = "15m" if "15m" in analyses else timeframes[0]
    main_analysis = analyses[main_tf]
    quote = await mt5_engine.get_quote(pair, settings)
    entry = quote["ask"] if core_side == "BUY" else quote["bid"]
    pip_size = quote["point"] * (10 if quote["digits"] in {3, 5} else 1)
    levels = analysis_engine.build_levels(core_side, entry, main_analysis, pip_size=pip_size, settings=settings) if core_side in {"BUY", "SELL"} else {"entry": entry, "stop_loss": None, "take_profit": None, "risk_reward": None}
    pin_hit = _pin_hitted(candles_by_tf[main_tf]) if settings["features"].get("pin_bar", True) else None
    if pin_hit and pin_hit["side"] == core_side:
        core["core_score"] = min(80.0, core["core_score"] + 15.0)
        core["reasons"].append("📌 PIN HITTED: retest rejection confirmed")

    ai = {"enabled": False, "score": 0, "side": "WAIT", "reason": "AI OFF (80% Score)"}
    if include_ai and core_side in {"BUY", "SELL"} and settings["features"].get("ai_scoring", True) and settings.get("ai", {}).get("enabled", True):
        ai = await ai_engine.score_signal(pair, core_side, core, candles_by_tf)
    final_score = min(100.0, core["core_score"] + float(ai.get("score", 0)))
    threshold = float(settings["score_threshold"])
    side = core_side if core_side in {"BUY", "SELL"} and final_score >= threshold else "WAIT"
    ai_conflict = bool(ai.get("enabled") and ai.get("side") != core_side)
    ai_low_confidence = bool(ai.get("enabled") and float(ai.get("confidence", 0)) <= float(settings.get("ai_min_confidence", 70)))
    if ai_conflict or ai_low_confidence:
        side = "WAIT"
    news = await news_engine.news_guard(pair, "REAL", settings)
    if news and news["blocked"]:
        side = "WAIT"
    reasons = list(core["reasons"])
    if news and news["blocked"]:
        reasons.append(f"Blocked by News Filter: {news['event']['title']} ({news['minutes']} min).")
    if ai.get("reason") and ai.get("enabled"):
        reasons.append(f"AI: {ai['reason']}")
    details = {
        "core": {"score": core["core_score"], "out_of": 80, "components": core["components"], "bull_points": core["bull_points"], "bear_points": core["bear_points"], "agreement": core["agreement"]},
        "ai": {"status": "ON" if ai.get("enabled") else "OFF (80% Score)", "score": ai.get("score", 0), "out_of": 20, "side": ai.get("side"), "confidence": ai.get("confidence"), "reason": ai.get("reason")},
        "patterns": {tf: {**{k: item.get(k) for k in ("trend", "bos_choch", "liquidity_sweep", "fvg", "pin_bar", "support", "resistance", "rsi", "ema20", "ema50", "macd", "atr", "volume_spike")}, "as_of": candles_by_tf[tf][-1]["time"]} for tf, item in analyses.items()},
        "pin_hitted": pin_hit, "reasons": reasons, "market_source": "MT5", "symbol": quote["symbol"], "spread_points": quote["spread_points"], "analysis_direction": core_side,
        "news_warning": news["warning"] if news else None, "news_event": news["event"] if news else None,
        "strategies": strategy_result,
        "ai_conflict": ai_conflict, "ai_confidence_blocked": ai_low_confidence,
    }
    signal = {"pair": pair, "timeframe": main_tf, "side": side, "score": round(final_score, 1), "core_score": round(core["core_score"], 1), "ai_score": float(ai.get("score", 0)), "entry": levels["entry"], "stop_loss": levels["stop_loss"], "take_profit": levels["take_profit"], "risk_reward": levels["risk_reward"], "details": details}
    if side == "WAIT":
        signal["details"]["wait_reason"] = news["warning"] if news and news["blocked"] else "AI and core do not agree; waiting." if ai_conflict else "AI confidence is at or below the configured minimum; waiting." if ai_low_confidence else strategy_result["reason"] if strategy_result["side"] == "WAIT" else "Core evidence is WAIT or final score is below the Admin threshold. AI cannot change this to a trade."
    if save:
        signal["id"] = await db.insert_signal(signal)
    return signal


async def best_pair(allowed_pairs: list[str] | None = None, include_ai: bool = True) -> dict | None:
    settings = await db.get_settings()
    rows = []
    for pair in allowed_pairs or settings["pairs"]:
        try:
            result = await analyze_pair(pair, include_ai=include_ai)
            if result["side"] in {"BUY", "SELL"}:
                rows.append(result)
        except (RuntimeError, ValueError):
            continue
    return max(rows, key=lambda row: row["score"], default=None)
