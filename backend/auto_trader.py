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
import re
import time
from datetime import datetime, timezone

import aiosqlite
import httpx

from . import db, demo_engine, mt5_engine, telegram_notify
from .ai_engine import settings_for_ai
from .config import ADMIN_IDS, DB_PATH

log = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _db_write():
    async with aiosqlite.connect(DB_PATH) as conn:
        yield conn

TIMEFRAME = "15m"
CANDLES = 60
COOLDOWN_MINUTES = 45
PROMPT = (
    "You are a disciplined forex trading assistant running a DEMO (simulated) account. "
    "Analyze the candles and decide ONE trade. Rules: risk-reward at least 1:1.5, "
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
        data["sl_pips"] = max(1.0, float(data.get("sl_pips") or 0))
        data["tp_pips"] = max(1.0, float(data.get("tp_pips") or 0))
        data["confidence"] = max(0.0, min(100.0, float(data.get("confidence") or 0)))
    except (TypeError, ValueError):
        return None
    data["pair"] = str(data.get("pair", "")).upper()
    data["reason"] = str(data.get("reason", ""))[:200]
    return data


async def _ask_ai(candles: list[dict], quote: dict, pair: str) -> dict | None:
    ai = await settings_for_ai()
    if not ai.get("api_key") or not ai.get("enabled"):
        raise RuntimeError("AI provider is not configured or disabled.")
    body = {
        "model": ai["model"],
        "messages": [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": f"Pair: {pair}\n\nRecent {TIMEFRAME} candles (UTC):\n" + _candle_block(candles, quote)},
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
            async with httpx.AsyncClient(verify=False, timeout=90) as client:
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


async def run_cycle(context=None) -> dict:
    """One scan-and-trade pass. Safe to call from the scheduler or the admin endpoint."""
    settings = await db.get_settings()
    config = await db.get_setting("ai_auto_trade", {})
    if not config.get("enabled"):
        return {"skipped": "disabled"}
    if await db.get_setting("bot_paused", False):
        return {"skipped": "paused"}
    user_id = int(config.get("user_id") or next(iter(ADMIN_IDS)))
    pairs = [p for p in (config.get("pairs") or settings["pairs"][:4])][:6]
    confidence_min = float(config.get("confidence_min", 80))
    max_open = int(config.get("max_open", 3))
    volume = float(config.get("volume", 0.01))

    open_rows = await db.open_trades(user_id, "DEMO")
    open_auto = [t for t in open_rows if (t.get("meta") or {}).get("ai_auto")]
    decisions = []
    executed = None
    now = time.time()
    for pair in pairs:
        try:
            last = await db.get_setting(f"ai_auto_last:{pair}", 0)
            if now - float(last) < COOLDOWN_MINUTES * 60:
                decisions.append({"pair": pair, "side": "SKIP", "reason": "cooldown"})
                continue
            candles = await mt5_engine.get_candles(pair, TIMEFRAME, CANDLES, settings)
            if candles:
                age_min = (time.time() - candles[0]["time"]) / 60
                if age_min > 180:
                    decisions.append({"pair": pair, "side": "SKIP", "reason": f"candle feed stale (newest candle {age_min/60:.1f}h old)"})
                    continue
            quote = await mt5_engine.get_quote(pair, settings)
            decision = await _ask_ai(candles, quote, pair)
            if decision is None:
                decisions.append({"pair": pair, "side": "ERROR", "reason": "AI returned unparseable answer"})
                continue
            decision["pair"] = pair
            decisions.append({k: decision.get(k) for k in ("pair", "side", "sl_pips", "tp_pips", "confidence", "reason")})
            await db.set_setting(f"ai_auto_last:{pair}", now)
            if decision["side"] == "WAIT" or decision["confidence"] < confidence_min:
                continue
            if len(open_auto) + (1 if executed else 0) >= max_open:
                decisions.append({"pair": pair, "side": "SKIP", "reason": f"max open AI demo trades ({max_open}) reached"})
                break
            spec = await mt5_engine.get_symbol_spec(pair, settings)
            pip = _pip_size(spec)
            entry = quote["ask"] if decision["side"] == "BUY" else quote["bid"]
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
            result = await demo_engine.open_demo_trade(user_id, signal, settings, lot_override=volume)
            executed = {"pair": pair, "side": decision["side"], **result, "reason": decision["reason"], "confidence": decision["confidence"]}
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
        config["volume"] = max(0.01, min(1.0, float(payload["volume"])))
    await db.set_setting("ai_auto_trade", config)
    return await get_config()
