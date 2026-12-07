from __future__ import annotations

import math
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import aiosqlite

from . import db, demo_engine, mt5_engine, news_engine, risk_manager, trade_engine
from .config import DB_PATH, TIMEZONE

MODES = ("DEMO", "PROP", "REAL")


def parse_signal(text: str) -> dict:
    raw = re.sub(r"^/execute\s+", "", text.strip(), flags=re.I)
    words = raw.replace(",", " ").split()
    if len(words) < 5:
        raise ValueError("Format: BUY XAUUSD 2650 SL 2640 TP 2670")
    side, pair = words[0].upper(), words[1].upper()
    if side not in {"BUY", "SELL"} or not re.fullmatch(r"[A-Z0-9._-]{3,24}", pair):
        raise ValueError("Start your signal with BUY or SELL and a valid MT5 pair.")
    try:
        entry = float(words[2])
        if len(words) >= 7 and words[3].upper() == "SL" and words[5].upper() == "TP":
            stop, target = float(words[4]), float(words[6])
        elif len(words) >= 5:
            stop, target = float(words[3]), float(words[4])
        else:
            raise ValueError
    except (ValueError, IndexError) as exc:
        raise ValueError("Use: BUY XAUUSD 2650 SL 2640 TP 2670") from exc
    if not all(math.isfinite(x) and x > 0 for x in (entry, stop, target)):
        raise ValueError("Entry, SL, and TP must be finite positive prices.")
    if not (stop < entry < target if side == "BUY" else target < entry < stop):
        raise ValueError("BUY requires SL < Entry < TP; SELL requires TP < Entry < SL.")
    return {"side": side, "pair": pair, "entry": entry, "stop_loss": stop, "take_profit": target}


def flow_key(user_id: int) -> str:
    return f"manual_signal_flow:{int(user_id)}"


async def get_flow(user_id: int) -> dict | None:
    value = await db.get_setting(flow_key(user_id), None)
    return value if isinstance(value, dict) else None


async def save_flow(user_id: int, value: dict) -> None:
    await db.set_setting(flow_key(user_id), value)


async def clear_flow(user_id: int) -> None:
    await db.set_setting(flow_key(user_id), None)


def validate_fresh_price(quote: dict, spec: dict, side: str, entry: float, max_pips: float) -> None:
    live = quote["ask"] if side == "BUY" else quote["bid"]
    pip = spec["point"] * (10 if spec["digits"] in {3, 5} else 1)
    if abs(live - entry) > max_pips * pip:
        raise ValueError(f"Live price moved more than {max_pips:g} pips from the submitted entry. Send a fresh signal.")


async def _risk_defaults(user_id: int, mode: str, signal: dict, settings: dict) -> dict:
    warning = ""
    blocked = ""
    risk_pct = float(settings.get("risk_per_trade_pct", 1.0))
    sl, tp = signal["stop_loss"], signal["take_profit"]
    if mode == "DEMO":
        summary = await demo_engine.demo_summary(user_id)
        if not summary["started"]:
            await demo_engine.start_demo(user_id, settings)
            summary = await demo_engine.demo_summary(user_id)
        balance = summary["balance"]
        async with aiosqlite.connect(DB_PATH) as conn:
            async with conn.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE user_id=? AND mode='DEMO' AND status='CLOSED' AND date(closed_at,'localtime')=date('now','localtime')", (user_id,)) as cur:
                pnl_today = float((await cur.fetchone())[0])
        daily_cap = balance * float(settings.get("daily_loss_limit_pct", 3.0)) / 100
        if pnl_today <= -daily_cap:
            warning = "DEMO Daily Loss Limit Reached - You are trading on DEMO, you can continue if you want."
    else:
        account = await mt5_engine.get_account_info()
        balance = account["balance"]
        async with aiosqlite.connect(DB_PATH) as conn:
            async with conn.execute("SELECT COUNT(*),COALESCE(SUM(pnl<0),0) FROM trades WHERE mode=? AND date(opened_at,'localtime')=date('now','localtime') AND status!='FAILED'", (mode,)) as cur:
                daily_count, _ = await cur.fetchone()
            async with conn.execute("SELECT COUNT(*) FROM trades WHERE mode=? AND status='OPEN'", (mode,)) as cur:
                open_count = int((await cur.fetchone())[0])
            async with conn.execute("SELECT COUNT(*) FROM trades WHERE mode=? AND status='CLOSED' AND pnl<0 AND date(closed_at,'localtime')=date('now','localtime')", (mode,)) as cur:
                losses_today = int((await cur.fetchone())[0])
        if open_count >= min(1, int(settings.get("max_open_trades", 1))):
            blocked = "Maximum one open trade is allowed for this account."
        elif daily_count >= min(3, int(settings.get("max_trades_per_day", 3))):
            blocked = "Maximum 3 trades per day has been reached for this account."
        elif losses_today >= 2:
            blocked = "Trading is stopped after two losing trades today."
        if mode == "PROP":
            if not blocked:
                prop = await risk_manager.get_prop_status(user_id)
                if not prop:
                    blocked = "Configure your Prop account rules before trading this account."
                elif prop["max_remaining"] <= 0:
                    blocked = "Prop maximum loss limit reached. This account is locked."
                elif prop["daily_remaining"] <= 0:
                    blocked = "Prop daily loss limit reached. Trading is locked until tomorrow."
        else:
            global_risk = await risk_manager.account_risk_status(settings)
            if global_risk["drawdown"] >= global_risk["max_drawdown_limit"]:
                blocked = "Maximum loss limit reached. Real trading is locked."
            elif not blocked and global_risk["daily_loss"] >= global_risk["daily_limit"]:
                today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                if await db.get_setting(f"real_daily_unlock:{user_id}:{today}", False):
                    warning = "Real daily-loss unlock is active for today."
                else:
                    blocked = "REAL_DAILY_UNLOCK_REQUIRED"
    sizing = await risk_manager.calculate_volume(signal["pair"], signal["side"], signal["entry"], sl, balance, settings, risk_pct)
    return {"mode": mode, "risk_pct": risk_pct, "lot": sizing["volume"], "stop_loss": sl, "take_profit": tp, "balance": balance, "warning": warning, "blocked": blocked}


async def prepare_flow(user_id: int, flow: dict, settings: dict) -> dict:
    quote = await mt5_engine.get_quote(flow["pair"], settings)
    spec = await mt5_engine.get_symbol_spec(flow["pair"], settings)
    validate_fresh_price(quote, spec, flow["side"], flow["entry"], float(settings.get("manual_entry_deviation_pips", 5)))
    flow["account_settings"] = {}
    flow["warnings"] = []
    flow["blocked"] = []
    for mode in flow["selected_modes"]:
        item = await _risk_defaults(user_id, mode, flow, settings)
        flow["account_settings"][mode] = item
        if item["warning"]:
            flow["warnings"].append(f"{mode}: {item['warning']}")
        if item["blocked"] == "REAL_DAILY_UNLOCK_REQUIRED":
            flow["real_daily_unlock_pending"] = True
            continue
        if item["blocked"]:
            flow["blocked"].append(f"{mode}: {item['blocked']}")
    flow["stage"] = "review"
    if settings.get("news_filter_enabled", True):
        for mode in flow["selected_modes"]:
            news = await news_engine.news_guard(flow["pair"], mode, settings)
            if news:
                flow["news"] = {"title": news["event"]["title"], "minutes": news["minutes"], "mode": mode, "source": news["event"].get("source", "calendar"), "warning": news.get("warning", "")}
                flow["stage"] = "news"
                break
    return flow


async def set_edit_value(user_id: int, flow: dict, mode: str, field: str, value: float, settings: dict) -> dict:
    item = flow["account_settings"][mode]
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Enter a positive number.")
    if field == "risk":
        if value > float(settings.get("risk_per_trade_pct", 1.0)):
            raise ValueError(f"Selected risk cannot exceed the Admin cap of {settings['risk_per_trade_pct']}%.")
        item["risk_pct"] = value
        item["lot"] = (await risk_manager.calculate_volume(flow["pair"], flow["side"], flow["entry"], item["stop_loss"], item["balance"], settings, value))["volume"]
    elif field == "lot":
        loss = await trade_engine._validate_manual_lot(flow["pair"], flow["side"], flow["entry"], item["stop_loss"], item["balance"], float(settings.get("risk_per_trade_pct", 1.0)), value, settings)
        item["lot"] = value
        item["risk_pct"] = loss / item["balance"] * 100
    elif field in {"sl", "tp"}:
        if field == "sl":
            valid = value < flow["entry"] if flow["side"] == "BUY" else value > flow["entry"]
            if not valid:
                raise ValueError("BUY stop-loss must be below Entry; SELL stop-loss must be above Entry.")
            item["stop_loss"] = value
            item["lot"] = (await risk_manager.calculate_volume(flow["pair"], flow["side"], flow["entry"], value, item["balance"], settings, item["risk_pct"]))["volume"]
        else:
            valid = value > flow["entry"] if flow["side"] == "BUY" else value < flow["entry"]
            if not valid:
                raise ValueError("BUY take-profit must be above Entry; SELL take-profit must be below Entry.")
            item["take_profit"] = value
    item["lot"] = round(float(item["lot"]), 8)
    await save_flow(user_id, flow)
    return item


async def execute_flow(user_id: int, flow: dict, settings: dict) -> list[dict]:
    quote = await mt5_engine.get_quote(flow["pair"], settings)
    spec = await mt5_engine.get_symbol_spec(flow["pair"], settings)
    validate_fresh_price(quote, spec, flow["side"], flow["entry"], float(settings.get("manual_entry_deviation_pips", 5)))
    results = []
    bounded = {**settings, "max_trades_per_day": min(3, int(settings.get("max_trades_per_day", 3))), "max_open_trades": min(1, int(settings.get("max_open_trades", 1))), "consecutive_loss_limit": 2}
    for mode in flow["selected_modes"]:
        item = flow["account_settings"][mode]
        if item.get("blocked"):
            results.append({"mode": mode, "ok": False, "reason": item["blocked"]})
            continue
        if item.get("blocked") == "REAL_DAILY_UNLOCK_REQUIRED" and not await db.get_setting(f"real_daily_unlock:{user_id}:{datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()}", False):
            results.append({"mode": mode, "ok": False, "reason": "Real daily-loss protection remains locked."})
            continue
        signal = {"pair": flow["pair"], "timeframe": "manual", "side": flow["side"], "score": 100, "core_score": 80, "ai_score": 0, "entry": flow["entry"], "stop_loss": item["stop_loss"], "take_profit": item["take_profit"], "risk_reward": abs(item["take_profit"]-flow["entry"])/abs(flow["entry"]-item["stop_loss"]), "details": {"manual_signal": True, "reasons": ["User-submitted signal; selected account settings are temporary."]}}
        try:
            signal_id = await db.insert_signal(signal)
            daily_key = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
            result = await trade_engine.open_trade(user_id, signal_id, mode, bounded, item["risk_pct"], expected_entry=flow["entry"], lot_override=item["lot"], news_override=bool(flow.get("news_approved")), real_daily_unlock=bool(await db.get_setting(f"real_daily_unlock:{user_id}:{daily_key}", False)))
            results.append({"mode": mode, "ok": True, "lot": result["volume"], "ticket": result.get("ticket", result.get("trade_id"))})
        except (RuntimeError, ValueError, PermissionError) as exc:
            results.append({"mode": mode, "ok": False, "reason": str(exc)})
    return results
