from __future__ import annotations

from datetime import datetime, timedelta, timezone

import aiosqlite

from . import db


async def premium_active(user_id: int) -> bool:
    user = await db.get_user(user_id)
    if not user or user["plan"] == "Free":
        trial = await db.trial_status(user_id)
        return bool(trial["active"])
    if user["plan"] == "Lifetime":
        return True
    try:
        return bool(user["premium_until"] and datetime.fromisoformat(user["premium_until"].replace("Z", "+00:00")) > datetime.now(timezone.utc))
    except ValueError:
        return False


async def request_plan(user_id: int, plan: str, method: str) -> int:
    settings = await db.get_settings()
    plan_data = settings["plans"].get(plan)
    if not plan_data or plan == "Free":
        raise ValueError("Choose an active paid plan.")
    method_key = {"stars": "telegram_stars", "bank": "bank_transfer", "crypto": "crypto", "stripe": "stripe"}.get(method)
    if not method_key or not settings["payment_methods"].get(method_key, False):
        raise ValueError("That payment method is switched off by the Admin.")
    feature_key = "telegram_stars" if method == "stars" else "manual_payments" if method in {"bank", "crypto"} else "subscriptions"
    if not settings["features"].get("subscriptions", True) or not settings["features"].get(feature_key, True):
        raise ValueError("Subscriptions or this payment feature is switched off by the Admin.")
    amount = float(plan_data.get("stars_price", 0)) if method == "stars" else float(plan_data["price"])
    currency = "XTR" if method == "stars" else str(plan_data["currency"])
    if amount <= 0:
        raise ValueError("The Admin has not configured a price for this payment method and plan.")
    async with aiosqlite.connect(db.DB_PATH) as conn:
        cur = await conn.execute("INSERT INTO subscriptions(user_id,plan,status,payment_method,amount,currency) VALUES(?,?,'PENDING',?,?,?)", (user_id, plan, method, amount, currency))
        await conn.commit()
        return int(cur.lastrowid)


async def approve_payment(payment_id: int, admin_id: int, provider_ref: str = "") -> dict:
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM subscriptions WHERE id=?", (payment_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            raise ValueError("Payment request not found.")
        if row["status"] == "APPROVED":
            raise ValueError("Payment request is already approved.")
        plan = row["plan"]
        settings = await db.get_settings()
        days = int(settings["plans"].get(plan, {}).get("duration_days", 30))
        start = datetime.now(timezone.utc)
        current_user = await db.get_user(row["user_id"])
        if current_user and current_user.get("premium_until") and plan != "Lifetime":
            try:
                old_expiry = datetime.fromisoformat(current_user["premium_until"].replace("Z", "+00:00"))
                start = max(start, old_expiry)
            except ValueError:
                pass
        expiry = (start + timedelta(days=days)).isoformat() if days < 30000 else None
        await conn.execute("UPDATE subscriptions SET status='APPROVED',provider_ref=?,starts_at=?,expires_at=?,reviewed_by=? WHERE id=?", (provider_ref[:200], datetime.now(timezone.utc).isoformat(), expiry, admin_id, payment_id))
        await conn.execute("UPDATE users SET plan=?,premium_until=? WHERE user_id=?", (plan, expiry, row["user_id"]))
        await conn.commit()
    await db.audit(admin_id, "subscription_approved", {"payment_id": payment_id, "user_id": row["user_id"], "plan": plan})
    await db.activate_workspace(int(row["user_id"]))
    return {"user_id": row["user_id"], "plan": plan, "expires_at": expiry}


async def set_plan(user_id: int, plan: str, admin_id: int) -> None:
    settings = await db.get_settings()
    if plan not in settings["plans"]:
        raise ValueError("Plan does not exist in Admin Settings.")
    days = int(settings["plans"][plan]["duration_days"])
    expires = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat() if plan != "Free" and days < 30000 else None
    async with aiosqlite.connect(db.DB_PATH) as conn:
        await conn.execute("UPDATE users SET plan=?,premium_until=? WHERE user_id=?", (plan, expires, user_id))
        await conn.commit()
    if plan == "Free":
        await db.set_workspace_status(user_id, "suspended")
    else:
        await db.activate_workspace(user_id)
    await db.audit(admin_id, "subscription_plan_changed", {"user_id": user_id, "plan": plan})


async def pending_payments(limit: int = 100) -> list[dict]:
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM subscriptions WHERE status='PENDING' ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) async for row in cur]

