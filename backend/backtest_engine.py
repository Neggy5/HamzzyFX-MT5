from __future__ import annotations

from . import analysis_engine, db, mt5_engine


async def run_backtest(pair: str, timeframe: str, bars: int, settings: dict) -> dict:
    pair = pair.strip().upper()
    if pair not in settings["pairs"] or timeframe not in settings["timeframes"]:
        raise ValueError("Choose an enabled MT5 pair and timeframe.")
    bars = max(100, min(int(bars), 1000))
    candles = await mt5_engine.get_candles(pair, timeframe, bars, settings)
    if len(candles) < 100:
        raise ValueError("At least 100 historical candles are required for a replay.")
    quote = await mt5_engine.get_quote(pair, settings)
    spread = max(0.0, quote["ask"] - quote["bid"])
    digits = quote.get("digits")
    pip_size = quote["point"] * (10 if digits in {3, 5} else 1) if digits is not None else (0.01 if "JPY" in pair or "XAU" in pair else 0.0001)
    trades: list[dict] = []
    equity_r = peak_r = max_drawdown_r = 0.0
    index = 60
    while index < len(candles) - 1:
        window = candles[index - 59:index + 1]
        try:
            technical = analysis_engine.analyze_timeframe(window)
            core = analysis_engine.score_multi_timeframe({timeframe: technical}, settings["core_weights"])
        except ValueError:
            index += 1
            continue
        side = core["side"]
        if side == "WAIT" or core["core_score"] < float(settings["score_threshold"]):
            index += 1
            continue
        entry_bar = candles[index + 1]
        entry = float(entry_bar["open"]) + (spread if side == "BUY" else 0.0)
        levels = analysis_engine.build_levels(side, entry, technical, pip_size=pip_size, settings=settings)
        stop, target = float(levels["stop_loss"]), float(levels["take_profit"])
        risk = abs(entry - stop)
        if risk <= 0 or (side == "BUY" and (stop >= entry or target <= entry)) or (side == "SELL" and (stop <= entry or target >= entry)):
            index += 1
            continue
        outcome, exit_index, exit_price = 0.0, min(index + 50, len(candles) - 1), None
        for future_index in range(index + 1, min(index + 51, len(candles))):
            candle = candles[future_index]
            if side == "BUY":
                stop_hit = float(candle["low"]) <= stop
                target_hit = float(candle["high"]) >= target
                if stop_hit:
                    exit_price, outcome = stop, -1.0
                elif target_hit:
                    exit_price, outcome = target, (target - entry) / risk
            else:
                stop_hit = float(candle["high"]) + spread >= stop
                target_hit = float(candle["low"]) + spread <= target
                if stop_hit:
                    exit_price, outcome = stop, -1.0
                elif target_hit:
                    exit_price, outcome = target, (entry - target) / risk
            if exit_price is not None:
                exit_index = future_index
                break
        if exit_price is None:
            last = candles[exit_index]
            exit_price = float(last["close"]) if side == "BUY" else float(last["close"]) + spread
            outcome = (exit_price - entry) / risk if side == "BUY" else (entry - exit_price) / risk
        # Entry/exit prices account for the current spread estimate; other costs are not modeled.
        trades.append({"side": side, "entry_time": entry_bar["time"], "exit_time": candles[exit_index]["time"], "r": round(outcome, 3), "core_score": round(core["core_score"], 1)})
        equity_r += outcome
        peak_r = max(peak_r, equity_r)
        max_drawdown_r = max(max_drawdown_r, peak_r - equity_r)
        index = exit_index + 1
    wins = sum(1 for trade in trades if trade["r"] > 0)
    return {
        "pair": pair, "symbol": quote["symbol"], "timeframe": timeframe,
        "bars_loaded": len(candles), "trade_count": len(trades), "wins": wins,
        "losses": len(trades) - wins,
        "win_rate": round(wins * 100 / len(trades), 1) if trades else None,
        "net_r": round(sum(trade["r"] for trade in trades), 2),
        "max_drawdown_r": round(max_drawdown_r, 2), "spread_points": quote["spread_points"],
        "trades": trades[-100:],
        "limitations": "Historical single-timeframe CORE replay. No future bars are used for entries. Spread uses the current quote as a fixed estimate; commission, swaps, historical variable spread, latency, slippage, and multi-timeframe confirmation are not modeled. Past results do not predict live outcomes.",
    }
