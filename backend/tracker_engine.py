from __future__ import annotations

import aiosqlite

from . import analysis_engine, db, demo_engine, mt5_engine, risk_manager
from .security import is_admin


async def get_trackers() -> list[dict]:
    settings = await db.get_settings()
    results = []
    for pair in settings["pairs"]:
        try:
            quote = await mt5_engine.get_quote(pair, settings)
            candles = await mt5_engine.get_candles(pair, "15m", 100, settings)
            analysis = analysis_engine.analyze_timeframe(candles)
            core = analysis_engine.score_multi_timeframe({"15m": analysis}, settings["core_weights"])
            side = core["side"] if core["core_score"] >= settings["score_threshold"] else "WAIT"
            results.append({"pair": pair, "symbol": quote["symbol"], "price": quote["bid"], "bid": quote["bid"], "ask": quote["ask"], "trend": analysis["trend"], "score": core["core_score"], "signal": side, "pin_bar": analysis["pin_bar"], "pin_hitted": None, "spread_points": quote["spread_points"], "updated_at": quote["time"]})
        except (RuntimeError, ValueError) as exc:
            results.append({"pair": pair, "error": str(exc)[:160]})
    return results


async def dashboard(user_id: int) -> dict:
    settings = await db.get_settings()
    from .trade_engine import sync_user_trades
    await sync_user_trades(user_id)
    account = None
    account_error = None
    positions = []
    account_guard = None
    workspace = await db.get_workspace(user_id)
    credentials = await db.get_user_broker_credentials(user_id) if workspace and workspace.get("status") == "active" else None
    # METAAPI_* represents the operator's shared demo account, not an account
    # belonging to every Telegram user. Only admins may view/control that account.
    shared_metaapi = mt5_engine.metaapi_enabled() and is_admin(user_id)
    if credentials or shared_metaapi:
        try:
            if shared_metaapi:
                async with mt5_engine.account_session(user_id):
                    account = await mt5_engine.get_account_info()
                    positions = await mt5_engine.get_positions()
                    account_guard = await risk_manager.account_risk_status(settings, user_id)
            else:
                async with mt5_engine.credentials_session(credentials):
                    account = await mt5_engine.get_account_info()
                    positions = await mt5_engine.get_positions()
                    account_guard = await risk_manager.account_risk_status(settings, user_id)
            await db.update_user_broker_snapshot(user_id, account)
        except RuntimeError as exc:
            account_error = str(exc)
    else:
        account_error = "Your private workspace is activated after payment. Connect your MT5 account in Workspace Settings."
    if account and (credentials or shared_metaapi):
        async with mt5_engine.account_session(user_id):
            demo = await demo_engine.update_demo_equity(user_id, settings)
    else:
        demo = await demo_engine.demo_summary(user_id)
    prop = None
    if settings["features"].get("prop_mode", True) and account:
        if shared_metaapi:
            async with mt5_engine.account_session(user_id):
                prop = await risk_manager.get_prop_status(user_id)
        else:
            async with mt5_engine.credentials_session(credentials):
                prop = await risk_manager.get_prop_status(user_id)
    trades = await db.user_trades(user_id, limit=500)
    closed = [t for t in trades if t["status"] == "CLOSED" and t["mode"] != "DEMO"]
    wins = sum(1 for t in closed if float(t["pnl"]) > 0)
    losses = sum(1 for t in closed if float(t["pnl"]) < 0)
    resolved = wins + losses
    return {
        "account": account, "account_error": account_error, "account_guard": account_guard,
        "positions": [p for p in positions if p.get("magic") == 744368],
        "demo": demo, "prop": prop,
        "stats": {"closed": len(closed), "wins": wins, "losses": losses, "win_rate": round(wins * 100 / resolved, 1) if resolved else None, "net_pnl": round(sum(float(t["pnl"]) for t in closed), 2)},
        "ai_enabled": bool(settings["features"].get("ai_scoring") and settings["ai"].get("enabled")),
        "live_trading_enabled": bool(settings.get("live_trading_enabled")),
    }


async def user_stats(user_id: int, mode: str | None = None) -> dict:
    trades = await db.user_trades(user_id, mode, 2000)
    closed = [row for row in trades if row["status"] == "CLOSED"]
    wins = sum(1 for t in closed if t["pnl"] > 0)
    losses = sum(1 for t in closed if t["pnl"] < 0)
    return {"trades": len(closed), "wins": wins, "losses": losses, "win_rate": round(100 * wins / (wins + losses), 1) if wins + losses else None, "net_pnl": round(sum(float(t["pnl"]) for t in closed), 2)}

