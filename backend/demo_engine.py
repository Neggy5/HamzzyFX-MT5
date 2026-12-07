from __future__ import annotations

import time
from datetime import datetime, timezone

import aiosqlite

from . import db, mt5_engine, risk_manager
from .config import DB_PATH


async def start_demo(user_id: int, settings: dict, reset: bool = False) -> dict:
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT balance,equity,started_at FROM demo_accounts WHERE user_id=?", (user_id,)) as cur:
            account = await cur.fetchone()
        if not account or reset:
            if reset:
                await conn.execute("DELETE FROM trades WHERE user_id=? AND mode='DEMO'", (user_id,))
            balance = float(settings["demo_start_balance"])
            await conn.execute("INSERT INTO demo_accounts(user_id,balance,equity,started_at) VALUES(?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET balance=excluded.balance,equity=excluded.equity,started_at=CURRENT_TIMESTAMP", (user_id, balance, balance))
            await conn.commit()
    return await demo_summary(user_id)


async def demo_summary(user_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT balance,equity,started_at FROM demo_accounts WHERE user_id=?", (user_id,)) as cur:
            account = await cur.fetchone()
        if not account:
            return {"started": False, "balance": 0, "equity": 0, "open_trades": 0, "days": 0}
        async with conn.execute("SELECT COUNT(*),COALESCE(SUM(CASE WHEN status='OPEN' THEN 1 ELSE 0 END),0) FROM trades WHERE user_id=? AND mode='DEMO'", (user_id,)) as cur:
            total, opened = await cur.fetchone()
    started = str(account[2])
    started_dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
    if started_dt.tzinfo is None:
        started_dt = started_dt.replace(tzinfo=timezone.utc)
    return {"started": True, "balance": float(account[0]), "equity": float(account[1]), "started_at": started, "days": max(0, int((time.time() - started_dt.timestamp()) / 86400)), "total_trades": total, "open_trades": opened}


async def open_demo_trade(user_id: int, signal: dict, settings: dict, risk_pct: float | None = None, lot_override: float | None = None) -> dict:
    summary = await demo_summary(user_id)
    if not summary["started"]:
        await start_demo(user_id, settings)
        summary = await demo_summary(user_id)
    if signal["side"] not in {"BUY", "SELL"}:
        raise ValueError("WAIT signals cannot be traded.")
    sizing = await risk_manager.calculate_volume(signal["pair"], signal["side"], float(signal["entry"]), float(signal["stop_loss"]), summary["balance"], settings, risk_pct)
    if lot_override is not None:
        from .trade_engine import _validate_manual_lot
        sizing["risk_cash"] = await _validate_manual_lot(signal["pair"], signal["side"], float(signal["entry"]), float(signal["stop_loss"]), summary["balance"], risk_pct or float(settings["risk_per_trade_pct"]), lot_override, settings)
        sizing["volume"] = lot_override
    ticket = f"DEMO-{user_id}-{int(time.time() * 1000)}"
    trade_id = await db.create_trade({"ticket": ticket, "user_id": user_id, "mode": "DEMO", "pair": signal["pair"], "side": signal["side"], "volume": sizing["volume"], "entry": signal["entry"], "stop_loss": signal["stop_loss"], "take_profit": signal["take_profit"], "meta": {"risk_cash": sizing["risk_cash"], "signal_id": signal.get("id"), "manual_signal": bool((signal.get("details") or {}).get("manual_signal"))}})
    return {"trade_id": trade_id, "ticket": ticket, **sizing}


async def update_demo_equity(user_id: int, settings: dict) -> dict:
    summary = await demo_summary(user_id)
    if not summary["started"]:
        return summary
    open_rows = await db.open_trades(user_id, "DEMO")
    floating = 0.0
    for trade in open_rows:
        try:
            quote = await mt5_engine.get_quote(trade["pair"], settings)
            close = quote["bid"] if trade["side"] == "BUY" else quote["ask"]
            floating += await mt5_engine.calc_profit(trade["side"], trade["pair"], trade["volume"], trade["entry"], close, settings)
        except RuntimeError:
            continue
    summary["equity"] = summary["balance"] + floating
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE demo_accounts SET equity=? WHERE user_id=?", (summary["equity"], user_id))
        await conn.commit()
    return summary


async def close_demo_trade(trade: dict, settings: dict) -> dict:
    quote = await mt5_engine.get_quote(trade["pair"], settings)
    close_price = quote["bid"] if trade["side"] == "BUY" else quote["ask"]
    pnl = await mt5_engine.calc_profit(trade["side"], trade["pair"], trade["volume"], trade["entry"], close_price, settings)
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE trades SET status='CLOSED',pnl=?,closed_at=CURRENT_TIMESTAMP WHERE id=? AND status='OPEN'", (pnl, trade["id"]))
        await conn.execute("UPDATE demo_accounts SET balance=balance+?,equity=equity+? WHERE user_id=?", (pnl, pnl, trade["user_id"]))
        await conn.commit()
    return {"trade_id": trade["id"], "pnl": pnl, "close_price": close_price}

