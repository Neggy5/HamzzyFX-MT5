from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import aiosqlite

from . import ai_engine, db, trade_engine
from .config import DB_PATH


async def build_journal(user_id: int, period: str = "weekly") -> dict:
    await trade_engine.sync_user_trades(user_id)
    now = datetime.now(timezone.utc)
    start = now - (timedelta(days=7) if period == "weekly" else timedelta(days=1))
    label = f"{period}:{start.date().isoformat()}"
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT pair,mode,side,pnl,opened_at,closed_at FROM trades WHERE user_id=? AND status='CLOSED' AND mode!='DEMO' AND closed_at>=? ORDER BY closed_at", (user_id, start.isoformat()))
        trades = [dict(row) async for row in cur]
    wins = [x for x in trades if float(x["pnl"]) > 0]
    losses = [x for x in trades if float(x["pnl"]) < 0]
    by_pair: dict[str, float] = {}
    for item in trades:
        by_pair[item["pair"]] = by_pair.get(item["pair"], 0.0) + float(item["pnl"])
    best_pair = max(by_pair, key=by_pair.get) if by_pair else None
    worst_pair = min(by_pair, key=by_pair.get) if by_pair else None
    data = {"period": period, "from": start.isoformat(), "to": now.isoformat(), "trades": len(trades), "wins": len(wins), "losses": len(losses), "win_rate": round(100 * len(wins) / len(trades), 1) if trades else None, "net_pnl": round(sum(float(x["pnl"]) for x in trades), 2), "best_pair": best_pair, "worst_pair": worst_pair, "pairs_pnl": by_pair}
    if trades:
        try:
            advice = await ai_engine._request(f"Review these verified trade counts and P/L only. Give 3 short English bullets: what went well, a mistake to watch, and a next step. Do not promise returns. Data: {json.dumps(data)}", system="You are a careful performance reviewer. Use clear English and only the supplied trade data.", max_tokens=220)
        except RuntimeError:
            advice = "AI no connect. Review each entry against your plan; avoid revenge trading and keep the configured risk limit."
    else:
        advice = "No completed Real/Prop trades were recorded in this report period. Demo trades are kept separate."
    report = {**data, "advice": advice}
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT id FROM journal WHERE user_id=? AND period=?", (user_id, label)) as cur:
            existing = await cur.fetchone()
        if existing:
            await conn.execute("UPDATE journal SET content=?,created_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(report, ensure_ascii=False), existing[0]))
        else:
            await conn.execute("INSERT INTO journal(user_id,period,content) VALUES(?,?,?)", (user_id, label, json.dumps(report, ensure_ascii=False)))
        await conn.commit()
    return report


async def get_reports(user_id: int, limit: int = 20) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM journal WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit))
        rows = [dict(row) async for row in cur]
    for row in rows:
        try:
            row["content"] = json.loads(row["content"])
        except json.JSONDecodeError:
            pass
    return rows


async def discipline_streak(user_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as conn:
        async with conn.execute("SELECT day_key,breached FROM prop_daily_snapshots WHERE user_id=? ORDER BY day_key DESC LIMIT 60", (user_id,)) as cur:
            days = await cur.fetchall()
    streak = 0
    expected = datetime.now(timezone.utc).date()
    for day, breached in days:
        current = datetime.strptime(day, "%Y-%m-%d").date()
        if current > expected:
            continue
        if current < expected:
            break
        if breached:
            break
        streak += 1
        expected = current - timedelta(days=1)
    badge = "Prop King" if streak >= 30 else "Master" if streak >= 14 else "Disciplined Trader" if streak >= 7 else "Building consistency"
    return {"days": streak, "badge": badge}

