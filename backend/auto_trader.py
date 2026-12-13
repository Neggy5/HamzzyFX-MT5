"""AI-driven automatic DEMO trading.

Periodically asks the configured AI provider (OpenAI-compatible endpoint) to analyze
recent candles and decide BUY / SELL / WAIT per pair. Accepted decisions are executed
on the ADMIN demo account via demo_engine (journal mode DEMO — simulation only, never
a real MT5 order). Configured via /api/admin/auto-trade and the mini app admin card.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone

import aiosqlite
import httpx

from . import analysis_engine, copy_trader, db, demo_engine, mt5_engine, news_engine, telegram_notify
from .ai_engine import settings_for_ai
from .config import ADMIN_IDS, DB_PATH

log = logging.getLogger(__name__)
_cycle_lock = asyncio.Lock()


@contextlib.asynccontextmanager
async def _db_write():
    async with aiosqlite.connect(DB_PATH) as conn:
        yield conn

TIMEFRAME = "15m"
CANDLES = 60
COOLDOWN_MINUTES = 45
PROMPT = (
    "You are a disciplined forex trading assistant running a DEMO (simulated) account. "
    "Analyze the candles and supplied multi-timeframe market structure and decide ONE trade. "
    "Prefer alignment across 5m, 15m, 1h and 4h; never invent missing data. Rules: risk-reward at least 1:1.5, "
    "stop-loss must be a sane distance (10-60 pips for FX, wider for gold/crypto/indices), "
    "be selective: answer WAIT unless the setup is clear. "
    "Reply with ONLY a JSON object, no markdown, no explanation outside JSON, "
    'exactly: {"pair": "<pair>", "side": "BUY"|"SELL"|"WAIT", "sl_pips": <number>, "tp_pips": <number>, "confidence": <0-100>, "reason": "<max 140 chars>"}'
)


def _pip_size(spec: dict) -> float:
    point = float(spec.get("point") or 0.0001)
    return point * (10 if int(spec.get("digits") or 5) in {3, 5} else 1)


def _candle_block(candles: list[dict], quote: dict) -> str:
    lines = [f"now bid={quote['bid']} ask={quote['ask']} spread={quote.get('spread_points', 0):.1f}pt"]
    for c in candles:
        ts = c.get("time")
        stamp = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%m-%d %H:%M") if ts else "?"
        lines.append(f"{stamp} O={c['open']} H={c['high']} L={c['low']} C={c['close']}")
    return "\n".join(lines)


def _parse_decision(text: str) -> dict | None:
    text = (text or "").strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    side = str(data.get("side", "")).upper()
    if side not in {"BUY", "SELL", "WAIT"}:
        return None
    try:
        data["sl_pips"] = float(data.get("sl_pips") or 0)
        data["tp_pips"] = float(data.get("tp_pips") or 0)
        data["confidence"] = float(data.get("confidence") or 0)
        if not all(math.isfinite(data[k]) for k in ("sl_pips", "tp_pips", "confidence")):
            return None
        if side != "WAIT" and (data["sl_pips"] <= 0 or data["tp_pips"] <= 0):
            return None
        if not 0 <= data["confidence"] <= 100:
            return None
    except (TypeError, ValueError):
        return None
    data["pair"] = str(data.get("pair", "")).upper()
    data["reason"] = str(data.get("reason", ""))[:200]
    return data


async def _ask_ai(candles: list[dict], quote: dict, pair: str, mtf_context: dict | None = None) -> dict | None:
    ai = await settings_for_ai()
    if not ai.get("api_key") or not ai.get("enabled"):
        raise RuntimeError("AI provider is not configured or disabled.")
    body = {
        "model": ai["model"],
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"Pair: {pair}\nMulti-timeframe market structure: {json.dumps(mtf_context or {}, ensure_ascii=False)}\n\nRecent {TIMEFRAME} candles (UTC):\n" + _candle_block(candles, quote)},
        ],
        "temperature": 0.2,
        "max_tokens": 300,
    }
    url = ai["base_url"].rstrip("/") + "/chat/completions"
    last_error: Exception | None = None
    for attempt in range(3):
        if attempt:
            await asyncio.sleep(4 * attempt)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
                response = await client.post(url, headers={"Authorization": f"Bearer {ai['api_key']}"}, json=body)
                response.raise_for_status()
                payload = response.json()
            decision = _parse_decision(payload["choices"][0]["message"]["content"])
            if decision:
                return decision
            last_error = RuntimeError(f"unparseable AI answer: {payload['choices'][0]['message']['content'][:120]}")
        except (httpx.HTTPError, KeyError, IndexError, json.JSONDecodeError) as exc:
            last_error = exc
    raise RuntimeError(f"AI request failed after retries: {last_error}")


async def _yahoo_symbol(pair: str) -> str:
    mapping = {"XAUUSD": "GC=F", "XAGUSD": "SI=F", "BTCUSD": "BTC-USD", "ETHUSD": "ETH-USD",
               "US30": "^DJI", "NAS100": "^NDX", "SPX500": "^GSPC", "UK100": "^FTSE", "GER40": "^GDAXI",
               "USOIL": "CL=F", "UKOIL": "BZ=F"}
    return mapping.get(pair.upper(), pair.upper() + "=X")


async def _yahoo_candles(pair: str, count: int = CANDLES) -> list[dict]:
    """Free 15m OHLC candles from Yahoo Finance (no key) — MetaApi's market-data feed can lag days."""
    symbol = await _yahoo_symbol(pair)
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "Mozilla/5.0"}) as client:
        response = await client.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}", params={"interval": "15m", "range": "5d"})
        response.raise_for_status()
        result = response.json()["chart"]["result"]
        if not result:
            raise RuntimeError(f"no Yahoo data for {symbol}")
        stamps = result[0].get("timestamp") or []
        quote = (result[0].get("indicators", {}).get("quote") or [{}])[0]
        rows = []
        for i, ts in enumerate(stamps):
            try:
                if quote["close"][i] is None:
                    continue
                rows.append({"time": int(ts), "open": float(quote["open"][i]), "high": float(quote["high"][i]), "low": float(quote["low"][i]), "close": float(quote["close"][i]), "volume": float(quote.get("volume", [0] * len(stamps))[i] or 0)})
            except (TypeError, KeyError, IndexError, ValueError):
                continue
        return rows[-count:]


async def _fresh_candles(pair: str, settings: dict) -> list[dict]:
    """MetaApi candles if fresh, else Yahoo; raise if both stale."""
    try:
        candles = await mt5_engine.get_candles(pair, TIMEFRAME, CANDLES, settings)
        if candles and (time.time() - candles[-1]["time"]) / 60 <= 45:
            return candles
    except (RuntimeError, ValueError):
        pass
    candles = await _yahoo_candles(pair)
    if candles and (time.time() - candles[-1]["time"]) / 60 <= 45:
        return candles
    raise RuntimeError("no fresh candle feed (MT5 and Yahoo both stale/unavailable)")


async def _record_quote_candles(pairs: list[str], settings: dict) -> None:
    """Build our own 15m OHLC history from live MetaApi quotes (MetaApi candle feeds are stale)."""
    bucket = int(time.time()) // 900 * 900
    async with _db_write() as conn:
        await conn.execute("CREATE TABLE IF NOT EXISTS ai_candles(pair TEXT NOT NULL, bucket INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL, PRIMARY KEY(pair, bucket))")
        for pair in pairs:
            try:
                quote = await mt5_engine.get_quote(pair, settings)
            except (RuntimeError, ValueError):
                continue
            mid = (float(quote["bid"]) + float(quote["ask"])) / 2
            await conn.execute("INSERT OR IGNORE INTO ai_candles(pair,bucket,open,high,low,close) VALUES(?,?,?,?,?,?)", (pair, bucket, mid, mid, mid, mid))
            await conn.execute("UPDATE ai_candles SET high=MAX(high,?), low=MIN(low,?), close=? WHERE pair=? AND bucket=?", (mid, mid, mid, pair, bucket))
        await conn.commit()


async def _recorded_candles(pair: str) -> list[dict]:
    async with _db_write() as conn:
        conn.row_factory = None
        async with conn.execute("SELECT bucket, open, high, low, close FROM ai_candles WHERE pair=? ORDER BY bucket DESC LIMIT ?", (pair, CANDLES)) as cur:
            rows = await cur.fetchall()
    return [{"time": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": 0.0} for r in reversed(rows)]


async def run_cycle(context=None) -> dict:
    """Run one serialized AI DEMO scan. Concurrent scheduler/API calls are ignored."""
    if _cycle_lock.locked():
        return {"skipped": "another auto-trade cycle is already running"}
    async with _cycle_lock:
        return await _run_cycle_locked(context)


async def _run_cycle_locked(context=None) -> dict:
    """Implementation for the serialized DEMO-only scan."""
    settings = await db.get_settings()
    config = await db.get_setting("ai_auto_trade", {})
    if not config.get("enabled"):
        return {"skipped": "disabled"}
    if await db.get_setting("bot_paused", False):
        return {"skipped": "bot paused"}
    paused_until = await db.get_setting("ai_auto_paused_until", "")
    if paused_until:
        try:
            if datetime.fromisoformat(paused_until) > datetime.now(timezone.utc):
                return {"skipped": "AI auto-trading is in its loss-limit cool-off period", "paused_until": paused_until}
        except (TypeError, ValueError):
            log.warning("Ignoring invalid ai_auto_paused_until setting")
    user_id = int(config.get("user_id") or next(iter(ADMIN_IDS)))
    allowed_pairs = {str(p).upper() for p in settings.get("pairs", [])}
    requested_pairs = config.get("pairs") or list(allowed_pairs)[:4]
    pairs = [str(p).upper() for p in requested_pairs if str(p).upper() in allowed_pairs][:6]
    if not pairs:
        return {"skipped": "no valid trading pairs configured", "allowed_pairs": sorted(allowed_pairs)}
    confidence_min = float(config.get("confidence_min", 80))
    max_open = int(config.get("max_open", 3))
    volume = float(config.get("volume", 0.01))
    open_rows = await db.open_trades(user_id, "DEMO")
    try:
        await _record_quote_candles(pairs, settings)
    except Exception as exc:
        log.warning("ai candle recorder failed: %s", exc)
    def _meta(row: dict) -> dict:
        meta = row.get("meta")
        if isinstance(meta, str):
            try:
                return json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                return {}
        return meta if isinstance(meta, dict) else {}
    open_auto = [t for t in open_rows if _meta(t).get("ai_auto")]
    decisions = []
    executed = None
    now = time.time()
    for pair in pairs:
        try:
            last = await db.get_setting(f"ai_auto_last:{pair}", 0)
            if now - float(last) < COOLDOWN_MINUTES * 60:
                decisions.append({"pair": pair, "side": "SKIP", "reason": "cooldown"})
                continue
            try:
                candles = await _fresh_candles(pair, settings)
            except RuntimeError:
                candles = []
            if len(candles) < 12:
                candles = await _recorded_candles(pair)
            if len(candles) < 12:
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"building live candle history ({len(candles)}/12 bars so far — ready in a few hours)"})
                continue
            quote = await mt5_engine.get_quote(pair, settings)
            # Multi-timeframe technical confirmation: higher timeframes must not
            # materially oppose the AI's proposed direction.
            mtf = {}
            mtf_sides = {}
            for tf in ("5m", "15m", "1h", "4h"):
                try:
                    tf_candles = candles if tf == "15m" else await mt5_engine.get_candles(pair, tf, 100, settings)
                    if len(tf_candles) >= 50:
                        # Reject stale higher-timeframe candles (up to 3h for H1,
                        # 12h for H4); do not trade on a frozen feed.
                        max_age = {"5m": 20, "15m": 45, "1h": 180, "4h": 720}[tf]
                        if (time.time() - int(tf_candles[-1].get("time") or 0)) / 60 > max_age:
                            continue
                        mtf[tf] = analysis_engine.analyze_timeframe(tf_candles)
                        structure = str(mtf[tf].get("trend", "RANGE")).upper()
                        mtf_sides[tf] = "BUY" if structure == "BULLISH" else "SELL" if structure == "BEARISH" else "WAIT"
                except (RuntimeError, ValueError, KeyError, TypeError):
                    continue
            decision = await _ask_ai(candles, quote, pair, {tf: {"structure": a.get("trend"), "bos_choch": a.get("bos_choch"), "rsi": a.get("rsi"), "ema20": a.get("ema20"), "ema50": a.get("ema50"), "atr": a.get("atr")} for tf, a in mtf.items()})
            if decision is None:
                decisions.append({"pair": pair, "side": "ERROR", "reason": "AI returned unparseable answer"})
                continue
            decision["pair"] = pair
            decisions.append({k: decision.get(k) for k in ("pair", "side", "sl_pips", "tp_pips", "confidence", "reason")})
            await db.set_setting(f"ai_auto_last:{pair}", now)
            if decision["side"] == "WAIT" or decision["confidence"] < confidence_min:
                continue
            # Require 1h/4h trend alignment; missing higher-TF data means no trade.
            higher = [mtf_sides.get(tf, "WAIT") for tf in ("1h", "4h")]
            if any(side != decision["side"] for side in higher):
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"higher-timeframe disagreement (1h={higher[0]}, 4h={higher[1]})"})
                continue
            # Respect the existing economic calendar filter when enabled.
            news = await news_engine.news_guard(pair, "DEMO", settings)
            if news and news.get("blocked"):
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"high-impact news window: {news.get('event', {}).get('title', 'event')}"})
                continue
            # Enforce a configurable daily trade cap.
            max_daily = max(1, min(50, int(config.get("max_daily_trades", 8))))
            day_start = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
            async with _db_write() as conn:
                cur = await conn.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND mode='DEMO' AND opened_at>=? AND json_extract(meta,'$.ai_auto')=1", (user_id, day_start))
                daily_count = int((await cur.fetchone())[0] or 0)
            if daily_count >= max_daily:
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"daily AI trade limit reached ({max_daily})"})
                break
            # Keep position size fixed: model confidence is not a reliable basis for leverage.
            trade_volume = volume
            if len(open_auto) + (1 if executed else 0) >= max_open:
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"max open AI demo trades ({max_open}) reached"})
                break
            spec = await mt5_engine.get_symbol_spec(pair, settings)
            pip = _pip_size(spec)
            sl_pips = float(decision["sl_pips"])
            tp_pips = float(decision["tp_pips"])
            # Reject malformed/over-sized model outputs and weak reward-to-risk setups.
            if not (1.0 <= sl_pips <= 60.0 and 1.0 <= tp_pips <= 300.0):
                decisions.append({"pair": pair, "side": "SKIP", "reason": "AI stop/target distance outside configured limits"})
                continue
            if tp_pips / sl_pips < 1.5:
                decisions.append({"pair": pair, "side": "SKIP", "reason": "reward-to-risk below 1:1.5"})
                continue
            bid, ask = float(quote["bid"]), float(quote["ask"])
            if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
                decisions.append({"pair": pair, "side": "SKIP", "reason": "invalid market quote"})
                continue
            spread = ask - bid
            if spread > sl_pips * pip * 0.10:
                decisions.append({"pair": pair, "side": "SKIP", "reason": "spread is too large relative to stop loss"})
                continue
            if any(str(t.get("pair", "")).upper() == pair.upper() for t in open_auto):
                decisions.append({"pair": pair, "side": "SKIP", "reason": "an AI trade is already open on this pair"})
                continue
            entry = ask if decision["side"] == "BUY" else bid
            sl = entry - decision["sl_pips"] * pip if decision["side"] == "BUY" else entry + decision["sl_pips"] * pip
            tp = entry + decision["tp_pips"] * pip if decision["side"] == "BUY" else entry - decision["tp_pips"] * pip
            digits = int(spec.get("digits") or 5)
            signal = {
                "id": None,
                "pair": pair,
                "side": decision["side"],
                "entry": round(entry, digits),
                "stop_loss": round(sl, digits),
                "take_profit": round(tp, digits),
                "score": decision["confidence"],
                "core_score": decision["confidence"],
                "timeframe": "AI-AUTO",
                "details": {"ai_auto": True, "reason": decision["reason"], "confidence": decision["confidence"]},
            }
            result = await demo_engine.open_demo_trade(user_id, signal, settings, lot_override=trade_volume)
            executed = {"pair": pair, "side": decision["side"], **result, "reason": decision["reason"], "confidence": decision["confidence"]}
            try:
                await copy_trader.mirror_trade({"pair": pair, "side": decision["side"], "volume": trade_volume, "entry": result.get("entry"), "stop_loss": signal["stop_loss"], "take_profit": signal["take_profit"], "source_label": "AI Auto"})
            except (RuntimeError, ValueError) as exc:
                log.warning("copy-trade mirror failed: %s", exc)
            async with _db_write() as conn:
                await conn.execute("UPDATE trades SET meta=? WHERE id=?", (json.dumps({"risk_cash": result.get("risk_cash"), "ai_auto": True, "reason": decision["reason"], "confidence": decision["confidence"]}), result["trade_id"]))
                await conn.commit()
            await telegram_notify.notify_trade_opened(user_id, {"trade_id": result["trade_id"], "ticket": result["ticket"], "pair": pair, "side": decision["side"], "volume": volume, "mode": "DEMO"})
            break
        except Exception as exc:  # never let one pair kill the cycle
            log.warning("AI auto-demo %s failed: %s", pair, exc)
            decisions.append({"pair": pair, "side": "ERROR", "reason": str(exc)[:160]})
    state = {
        "last_run": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "executed": executed,
        "decisions": decisions,
        "open_auto_trades": len(open_auto) + (1 if executed else 0),
    }
    await db.set_setting("ai_auto_state", state)
    return state


async def get_config() -> dict:
    config = await db.get_setting("ai_auto_trade", {})
    state = await db.get_setting("ai_auto_state", {})
    ai = await settings_for_ai()
    return {
        "enabled": bool(config.get("enabled")),
        "pairs": config.get("pairs"),
        "confidence_min": float(config.get("confidence_min", 80)),
        "max_open": int(config.get("max_open", 3)),
        "volume": float(config.get("volume", 0.01)),
        "high_confidence_threshold": float(config.get("high_confidence_threshold", 90)),
        "high_confidence_multiplier": 1.0,
        "profit_lock_pct": float(config.get("profit_lock_pct", 1.0)),
        "max_loss_pct": float(config.get("max_loss_pct", 1.0)),
        "max_daily_loss_pct": float(config.get("max_daily_loss_pct", 3.0)),
        "max_daily_trades": int(config.get("max_daily_trades", 8)),
        "breakeven_trigger_pips": float(config.get("breakeven_trigger_pips", 20.0)),
        "trailing_start_pips": float(config.get("trailing_start_pips", 30.0)),
        "trailing_distance_pips": float(config.get("trailing_distance_pips", 15.0)),
        "ai_ready": bool(ai.get("api_key")) and bool(ai.get("enabled")),
        "ai_model": ai.get("model"),
        "ai_base_url": ai.get("base_url"),
        "state": state,
    }


async def set_config(payload: dict) -> dict:
    config = await db.get_setting("ai_auto_trade", {})
    if "enabled" in payload:
        config["enabled"] = bool(payload["enabled"])
    if "pairs" in payload and isinstance(payload["pairs"], list) and payload["pairs"]:
        config["pairs"] = [str(p).upper() for p in payload["pairs"][:6]]
    if "confidence_min" in payload:
        config["confidence_min"] = max(0.0, min(100.0, float(payload["confidence_min"])))
    if "max_open" in payload:
        config["max_open"] = max(1, min(10, int(payload["max_open"])))
    if "volume" in payload:
        value = float(payload["volume"])
        if not math.isfinite(value) or value <= 0:
            raise ValueError("Volume must be a positive finite number.")
        config["volume"] = max(0.01, min(1.0, value))
    if "high_confidence_threshold" in payload:
        config["high_confidence_threshold"] = max(0.0, min(100.0, float(payload["high_confidence_threshold"])))
    if "high_confidence_multiplier" in payload:
        config["high_confidence_multiplier"] = max(1.0, min(5.0, float(payload["high_confidence_multiplier"])))
    if "profit_lock_pct" in payload:
        config["profit_lock_pct"] = max(0.0, min(50.0, float(payload["profit_lock_pct"])))
    if "max_loss_pct" in payload:
        config["max_loss_pct"] = max(0.0, min(50.0, float(payload["max_loss_pct"])))
    if "max_daily_loss_pct" in payload:
        config["max_daily_loss_pct"] = max(0.0, min(50.0, float(payload["max_daily_loss_pct"])))
    if "max_daily_trades" in payload:
        config["max_daily_trades"] = max(1, min(50, int(payload["max_daily_trades"])))
    for key, default, low, high in (("breakeven_trigger_pips", 20.0, 1.0, 500.0), ("trailing_start_pips", 30.0, 1.0, 1000.0), ("trailing_distance_pips", 15.0, 1.0, 500.0)):
        if key in payload:
            value = float(payload[key])
            if not math.isfinite(value):
                raise ValueError(f"{key} must be finite")
            config[key] = max(low, min(high, value))
    await db.set_setting("ai_auto_trade", config)
    return await get_config()


async def _ai_open_trades(user_id: int) -> list[dict]:
    rows = await db.open_trades(user_id, "DEMO")
    out = []
    for row in rows:
        meta = row.get("meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                meta = {}
        if isinstance(meta, dict) and meta.get("ai_auto"):
            out.append(row)
    return out


async def manage_ai_trades(context=None) -> dict:
    """Auto close rules: per-trade profit-lock / max-loss (% of demo balance) and a daily AI loss cap."""
    settings = await db.get_settings()
    config = await db.get_setting("ai_auto_trade", {})
    if not config.get("enabled"):
        return {"skipped": "disabled"}
    user_id = int(config.get("user_id") or next(iter(ADMIN_IDS)))
    summary = await demo_engine.demo_summary(user_id)
    balance = float(summary.get("balance") or 0)
    if balance <= 0:
        return {"skipped": "no demo balance"}
    profit_lock_pct = float(config.get("profit_lock_pct", 1.0))
    max_loss_pct = float(config.get("max_loss_pct", 1.0))
    daily_cap_pct = float(config.get("max_daily_loss_pct", 3.0))
    closed = []
    day_start = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
    open_ai = await _ai_open_trades(user_id)
    floating = 0.0
    live_pnl = {}
    for trade in open_ai:
        try:
            quote = await mt5_engine.get_quote(trade["pair"], settings)
            close_price = quote["bid"] if trade["side"] == "BUY" else quote["ask"]
            pnl = await mt5_engine.calc_profit(trade["side"], trade["pair"], float(trade["volume"]), float(trade["entry"]), close_price, settings)
            live_pnl[trade["id"]] = pnl
            floating += pnl
        except (RuntimeError, ValueError):
            continue
    async with _db_write() as conn:
        cur = await conn.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE user_id=? AND mode='DEMO' AND status='CLOSED' AND closed_at>=? AND json_extract(meta,'$.ai_auto')=1", (user_id, day_start))
        daily_closed = float((await cur.fetchone())[0])
    if daily_closed + floating <= -balance * daily_cap_pct / 100 and open_ai:
        for trade in open_ai:
            try:
                result = await demo_engine.close_demo_trade(trade, settings)
                closed.append({"trade_id": trade["id"], "pair": trade["pair"], "pnl": result["pnl"], "reason": "daily loss cap"})
                await telegram_notify.notify_trade_closed(user_id, trade, result["pnl"])
            except (RuntimeError, ValueError):
                continue
        await db.set_setting("ai_auto_paused_until", (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat())
        await telegram_notify.notify_user(user_id, "🛑 AI Auto: daily loss cap reached — all AI demo trades closed and scanning paused for 12 hours.")
    else:
        for trade in open_ai:
            pnl = live_pnl.get(trade["id"])
            if pnl is None:
                continue
            reason = None
            # DEMO-only server-managed breakeven/trailing protection. Stops are
            # persisted in the trade row and evaluated against executable quotes.
            try:
                spec = await mt5_engine.get_symbol_spec(trade["pair"], settings)
                pip = _pip_size(spec)
                quote = await mt5_engine.get_quote(trade["pair"], settings)
                mark = float(quote["bid"] if trade["side"] == "BUY" else quote["ask"])
                entry = float(trade["entry"])
                move_pips = (mark - entry) / pip if trade["side"] == "BUY" else (entry - mark) / pip
                sl = float(trade.get("stop_loss") or 0)
                tp = float(trade.get("take_profit") or 0)
                hit_sl = sl > 0 and (mark <= sl if trade["side"] == "BUY" else mark >= sl)
                hit_tp = tp > 0 and (mark >= tp if trade["side"] == "BUY" else mark <= tp)
                if hit_sl or hit_tp:
                    result = await demo_engine.close_demo_trade(trade, settings)
                    closed.append({"trade_id": trade["id"], "pair": trade["pair"], "pnl": result["pnl"], "reason": "stop loss" if hit_sl else "take profit"})
                    await telegram_notify.notify_trade_closed(user_id, trade, result["pnl"])
                    continue
                new_sl = sl
                be_trigger = float(config.get("breakeven_trigger_pips", 20.0))
                trail_start = float(config.get("trailing_start_pips", 30.0))
                trail_dist = float(config.get("trailing_distance_pips", 15.0))
                if move_pips >= be_trigger:
                    be = entry
                    if trade["side"] == "BUY":
                        new_sl = max(new_sl, be)
                    else:
                        new_sl = min(new_sl, be) if new_sl > 0 else be
                if move_pips >= trail_start:
                    candidate = mark - trail_dist * pip if trade["side"] == "BUY" else mark + trail_dist * pip
                    if trade["side"] == "BUY":
                        new_sl = max(new_sl, candidate)
                    else:
                        new_sl = min(new_sl, candidate) if new_sl > 0 else candidate
                if new_sl > 0 and not math.isclose(new_sl, sl, rel_tol=0, abs_tol=pip * 0.1):
                    digits = int(spec.get("digits") or 5)
                    async with _db_write() as conn:
                        await conn.execute("UPDATE trades SET stop_loss=? WHERE id=? AND status='OPEN'", (round(new_sl, digits), trade["id"]))
                        await conn.commit()
                    trade["stop_loss"] = round(new_sl, digits)
            except (RuntimeError, ValueError, KeyError, TypeError, aiosqlite.Error) as exc:
                log.debug("AI demo stop management skipped for trade %s: %s", trade.get("id"), exc)
            if profit_lock_pct and pnl >= balance * profit_lock_pct / 100:
                reason = "profit lock"
            elif max_loss_pct and pnl <= -balance * max_loss_pct / 100:
                reason = "max loss"
            if not reason:
                continue
            try:
                result = await demo_engine.close_demo_trade(trade, settings)
                closed.append({"trade_id": trade["id"], "pair": trade["pair"], "pnl": result["pnl"], "reason": reason})
                await telegram_notify.notify_trade_closed(user_id, trade, result["pnl"])
            except (RuntimeError, ValueError):
                continue
    return {"closed": closed, "floating": round(floating, 2), "daily_closed": round(daily_closed, 2)}


async def ai_vs_manual(days: int = 7) -> dict:
    """Weekly AI vs manual trade performance (DEMO rows carry the flag in meta)."""
    days = max(1, min(30, days))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")
    async with _db_write() as conn:
        cur = await conn.execute(
            "SELECT meta, side, pair, pnl FROM trades WHERE status='CLOSED' AND closed_at>=? AND mode='DEMO'", (since,))
        rows = await cur.fetchall()
    buckets = {"ai": {"count": 0, "wins": 0, "pnl": 0.0}, "manual": {"count": 0, "wins": 0, "pnl": 0.0}, "other": {"count": 0, "wins": 0, "pnl": 0.0}}
    for meta, side, pair, pnl in rows:
        try:
            meta_d = json.loads(meta) if isinstance(meta, str) else (meta or {})
        except json.JSONDecodeError:
            meta_d = {}
        bucket = "ai" if meta_d.get("ai_auto") else ("manual" if meta_d.get("manual_signal") else "other")
        buckets[bucket]["count"] += 1
        buckets[bucket]["wins"] += 1 if float(pnl or 0) > 0 else 0
        buckets[bucket]["pnl"] += float(pnl or 0)
    for b in buckets.values():
        b["win_rate"] = round(100 * b["wins"] / b["count"], 1) if b["count"] else None
        b["pnl"] = round(b["pnl"], 2)
    return {"days": days, **buckets}


async def daily_report(context=None) -> str:
    """Compose the daily AI performance report (sent to admins by the scheduler)."""
    settings = await db.get_settings()
    config = await db.get_setting("ai_auto_trade", {})
    user_id = int(config.get("user_id") or next(iter(ADMIN_IDS)))
    day_start = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
    async with _db_write() as conn:
        cur = await conn.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0), COALESCE(SUM(pnl),0) FROM trades WHERE user_id=? AND mode='DEMO' AND status='CLOSED' AND closed_at>=? AND json_extract(meta,'$.ai_auto')=1", (user_id, day_start))
        c, w, pnl = await cur.fetchone()
        cur = await conn.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND mode='DEMO' AND status='OPEN' AND json_extract(meta,'$.ai_auto')=1", (user_id,))
        open_n = (await cur.fetchone())[0]
    summary = await demo_engine.demo_summary(user_id)
    lines = [
        "📊 AI AUTO DEMO — DAILY REPORT",
        f"Closed today: {c} · Wins: {w} · Losses: {c - w}",
        f"Net AI P/L today: {float(pnl or 0):+.2f} USD",
        f"Open AI trades: {open_n}",
        f"Demo balance: {float(summary.get('balance') or 0):,.2f} · Equity: {float(summary.get('equity') or 0):,.2f}",
        f"Status: {'ON' if config.get('enabled') else 'OFF'}",
    ]
    return "\n".join(lines)
