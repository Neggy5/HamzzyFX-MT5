from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiosqlite

from . import db, demo_engine, mt5_engine, news_engine, risk_manager
from . import telegram_notify
from .config import ADMIN_IDS, DB_PATH, TIMEZONE


async def _is_premium(user_id: int) -> bool:
    user = await db.get_user(user_id)
    user_limits = await risk_manager.configured_user_risk_limits(user_id, user, settings)
    safe_mode = user_limits["profile"] == "SAFE"
    risk_cap = user_limits["risk_pct"]
    if risk_pct is not None and float(risk_pct) > risk_cap:
        raise PermissionError(f"{user.get('risk_profile', 'SAFE') if user else 'SAFE'} mode caps risk at {risk_cap:g}% per trade.")
    effective_risk_pct = min(float(risk_pct or risk_cap), risk_cap)
    if not user or user["plan"] == "Free":
        return False
    if user["plan"] == "Lifetime":
        return True
    return bool(user["premium_until"] and datetime.fromisoformat(user["premium_until"].replace("Z", "+00:00")) > datetime.now(timezone.utc))


async def _demo_eligible(user_id: int, required_days: int) -> bool:
    demo = await demo_engine.demo_summary(user_id)
    if not demo["started"]:
        return required_days <= 0
    return demo["days"] >= required_days and demo.get("total_trades", 0) > 0


async def _open_trade_scoped(user_id: int, signal_id: int, mode: str, settings: dict, risk_pct: float | None = None, is_auto: bool = False, expected_entry: float | None = None, lot_override: float | None = None, news_override: bool = False, real_daily_unlock: bool = False) -> dict:
    mode = mode.upper()
    if mode not in {"REAL", "PROP", "DEMO"}:
        raise ValueError("Choose Demo, Real, or Prop mode.")
    if await db.get_setting(f"user_status:{user_id}", "active") != "active":
        raise PermissionError("Trading access is paused or blocked by the Admin. Contact the Admin for help.")
    if is_auto:
        if settings.get("execution_mode", "AUTO") == "SIGNAL":
            raise PermissionError("Signal Mode is active. Automatic execution is blocked; submit a manual BUY/SELL signal.")
        if not settings.get("auto_trade_enabled") or not settings["features"].get("auto_trade", False):
            raise PermissionError("Auto-trade is disabled in Admin Settings.")
    elif not settings["features"].get("manual_trade", True):
        raise PermissionError("Manual trade execution is currently switched off by the Admin.")
    elif settings.get("execution_mode", "AUTO") == "SIGNAL" and expected_entry is None:
        raise PermissionError("Signal Mode only accepts user-submitted manual trade signals.")
    signal = await db.get_signal(signal_id)
    if not signal or signal["side"] not in {"BUY", "SELL"}:
        raise ValueError("This signal is missing or marked WAIT.")
    user = await db.get_user(user_id)
    premium = bool(user and user.get("plan") == "Lifetime") or bool(user and await _is_premium(user_id))
    trial = await db.trial_status(user_id)
    trial_active = trial["active"] and bool(settings.get("trial_enabled", True))
    if not premium and not trial_active and user_id not in ADMIN_IDS:
        raise PermissionError("Free access is view-only. Start an eligible trial or activate Premium to place simulated or live trades.")
    if trial_active and mode != "DEMO":
        raise PermissionError("Trial access is Demo-only. Real and Prop orders are disabled during a trial.")
    premium = premium or trial_active
    if user_id not in ADMIN_IDS and not premium and signal["pair"] not in settings["pairs"][:int(settings["free_pairs_limit"])] :
        raise PermissionError("Free plan pair limit reached. Upgrade to Premium or ask Admin to adjust the limit.")
    mode_score_floor = user_limits["min_score"]
    if expected_entry is None and user_id not in ADMIN_IDS and not premium and not settings.get("ai_for_free", False) and float(signal["core_score"]) < mode_score_floor:
        raise PermissionError("Free execution uses CORE 80 only; this setup does not pass the Admin core score threshold.")
    if expected_entry is None and signal["score"] < mode_score_floor:
        raise PermissionError(f"{user.get('risk_profile', 'SAFE') if user else 'SAFE'} mode requires a signal score of {mode_score_floor:g}+.")
    if expected_entry is None and premium and user_id not in ADMIN_IDS and float(signal["score"]) < float(settings.get("premium_signal_threshold", 85)):
        raise PermissionError("Premium trade actions require the configured high-confidence score threshold.")
    if mode == "PROP":
        phase = await risk_manager.get_prop_status(user_id)
        if phase and "funded" in str(phase.get("phase", "")).lower():
            settings = {**settings, "news_pause_minutes_prop": int(settings.get("news_pause_minutes_prop_funded", 10)), "news_block_before_minutes": int(settings.get("news_block_before_minutes_prop_funded", 10))}
    news = await news_engine.news_guard(signal["pair"], mode, settings)
    if news and news["blocked"] and not news_override:
        reason = f"Blocked by News Filter: {news['event']['title']} is inside the configured {mode} pause window."
        await db.audit(user_id, "trade_blocked_by_news_filter", {"pair": signal["pair"], "mode": mode, "event": news["event"].get("title", ""), "minutes": news["minutes"]})
        raise PermissionError(reason)
    if mode == "DEMO":
        if not settings["features"].get("demo", True):
            raise PermissionError("Demo mode is switched off by the Admin.")
        timezone_name = await db.get_user_timezone(user_id)
        local_now = datetime.now(ZoneInfo(timezone_name))
        if local_now.weekday() == 6 or local_now.hour >= 23 or local_now.hour < 1:
            raise PermissionError("Trading is blocked on Sunday and from 23:00 to 01:00 in your selected timezone.")
        day_start = datetime.combine(local_now.date(), datetime.min.time(), tzinfo=ZoneInfo(timezone_name)).astimezone(timezone.utc)
        day_end = datetime.combine(local_now.date() + timedelta(days=1), datetime.min.time(), tzinfo=ZoneInfo(timezone_name)).astimezone(timezone.utc)
        start_stamp, end_stamp = day_start.strftime("%Y-%m-%d %H:%M:%S"), day_end.strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(DB_PATH) as conn:
            async with conn.execute("SELECT COUNT(*) FROM trades WHERE user_id=? AND mode='DEMO' AND opened_at>=? AND opened_at<? AND status!='FAILED'", (user_id, start_stamp, end_stamp)) as cur:
                demo_trades_today = int((await cur.fetchone())[0])
            async with conn.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE user_id=? AND mode='DEMO' AND status='CLOSED' AND closed_at>=? AND closed_at<?", (user_id, start_stamp, end_stamp)) as cur:
                daily_pnl = float((await cur.fetchone())[0])
        day_key = local_now.date().isoformat()
        override = await db.get_setting(f"profit_lock_override:{user_id}:{day_key}", False)
        max_demo_trades = user_limits["max_trades_per_day"]
        if demo_trades_today >= max_demo_trades:
            raise PermissionError(f"{user.get('risk_profile', 'SAFE') if user else 'SAFE'} mode daily trade limit reached ({max_demo_trades}).")
        lock_pct = user_limits["daily_profit_lock_pct"]
        if lock_pct and daily_pnl >= float(settings.get("demo_start_balance", 10000)) * lock_pct / 100 and not override:
            raise PermissionError(f"SAFE mode daily profit lock reached {lock_pct:g}%. Use Dashboard → Unlock for Today and confirm YES if you want to continue.")
        return await demo_engine.open_demo_trade(user_id, signal, settings, effective_risk_pct, lot_override)

    if not settings.get("live_trading_enabled", False) or not settings["features"].get("real_trading", True):
        raise PermissionError("Live MT5 trading is not enabled by the Admin.")
    if not settings["features"].get("prop_mode", True) and mode == "PROP":
        raise PermissionError("Prop mode is switched off by the Admin.")
    workspace = await db.get_workspace(user_id)
    if not workspace or workspace.get("status") != "active":
        raise PermissionError("Activate your private workspace by completing a verified subscription payment first.")
    if user_id not in ADMIN_IDS and not await _is_premium(user_id):
        raise PermissionError("Live execution requires an active Premium plan.")
    if not await _demo_eligible(user_id, int(settings["require_demo_days"])):
        raise PermissionError(f"Complete at least {settings['require_demo_days']} days of Demo trading before Real or Prop execution.")
    await sync_user_trades(user_id)
    await risk_manager.enforce_trade_limits(user_id, mode, settings, real_daily_unlock=real_daily_unlock, risk_pct=effective_risk_pct)
    quote = await mt5_engine.get_quote(signal["pair"], settings)
    if quote["spread_points"] > float(settings["max_spread_points"]):
        raise PermissionError(f"Spread is too high ({quote['spread_points']:.1f} points). Trade blocked.")
    account = await mt5_engine.get_account_info()
    sizing = await risk_manager.calculate_volume(signal["pair"], signal["side"], quote["ask"] if signal["side"] == "BUY" else quote["bid"], signal["stop_loss"], account["balance"], settings, effective_risk_pct)
    if lot_override is not None:
        sizing["risk_cash"] = await _validate_manual_lot(signal["pair"], signal["side"], quote["ask"] if signal["side"] == "BUY" else quote["bid"], signal["stop_loss"], account["balance"], effective_risk_pct, lot_override, settings)
        sizing["volume"] = lot_override
    if mode == "PROP":
        strategy_info = (signal.get("details") or {}).get("strategies", {})
        selected = set(strategy_info.get("selected", []))
        votes = strategy_info.get("votes", {})
        active_entry_strategies = {name for name, vote in votes.items() if vote.get("side") == signal["side"]}
        if selected and (selected - {"ict", "trend", "ftmo_safe"} or not active_entry_strategies.issubset({"ict", "trend"})):
            raise PermissionError("Prop mode allows ICT and Trend entry strategies only.")
        prop = await risk_manager.get_prop_status(user_id)
        if not prop:
            raise PermissionError("Add your Prop firm limits before opening a Prop trade.")
        if sizing["risk_cash"] >= min(prop["daily_remaining"], prop["max_remaining"]):
            raise PermissionError("Trade risk is larger than your remaining Prop loss allowance.")
    entry = quote["ask"] if signal["side"] == "BUY" else quote["bid"]
    if expected_entry is not None:
        spec = await mt5_engine.get_symbol_spec(signal["pair"], settings)
        pip = spec["point"] * (10 if spec["digits"] in {3, 5} else 1)
        max_deviation = float(settings.get("manual_entry_deviation_pips", 5)) * pip
        if abs(entry - expected_entry) > max_deviation:
            raise ValueError(f"Live price moved more than {settings.get('manual_entry_deviation_pips', 5)} pips from your submitted entry. Send a fresh signal.")
    levels = {"sl": signal["stop_loss"], "tp": signal["take_profit"]}
    if signal["side"] == "BUY" and (levels["sl"] >= entry or levels["tp"] <= entry):
        raise ValueError("Signal stop-loss or take-profit no longer matches the live quote. Analyze again.")
    if signal["side"] == "SELL" and (levels["sl"] <= entry or levels["tp"] >= entry):
        raise ValueError("Signal stop-loss or take-profit no longer matches the live quote. Analyze again.")
    result = await mt5_engine.place_order(signal["pair"], signal["side"], sizing["volume"], levels["sl"], levels["tp"], mode, settings)
    trade_id = await db.create_trade({"ticket": str(result["ticket"]), "user_id": user_id, "mode": mode, "pair": signal["pair"], "side": signal["side"], "volume": result["volume"], "entry": result["entry"], "stop_loss": result["sl"], "take_profit": result["tp"], "meta": {"signal_id": signal_id, "risk_cash": sizing["risk_cash"], "mt5_symbol": result["symbol"], "manual_signal": expected_entry is not None}})
    return {"trade_id": trade_id, **result, "risk_cash": sizing["risk_cash"], "mode": mode}


async def _validate_manual_lot(pair: str, side: str, entry: float, stop_loss: float, balance: float, risk_pct: float, volume: float, settings: dict) -> float:
    spec = await mt5_engine.get_symbol_spec(pair, settings)
    steps = round((volume - spec["volume_min"]) / spec["volume_step"])
    if volume < spec["volume_min"] or volume > spec["volume_max"] or abs(spec["volume_min"] + steps * spec["volume_step"] - volume) > 1e-7:
        raise ValueError(f"Lot size must be between {spec['volume_min']} and {spec['volume_max']} in steps of {spec['volume_step']}.")
    loss = abs(await mt5_engine.calc_profit(side, pair, volume, entry, stop_loss, settings))
    if loss > balance * risk_pct / 100 + 0.01:
        raise ValueError(f"That lot size risks {loss / balance * 100:.2f}%, above the selected {risk_pct:.2f}% risk. Reduce Lot or raise Risk within the Admin cap.")
    return loss


async def _get_owned_trade(user_id: int, trade_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM trades WHERE id=?", (trade_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        raise ValueError("Trade record not found.")
    trade = dict(row)
    if trade["user_id"] != user_id and user_id not in ADMIN_IDS:
        raise PermissionError("You cannot change another user's trade.")
    if trade["status"] != "OPEN":
        raise ValueError("This trade is already closed.")
    return trade


async def _get_owned_closed_trade(user_id: int, trade_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM trades WHERE id=?", (trade_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        raise ValueError("Trade record not found.")
    trade = dict(row)
    if trade["user_id"] != user_id and user_id not in ADMIN_IDS:
        raise PermissionError("You cannot access another user's trade.")
    if trade["status"] != "CLOSED":
        raise ValueError("This trade has not closed yet.")
    return trade


async def _manage_trade_scoped(user_id: int, trade_id: int, action: str, settings: dict) -> dict:
    trade = await _get_owned_trade(user_id, trade_id)
    if trade["mode"] == "DEMO":
        if action == "close":
            return await demo_engine.close_demo_trade(trade, settings)
        if action == "breakeven":
            async with aiosqlite.connect(DB_PATH) as conn:
                await conn.execute("UPDATE trades SET stop_loss=entry WHERE id=?", (trade_id,))
                await conn.commit()
            return {"action": "breakeven", "stop_loss": trade["entry"]}
        if action == "half":
            half = trade["volume"] / 2
            if half <= 0:
                raise ValueError("Position is too small to close half.")
            quote = await mt5_engine.get_quote(trade["pair"], settings)
            close_price = quote["bid"] if trade["side"] == "BUY" else quote["ask"]
            pnl = await mt5_engine.calc_profit(trade["side"], trade["pair"], half, trade["entry"], close_price, settings)
            async with aiosqlite.connect(DB_PATH) as conn:
                await conn.execute("UPDATE trades SET volume=volume-?,pnl=pnl+? WHERE id=?", (half, pnl, trade_id))
                await conn.execute("UPDATE demo_accounts SET balance=balance+?,equity=equity+? WHERE user_id=?", (pnl, pnl, user_id))
                await conn.commit()
            return {"trade_id": trade_id, "pnl": pnl, "close_price": close_price}
    ticket = int(trade["ticket"])
    if action == "breakeven":
        result = await mt5_engine.modify_position(ticket, float(trade["entry"]), float(trade["take_profit"] or 0))
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE trades SET stop_loss=? WHERE id=?", (trade["entry"], trade_id))
            await conn.commit()
        return result
    if action not in {"close", "half"}:
        raise ValueError("Unknown trade action.")
    volume = trade["volume"] / 2 if action == "half" else None
    if volume is not None:
        spec = await mt5_engine.get_symbol_spec(trade["pair"], settings)
        if volume < spec["volume_min"]:
            raise ValueError("Half of this position is below the broker minimum lot size.")
    result = await mt5_engine.close_position(ticket, volume)
    quote = await mt5_engine.get_quote(trade["pair"], settings)
    close_price = quote["bid"] if trade["side"] == "BUY" else quote["ask"]
    realized = await mt5_engine.calc_profit(trade["side"], trade["pair"], result["volume"], trade["entry"], close_price, settings)
    async with aiosqlite.connect(DB_PATH) as conn:
        if action == "close":
            await conn.execute("UPDATE trades SET status='CLOSED',pnl=pnl+?,closed_at=CURRENT_TIMESTAMP WHERE id=?", (realized, trade_id))
        else:
            await conn.execute("UPDATE trades SET volume=volume-?,pnl=pnl+? WHERE id=?", (result["volume"], realized, trade_id))
        await conn.commit()
    if action == "close":
        await telegram_notify.notify_trade_closed(user_id, trade, realized + float(trade.get("pnl") or 0))
    else:
        await telegram_notify.notify_user(user_id, f"ℹ️ Partial close: {result['volume']} lot of {trade['side']} {trade['pair']} closed · realized {realized:+.2f} USD · {trade['volume'] - result['volume']} lot still open.")
    return {**result, "realized_pnl": realized, "trade_id": trade_id}


async def _sync_user_trades_scoped(user_id: int) -> None:
    try:
        positions = await mt5_engine.get_positions()
        deals = await mt5_engine.get_deal_history(120)
    except RuntimeError:
        return
    active = {str(p["ticket"]): p for p in positions}
    rows = await db.open_trades(user_id)
    async with aiosqlite.connect(DB_PATH) as conn:
        for trade in rows:
            if trade["mode"] == "DEMO":
                continue
            live = active.get(str(trade["ticket"]))
            if live:
                await conn.execute("UPDATE trades SET pnl=?,stop_loss=?,take_profit=?,volume=? WHERE id=?", (live["profit"] + live["swap"], live["sl"], live["tp"], live["volume"], trade["id"]))
                continue
            try:
                ticket = int(trade["ticket"])
            except (ValueError, TypeError):
                continue
            exits = [d for d in deals if d["position_id"] == ticket and d["entry"] in {1, 2, 3}]
            if exits:
                pnl = sum(d["profit"] + d["commission"] + d["swap"] for d in exits)
                await conn.execute("UPDATE trades SET status='CLOSED',pnl=?,closed_at=CURRENT_TIMESTAMP WHERE id=?", (pnl, trade["id"]))
                await telegram_notify.notify_trade_closed(user_id, trade, pnl)
        await conn.commit()


async def open_trade(user_id: int, signal_id: int, mode: str, settings: dict, risk_pct: float | None = None, is_auto: bool = False, expected_entry: float | None = None, lot_override: float | None = None, news_override: bool = False, real_daily_unlock: bool = False) -> dict:
    if mode == "DEMO":
        result = await _open_trade_scoped(user_id, signal_id, mode, settings, risk_pct, is_auto, expected_entry, lot_override, news_override, real_daily_unlock)
    else:
        async with mt5_engine.account_session(user_id):
            result = await _open_trade_scoped(user_id, signal_id, mode, settings, risk_pct, is_auto, expected_entry, lot_override, news_override, real_daily_unlock)
    try:
        signal = await db.get_signal(signal_id) or {}
        await telegram_notify.notify_trade_opened(user_id, {**result, "side": result.get("side") or signal.get("side"), "pair": result.get("pair") or signal.get("pair"), "mode": mode})
    except Exception:
        pass
    return result


async def manage_trade(user_id: int, trade_id: int, action: str, settings: dict) -> dict:
    trade = await _get_owned_trade(user_id, trade_id)
    if trade["mode"] == "DEMO":
        result = await _manage_trade_scoped(user_id, trade_id, action, settings)
        if action == "close":
            await telegram_notify.notify_trade_closed(user_id, trade, float(trade.get("pnl") or 0) + float(result.get("pnl") or 0) + float(result.get("realized_pnl") or 0))
        return result
    async with mt5_engine.account_session(user_id):
        return await _manage_trade_scoped(user_id, trade_id, action, settings)


async def sync_user_trades(user_id: int) -> None:
    user_trades = await db.open_trades(user_id)
    if not any(t["mode"] != "DEMO" for t in user_trades):
        return
    try:
        async with mt5_engine.account_session(user_id):
            await _sync_user_trades_scoped(user_id)
    except RuntimeError:
        return


async def close_all_managed(admin_id: int, settings: dict) -> dict:
    if admin_id not in ADMIN_IDS:
        raise PermissionError("Admin access required.")
    closed, failed = 0, 0
    for user in await db.list_users(10000):
        rows = [t for t in await db.open_trades(user["user_id"]) if t["mode"] != "DEMO"]
        if not rows:
            continue
        try:
            async with mt5_engine.account_session(user["user_id"]):
                positions = await mt5_engine.get_positions()
                selected = [p for p in positions if str(p["ticket"]) in {str(t["ticket"]) for t in rows}]
                for position in selected:
                    try:
                        await mt5_engine.close_position(position["ticket"])
                        await db.audit(admin_id, "managed_mt5_position_closed", {"user_id": user["user_id"], "ticket": position["ticket"], "symbol": position["symbol"]})
                        closed += 1
                    except (RuntimeError, ValueError):
                        failed += 1
        except RuntimeError:
            failed += len(rows)
    return {"closed": closed, "failed": failed}


async def close_all_positions(admin_id: int) -> dict:
    """Admin-authorized account-wide close; includes positions opened outside this bot."""
    if admin_id not in ADMIN_IDS:
        raise PermissionError("Admin access required.")
    closed, failed, results = 0, 0, []
    owners = [user["user_id"] for user in await db.list_users(10000) if await db.get_user_broker_summary(user["user_id"])]
    for owner_id in owners:
        try:
            async with mt5_engine.account_session(owner_id):
                positions = await mt5_engine.get_positions()
                for position in positions:
                    try:
                        await mt5_engine.close_position(int(position["ticket"]))
                        results.append({"user_id": owner_id, "ticket": position["ticket"], "symbol": position["symbol"], "closed": True})
                        await db.audit(admin_id, "account_position_closed", {"user_id": owner_id, "ticket": position["ticket"], "symbol": position["symbol"], "magic": position.get("magic"), "comment": position.get("comment", "")})
                        closed += 1
                    except (RuntimeError, ValueError) as exc:
                        results.append({"user_id": owner_id, "ticket": position["ticket"], "symbol": position["symbol"], "closed": False, "error": str(exc)[:180]})
                        failed += 1
        except (RuntimeError, ValueError) as exc:
            results.append({"user_id": owner_id, "closed": False, "error": str(exc)[:180]})
            failed += 1
    return {"closed": closed, "failed": failed, "positions": results}


async def manage_positions(settings: dict) -> dict:
    """Manage each user's live positions only while that user's MT5 account is selected."""
    users = await db.list_users(10000)
    now = datetime.now(ZoneInfo(TIMEZONE))
    friday_close = bool(settings.get("friday_close_enabled", True)) and now.weekday() == 4 and now.hour >= int(settings.get("friday_close_hour", 21))
    managed = modified = closed = failed = 0
    for user in users:
        user_id = int(user["user_id"])
        trades = [t for t in await db.open_trades(user_id) if t["mode"] != "DEMO"]
        if not trades:
            continue
        try:
            async with mt5_engine.account_session(user_id):
                live = {str(p["ticket"]): p for p in await mt5_engine.get_positions()}
                for trade in trades:
                    position = live.get(str(trade["ticket"]))
                    if not position:
                        continue
                    managed += 1
                    try:
                        if trade["mode"] == "PROP":
                            prop_state = await risk_manager.get_prop_status(user_id)
                            if prop_state and (prop_state["health"] in {"WARNING", "BREACHED"} or prop_state.get("phase_target_reached")):
                                await mt5_engine.close_position(int(trade["ticket"]))
                                closed += 1
                                continue
                        if friday_close:
                            await mt5_engine.close_position(int(trade["ticket"]))
                            closed += 1
                            continue
                        if not settings.get("trailing_enabled", True) and not settings.get("break_even_enabled", True):
                            continue
                        quote = await mt5_engine.get_quote(trade["pair"], settings)
                        spec = await mt5_engine.get_symbol_spec(trade["pair"], settings)
                        pip = spec["point"] * (10 if spec["digits"] in {3, 5} else 1)
                        entry, current = float(trade["entry"]), float(quote["bid"] if trade["side"] == "BUY" else quote["ask"])
                        gain = (current - entry) / pip if trade["side"] == "BUY" else (entry - current) / pip
                        old_sl = float(position.get("sl") or 0)
                        new_sl = old_sl
                        if settings.get("trailing_enabled", True) and gain >= float(settings.get("trailing_start_pips", 30)):
                            candidate = current - float(settings.get("trailing_distance_pips", 15)) * pip if trade["side"] == "BUY" else current + float(settings.get("trailing_distance_pips", 15)) * pip
                            if (trade["side"] == "BUY" and candidate > max(old_sl, entry)) or (trade["side"] == "SELL" and (old_sl == 0 or candidate < min(old_sl, entry))):
                                new_sl = candidate
                        elif settings.get("break_even_enabled", True) and gain >= float(settings.get("break_even_pips", 20)):
                            if (trade["side"] == "BUY" and old_sl < entry) or (trade["side"] == "SELL" and (old_sl == 0 or old_sl > entry)):
                                new_sl = entry
                        if new_sl != old_sl and new_sl > 0:
                            await mt5_engine.modify_position(int(trade["ticket"]), round(new_sl, spec["digits"]), float(trade["take_profit"] or 0))
                            async with aiosqlite.connect(DB_PATH) as conn:
                                await conn.execute("UPDATE trades SET stop_loss=? WHERE id=? AND user_id=?", (round(new_sl, spec["digits"]), trade["id"], user_id))
                                await conn.commit()
                            modified += 1
                    except (RuntimeError, ValueError, TypeError):
                        failed += 1
                if closed:
                    await _sync_user_trades_scoped(user_id)
        except RuntimeError:
            failed += len(trades)
    return {"managed": managed, "modified": modified, "closed": closed, "failed": failed}
