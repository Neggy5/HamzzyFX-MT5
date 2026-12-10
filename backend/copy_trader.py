"""Copy trading: mirror the admin's trades to opted-in followers' demo accounts.

The admin's trade (manual MT5 order, AI auto demo trade, or manual signal) is mirrored
as a DEMO journal trade for every follower. Followers opt in via the mini app.
"""
from __future__ import annotations

import json
import logging
import time

import aiosqlite
import contextlib

from . import db, demo_engine, telegram_notify
from .config import ADMIN_IDS, DB_PATH

log = logging.getLogger(__name__)

MAX_FOLLOWERS = 50


async def get_config() -> dict:
    data = await db.get_setting("copy_trading", {"enabled": False, "followers": []})
    followers = data.get("followers", [])
    return {"enabled": bool(data.get("enabled")), "follower_count": len(followers), "max_followers": MAX_FOLLOWERS}


async def admin_set_enabled(enabled: bool) -> dict:
    data = await db.get_setting("copy_trading", {"enabled": False, "followers": []})
    data["enabled"] = bool(enabled)
    await db.set_setting("copy_trading", data)
    return await get_config()


async def follow(user_id: int, follow: bool) -> dict:
    data = await db.get_setting("copy_trading", {"enabled": False, "followers": []})
    followers = [int(f) for f in data.get("followers", [])]
    if follow:
        if user_id not in followers:
            if len(followers) >= MAX_FOLLOWERS:
                raise ValueError(f"Copy trading is full ({MAX_FOLLOWERS} followers). Ask the Admin.")
            followers.append(user_id)
    else:
        followers = [f for f in followers if f != user_id]
    data["followers"] = followers
    await db.set_setting("copy_trading", data)
    return {"following": user_id in followers, "follower_count": len(followers)}


async def is_following(user_id: int) -> bool:
    data = await db.get_setting("copy_trading", {"enabled": False, "followers": []})
    return user_id in [int(f) for f in data.get("followers", [])] and bool(data.get("enabled"))


async def mirror_trade(source: dict) -> dict:
    """Mirror an already-opened admin trade to followers. source: {pair, side, volume, entry, stop_loss, take_profit, source_label}."""
    data = await db.get_setting("copy_trading", {"enabled": False, "followers": []})
    if not data.get("enabled"):
        return {"skipped": "copy trading is off"}
    followers = [int(f) for f in data.get("followers", [])]
    mirrored = []
    errors = []
    for uid in followers[:MAX_FOLLOWERS]:
        try:
            settings = await db.get_settings()
            summary = await demo_engine.demo_summary(uid)
            if not summary.get("started"):
                continue
            signal = {
                "id": None,
                "pair": source["pair"],
                "side": source["side"],
                "entry": float(source.get("entry") or 0),
                "stop_loss": float(source.get("stop_loss") or 0),
                "take_profit": float(source.get("take_profit") or 0),
                "score": 100,
                "core_score": 100,
                "timeframe": "COPY",
                "details": {"copied": True, "source_label": source.get("source_label", "")},
            }
            result = await demo_engine.open_demo_trade(uid, signal, settings, lot_override=source.get("volume"))
            async with _db_write() as conn:
                await conn.execute("UPDATE trades SET meta=? WHERE id=?", (json.dumps({"risk_cash": result.get("risk_cash"), "copied": True, "source_label": source.get("source_label", "")}), result["trade_id"]))
                await conn.commit()
            mirrored.append(uid)
            await telegram_notify.notify_trade_opened(uid, {"trade_id": result["trade_id"], "ticket": result["ticket"], "pair": source["pair"], "side": source["side"], "volume": source.get("volume"), "mode": "DEMO"})
        except Exception as exc:
            log.warning("copy trade to %s failed: %s", uid, exc)
            errors.append({"user_id": uid, "error": str(exc)[:120]})
    return {"mirrored": len(mirrored), "errors": errors}



@contextlib.asynccontextmanager
async def _db_write():
    async with aiosqlite.connect(DB_PATH) as conn:
        yield conn
