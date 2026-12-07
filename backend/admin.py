from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import BACKUP_DIR, DB_PATH, DEFAULT_SETTINGS


def _finite_number(value, name: str, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if not (low <= number <= high):
        raise ValueError(f"{name} must be between {low} and {high}.")
    return number


async def update_settings(patch: dict, admin_id: int) -> dict:
    current = await db.get_settings()
    for key, value in patch.items():
        if key not in DEFAULT_SETTINGS:
            raise ValueError(f"Unknown setting: {key}")
        if key == "features":
            if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS["features"]):
                raise ValueError("Feature switch contains an unknown feature.")
            unavailable = {"copy_trading": "Follower accounts require a multi-account execution connector.", "derivatives": "Derivatives require a configured market data feed.", "market_sentiment": "Market sentiment requires a configured sentiment/news data feed."}
            for feature, reason in unavailable.items():
                if value.get(feature) is True:
                    raise ValueError(f"Cannot enable {feature.replace('_', ' ')}: {reason}")
            current[key].update({name: bool(flag) for name, flag in value.items()})
        elif key == "pairs":
            if not isinstance(value, list) or not value or len(value) > 80 or any(not re.fullmatch(r"[A-Z0-9._-]{3,24}", str(pair).upper()) for pair in value):
                raise ValueError("Pairs must be a non-empty list of MT5 symbols (3–24 letters, digits, dot, underscore, or dash).")
            current[key] = list(dict.fromkeys(str(pair).upper() for pair in value))
        elif key == "premium_pairs":
            if not isinstance(value, list) or any(str(pair).upper() not in current["pairs"] for pair in value):
                raise ValueError("Premium pairs must be selected from the Admin MT5 watchlist.")
            current[key] = list(dict.fromkeys(str(pair).upper() for pair in value))
        elif key == "premium_strategies":
            allowed = set(DEFAULT_SETTINGS["strategy_defaults"])
            if not isinstance(value, list) or set(value) - allowed:
                raise ValueError("Premium strategies must use known HAMZZYFX strategies.")
            current[key] = list(dict.fromkeys([*value, "ftmo_safe"]))
        elif key == "timeframes":
            allowed = {"1m", "5m", "15m", "30m", "1h", "4h", "1d"}
            if not isinstance(value, list) or not value or set(value) - allowed:
                raise ValueError("Use one or more supported MT5 timeframes: 1m, 5m, 15m, 30m, 1h, 4h, 1d.")
            current[key] = list(dict.fromkeys(value))
        elif key == "strategy_defaults":
            allowed = {"ict", "trend", "mamba", "price_action", "scalping", "intraday", "swing", "gold", "btc", "range", "breakout", "ftmo_safe"}
            if not isinstance(value, dict) or set(value) - allowed:
                raise ValueError("Strategy defaults contain an unknown strategy.")
            current[key] = {name: bool(value.get(name, False)) for name in allowed}
            current[key]["ftmo_safe"] = True
        elif key == "symbol_map":
            if not isinstance(value, dict) or len(value) > 100:
                raise ValueError("Symbol map must be an object with up to 100 mappings.")
            current[key] = {str(k).upper()[:24]: str(v).strip()[:48] for k, v in value.items() if str(v).strip()}
        elif key == "core_weights":
            if not isinstance(value, dict) or set(value) != {"smc", "smart_money", "maths", "technical"}:
                raise ValueError("Core weights must include SMC, Smart Money, Maths, and Technical.")
            weights = {k: _finite_number(v, f"{k} weight", 0, 80) for k, v in value.items()}
            if abs(sum(weights.values()) - 80) > 0.01:
                raise ValueError("Core weights must add up to 80 points.")
            current[key] = weights
        elif key == "sessions":
            if not isinstance(value, dict) or set(value) - {"london", "new_york", "asia"}:
                raise ValueError("Session settings must use London, New York, or Asia switches.")
            current[key] = {name: bool(value.get(name, current[key].get(name, False))) for name in ("london", "new_york", "asia")}
        elif key == "allowed_weekdays":
            if not isinstance(value, list) or any(type(day) is not int or day not in range(7) for day in value):
                raise ValueError("Allowed weekdays must be a list of weekday numbers from 0 (Monday) through 6 (Sunday).")
            current[key] = sorted(set(value))
        elif key in {"break_even_enabled", "trailing_enabled", "friday_close_enabled", "trial_enabled", "trial_demo_only"}:
            current[key] = bool(value)
        elif key == "news_filter_enabled":
            current[key] = bool(value)
        elif key == "auto_trade_modes_session":
            allowed_modes = {"DEMO", "PROP", "REAL"}
            if not isinstance(value, list) or set(value) - allowed_modes:
                raise ValueError("Auto Mode accounts must use DEMO, PROP, or REAL.")
            current[key] = list(dict.fromkeys(value))
        elif key == "plans":
            if not isinstance(value, dict) or len(value) > 20:
                raise ValueError("Plan list must be an object with up to 20 plans.")
            plans = {}
            for name, plan in value.items():
                if not isinstance(plan, dict) or not name.strip():
                    raise ValueError("Each plan requires a name and settings.")
                plans[name[:32]] = {"price": _finite_number(plan.get("price", 0), "plan price", 0, 1000000), "currency": str(plan.get("currency", "USD")).upper()[:3], "stars_price": int(_finite_number(plan.get("stars_price", 0), "Stars price", 0, 1000000)), "duration_days": int(_finite_number(plan.get("duration_days", 30), "plan duration", 0, 36500))}
            current[key] = plans
        elif key == "payment_methods":
            if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS["payment_methods"]):
                raise ValueError("Unknown payment method setting.")
            current[key].update({k: bool(v) for k, v in value.items()})
        elif key == "ai":
            raise ValueError("Use the dedicated AI Settings form for AI credentials and provider settings.")
        elif key == "market_data":
            if not isinstance(value, dict) or set(value) - set(DEFAULT_SETTINGS["market_data"]):
                raise ValueError("Unknown market data setting.")
            for key_url in ("news_url",):
                url = str(value.get(key_url, current[key].get(key_url, ""))).strip()
                if url and not url.startswith("https://"):
                    raise ValueError(f"{key_url} must be HTTPS.")
            current[key].update(value)
        elif key in {"risk_per_trade_pct", "daily_loss_limit_pct", "daily_profit_lock_pct", "max_drawdown_pct", "prop_daily_loss_limit_pct", "prop_max_loss_pct", "prop_warning_pct", "prop_phase1_target_pct", "prop_phase2_target_pct", "manual_entry_deviation_pips", "score_threshold", "premium_signal_threshold", "ai_min_confidence", "max_spread_points", "atr_sl_multiplier", "atr_tp_multiplier", "min_sl_pips", "max_sl_pips", "break_even_pips", "trailing_start_pips", "trailing_distance_pips"}:
            bounds = {"risk_per_trade_pct": (0.01, 5), "daily_loss_limit_pct": (0.1, 100), "daily_profit_lock_pct": (0, 100), "max_drawdown_pct": (0.1, 100), "prop_daily_loss_limit_pct": (0.1, 100), "prop_max_loss_pct": (0.1, 100), "prop_warning_pct": (1, 99), "prop_phase1_target_pct": (0, 100), "prop_phase2_target_pct": (0, 100), "manual_entry_deviation_pips": (0.1, 500), "score_threshold": (0, 100), "premium_signal_threshold": (0, 100), "ai_min_confidence": (0, 100), "max_spread_points": (0, 100000), "atr_sl_multiplier": (0.1, 10), "atr_tp_multiplier": (0.1, 20), "min_sl_pips": (1, 10000), "max_sl_pips": (1, 20000), "break_even_pips": (1, 10000), "trailing_start_pips": (1, 10000), "trailing_distance_pips": (1, 10000)}[key]
            current[key] = _finite_number(value, key, *bounds)
        elif key in {"news_pause_minutes_real", "news_pause_minutes_prop", "news_pause_minutes_demo", "news_pause_minutes_prop_funded", "news_block_before_minutes", "news_block_before_minutes_prop_funded"}:
            current[key] = int(_finite_number(value, key, 0, 240))
        elif key == "friday_close_hour":
            current[key] = int(_finite_number(value, key, 0, 23))
        elif key == "session_hours":
            if not isinstance(value, dict) or set(value) - {"london", "new_york", "asia"}:
                raise ValueError("Session hours must use London, New York, or Asia windows.")
            windows = {}
            for name, hours in value.items():
                if not isinstance(hours, list) or len(hours) != 2:
                    raise ValueError(f"{name} must have a [start_hour, end_hour] pair.")
                start, end = (int(_finite_number(x, f"{name} hour", 0, 24)) for x in hours)
                if start >= end:
                    raise ValueError(f"{name} session start must be before its end.")
                windows[name] = [start, end]
            current[key].update(windows)
        elif key == "ai_reply_targets":
            if not isinstance(value, dict) or set(value) - {"private", "groups", "channel_comments", "school", "mini_app"}:
                raise ValueError("AI reply settings contain an unknown target.")
            current[key] = {name: bool(value.get(name, current[key].get(name, True))) for name in ("private", "groups", "channel_comments", "school", "mini_app")}
        elif key in {"max_open_trades", "max_trades_per_day", "consecutive_loss_limit", "require_demo_days", "trial_days", "free_pairs_limit", "free_signal_delay_minutes", "free_teacher_questions_per_day", "scan_interval_seconds"}:
            bounds = {"max_open_trades": (1, 100), "max_trades_per_day": (1, 1000), "consecutive_loss_limit": (1, 50), "require_demo_days": (0, 365), "trial_days": (1, 30), "free_pairs_limit": (1, 80), "free_signal_delay_minutes": (0, 10080), "free_teacher_questions_per_day": (0, 1000), "scan_interval_seconds": (10, 3600)}[key]
            current[key] = int(_finite_number(value, key, *bounds))
        elif key in {"auto_trade_mode"}:
            if value not in {"REAL", "PROP", "DEMO"}:
                raise ValueError("Auto Trade mode must be Real, Prop, or Demo.")
            current[key] = value
        elif key == "execution_mode":
            if value not in {"AUTO", "SIGNAL"}:
                raise ValueError("Execution mode must be AUTO or SIGNAL.")
            current[key] = value
        elif key == "trade_access_user_ids":
            if not isinstance(value, list) or len(value) > 1000:
                raise ValueError("Trade access must be a list of Telegram user IDs.")
            try:
                current[key] = list(dict.fromkeys(int(v) for v in value))
            except (ValueError, TypeError) as exc:
                raise ValueError("Trade access list contains an invalid Telegram ID.") from exc
        elif key == "payment_instructions":
            current[key] = str(value)[:2000]
        elif key == "usdt_wallet_address":
            current[key] = str(value).strip()[:180]
        elif key == "demo_start_balance":
            current[key] = _finite_number(value, key, 100, 100000000)
        else:
            current[key] = value
    if current.get("execution_mode") == "SIGNAL":
        current["auto_trade_enabled"] = False
    if current.get("auto_trade_enabled") and not current.get("features", {}).get("auto_trade", False):
        raise ValueError("Enable the Auto Trade feature switch before starting Auto Mode.")
    if current.get("auto_trade_enabled") and not current.get("auto_trade_modes_session"):
        raise ValueError("Select one or more Auto Mode accounts before enabling auto-trade.")
    result = await db.save_settings(current)
    if patch.get("news_filter_enabled") is True:
        await db.set_setting("news_filter_override", False)
    await db.audit(admin_id, "admin_settings_saved", {"keys": list(patch.keys())})
    return result


async def get_overview() -> dict:
    users = await db.list_users(10000)
    signals = await db.recent_signals(10000)
    async with __import__("aiosqlite").connect(DB_PATH) as conn:
        async with conn.execute("SELECT COUNT(*) FROM trades WHERE mode!='DEMO'") as cur:
            real_trade_count = (await cur.fetchone())[0]
        async with conn.execute("SELECT COUNT(*) FROM subscriptions WHERE status='PENDING'") as cur:
            pending_payments = (await cur.fetchone())[0]
    return {"users": len(users), "signals": len(signals), "real_trades": real_trade_count, "pending_payments": pending_payments}


def create_backup() -> str:
    target = BACKUP_DIR / f"hamzzyfx-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.sqlite3"
    source = sqlite3.connect(DB_PATH)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return str(target)

