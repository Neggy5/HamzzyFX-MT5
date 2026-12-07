from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

from .config import TIMEZONE

STRATEGIES = {
    "ict": "ICT — liquidity sweep, imbalance, structure and London/New York window",
    "trend": "Trend — H1 EMA 50/200 direction with RSI confirmation",
    "mamba": "Mamba — simplified sweep, FVG and EMA 50 alignment",
    "price_action": "Price Action — pin bar rejection near support or resistance",
    "scalping": "Scalping — 5-minute momentum and candle confirmation",
    "intraday": "Intraday — M15 entry with H1 trend alignment",
    "swing": "Swing — H4 structure with H1 trend confirmation",
    "gold": "Gold — XAU volatility and spread aware M15/H1 trend setup",
    "btc": "BTC — BTC volatility and spread aware M15/H1 trend setup",
    "range": "Range — support/resistance reversion while structure is sideways",
    "breakout": "Breakout — confirmed structure break with volume expansion",
    "ftmo_safe": "FTMO Safe — mandatory risk guard; it does not generate entries",
}


def _in_killzone(epoch: int) -> bool:
    local = datetime.fromtimestamp(int(epoch), ZoneInfo(TIMEZONE))
    minute = local.hour * 60 + local.minute
    return 8 * 60 <= minute < 11 * 60 or 13 * 60 <= minute < 16 * 60


def _rule_signals(analyses: dict, candles_by_tf: dict) -> dict[str, dict]:
    out: dict[str, dict] = {}
    m15 = analyses.get("15m") or analyses.get("5m")
    h1 = analyses.get("1h")
    m5 = analyses.get("5m")

    # Trend filter: higher-timeframe 50/200 alignment and entry-timeframe RSI.
    if m15 and h1 and h1.get("ema200") is not None:
        side = "BUY" if h1["ema50"] > h1["ema200"] and m15["price"] > h1["ema50"] else "SELL" if h1["ema50"] < h1["ema200"] and m15["price"] < h1["ema50"] else "WAIT"
        rsi = m15.get("rsi")
        if side == "BUY" and (rsi is None or rsi >= 70): side = "WAIT"
        if side == "SELL" and (rsi is None or rsi <= 30): side = "WAIT"
        out["trend"] = {"side": side, "reason": "H1 EMA 50/200 and M15 RSI filter"}

    if m15:
        sweep = m15.get("liquidity_sweep")
        fvg = m15.get("fvg") or {}
        fvg_side = "BUY" if fvg.get("type") == "BULLISH_FVG" else "SELL" if fvg.get("type") == "BEARISH_FVG" else "WAIT"
        time_ok = bool(candles_by_tf.get("15m") and _in_killzone(candles_by_tf["15m"][-1]["time"]))
        sweep_side = "BUY" if sweep == "SELL_SIDE_LIQUIDITY" else "SELL" if sweep == "BUY_SIDE_LIQUIDITY" else "WAIT"
        ict_side = sweep_side if sweep_side == fvg_side and time_ok else "WAIT"
        out["ict"] = {"side": ict_side, "reason": "15m liquidity sweep + aligned FVG in London/New York window" if ict_side != "WAIT" else "ICT requires an aligned sweep/FVG in the configured killzone"}
        ema50 = m15.get("ema50")
        mamba_side = sweep_side if sweep_side == fvg_side and ema50 is not None and ((sweep_side == "BUY" and m15["price"] > ema50) or (sweep_side == "SELL" and m15["price"] < ema50)) and time_ok else "WAIT"
        out["mamba"] = {"side": mamba_side, "reason": "15m sweep + FVG + EMA 50 + killzone" if mamba_side != "WAIT" else "Mamba requires aligned sweep, FVG, EMA 50 and killzone"}
        pin = m15.get("pin_bar") or {}
        support, resistance, price = m15.get("support"), m15.get("resistance"), m15["price"]
        near = max(float(m15.get("atr") or 0) * 0.35, abs(price) * 0.0001)
        pin_side = pin.get("side", "WAIT")
        if pin_side == "BUY" and (support is None or abs(price - support) > near): pin_side = "WAIT"
        if pin_side == "SELL" and (resistance is None or abs(price - resistance) > near): pin_side = "WAIT"
        out["price_action"] = {"side": pin_side, "reason": "Pin bar rejection near a recent structure level" if pin_side != "WAIT" else "No confirmed pin bar rejection near support/resistance"}
        if m15.get("trend") == "RANGE" and support is not None and resistance is not None and resistance > support:
            width = resistance - support
            range_side = "BUY" if price <= support + width * 0.2 else "SELL" if price >= resistance - width * 0.2 else "WAIT"
        else:
            range_side = "WAIT"
        out["range"] = {"side": range_side, "reason": "Range boundary reversion candidate" if range_side != "WAIT" else "No sideways boundary setup"}
        bos = m15.get("bos_choch", "NONE")
        breakout_side = "BUY" if bos in {"BOS_UP", "CHOCH_UP"} else "SELL" if bos in {"BOS_DOWN", "CHOCH_DOWN"} else "WAIT"
        if not m15.get("volume_spike"):
            breakout_side = "WAIT"
        out["breakout"] = {"side": breakout_side, "reason": "Structure break with volume expansion" if breakout_side != "WAIT" else "Breakout needs a structure break and volume expansion"}

    if m5:
        pin = m5.get("pin_bar") or {}
        side = pin.get("side", "WAIT")
        if side == "BUY" and not (m5.get("ema9") and m5["price"] > m5["ema9"]): side = "WAIT"
        if side == "SELL" and not (m5.get("ema9") and m5["price"] < m5["ema9"]): side = "WAIT"
        out["scalping"] = {"side": side, "reason": "5m pin rejection aligned with EMA 9" if side != "WAIT" else "Scalping requires enabled 5m candles and aligned pin/EMA confirmation"}

    if m15 and h1:
        side = "BUY" if m15.get("ema9", 0) > m15.get("ema20", 0) and h1.get("ema50", 0) > h1.get("ema200", 0) else "SELL" if m15.get("ema9", 0) < m15.get("ema20", 0) and h1.get("ema50", 0) < h1.get("ema200", 0) else "WAIT"
        out["intraday"] = {"side": side, "reason": "M15 momentum aligned with H1 trend" if side != "WAIT" else "Intraday needs M15 momentum and H1 trend agreement"}

    h4 = analyses.get("4h")
    if h4 and h1:
        side = "BUY" if h4.get("ema50", 0) > h4.get("ema200", 0) and h1.get("ema50", 0) > h1.get("ema200", 0) else "SELL" if h4.get("ema50", 0) < h4.get("ema200", 0) and h1.get("ema50", 0) < h1.get("ema200", 0) else "WAIT"
        out["swing"] = {"side": side, "reason": "H4 and H1 trend alignment" if side != "WAIT" else "Swing needs H4 and H1 trend agreement"}

    # Instrument presets reuse observable broker candles/quotes; no synthetic feeds.
    if m15 and h1:
        base = out.get("intraday", {}).get("side", "WAIT")
        out["gold"] = {"side": base, "reason": "Gold profile uses intraday trend logic; symbol and spread are checked at execution"}
        out["btc"] = {"side": base, "reason": "BTC profile uses intraday trend logic; broker BTC symbol and spread are checked at execution"}
    return out


def evaluate(analyses: dict, candles_by_tf: dict, enabled: list[str] | dict, pair: str | None = None) -> dict:
    selected = [name for name, active in enabled.items() if active] if isinstance(enabled, dict) else list(enabled or [])
    symbol = str(pair or "").upper()
    selected = [name for name in selected if name in STRATEGIES and name != "ftmo_safe" and (name != "gold" or "XAU" in symbol) and (name != "btc" or "BTC" in symbol)]
    rules = _rule_signals(analyses, candles_by_tf)
    votes = [(name, rules.get(name, {}).get("side", "WAIT"), rules.get(name, {}).get("reason", "Required timeframe is disabled")) for name in selected]
    active_votes = [(name, side, reason) for name, side, reason in votes if side in {"BUY", "SELL"}]
    directions = {side for _, side, _ in active_votes}
    if not selected:
        side, reason = "WAIT", "No entry strategy is enabled. FTMO Safe is only a mandatory risk guard."
    elif len(directions) > 1:
        side, reason = "WAIT", "Enabled strategy signals disagree; waiting for agreement."
    elif not active_votes:
        side, reason = "WAIT", "No enabled strategy has a confirmed entry setup."
    else:
        side = next(iter(directions))
        reason = "; ".join(f"{name.upper()}: {detail}" for name, _, detail in active_votes)
    return {"side": side, "selected": selected, "votes": {name: {"side": vote, "reason": detail} for name, vote, detail in votes}, "reason": reason}
