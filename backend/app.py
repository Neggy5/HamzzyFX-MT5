from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from io import BytesIO
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from telegram import LabeledPrice

from . import admin, ai_engine, analysis_engine, auto_trader, backtest_engine, copy_trader, db, demo_engine, journal_engine, metaapi_engine, mt5_engine, news_engine, payment_engine, prop_rules as prop_rule_engine, prop_watchdog, risk_manager, signals, subscriptions, trade_engine, tracker_engine, strategy_engine, voice
from .config import ADMIN_IDS, DB_PATH, DEFAULT_SETTINGS, MINI_APP_URL, REDIS_URL, ROOT, TRADING_MODE, TRADING_ROLE, VPS_URL, WORKER_API_KEY, WORKER_QUEUE_ENABLED
from .security import decrypt_secret, encrypt_secret, is_admin, safe_error, verify_telegram_init_data

log = logging.getLogger("hamzzyfx.api")
app = FastAPI(title="HamzzyFX Telegram MT5 Backend", docs_url=None, redoc_url=None)
app.state.telegram_application = None


async def notify_payment_activation(result: dict) -> None:
    application = app.state.telegram_application
    if application is None:
        return
    user_id = int(result["user_id"])
    text = f"Payment received. {result['plan']} is active until {result['expires_at'] or 'lifetime'}. Your private workspace is ready."
    try:
        await voice.notify_user(application.bot, user_id, text, category="payment")
    except Exception as exc:
        log.info("Payment confirmation notification failed for user %s: %s", user_id, str(exc)[:180])
    for admin_id in ADMIN_IDS:
        try:
            await voice.notify_user(application.bot, admin_id, f"Payment confirmed for Telegram user {user_id}: {result['plan']} plan.", category="payment_admin")
        except Exception as exc:
            log.info("Payment admin notification failed for user %s: %s", admin_id, str(exc)[:180])


def require_worker_key(authorization: str | None) -> None:
    import hmac
    from .config import WORKER_API_KEY
    sent = (authorization or "").removeprefix("Bearer ").strip()
    if not WORKER_API_KEY or not sent or not hmac.compare_digest(sent, WORKER_API_KEY):
        raise HTTPException(401, "Invalid Worker credentials.")


@app.post("/api/worker/jobs/claim")
async def worker_claim(payload: dict, authorization: str | None = Header(default=None)) -> dict:
    require_worker_key(authorization)
    worker_id = str(payload.get("worker_id", ""))[:100]
    if not worker_id:
        raise HTTPException(400, "Worker ID is required.")
    await db.worker_heartbeat(worker_id)
    try:
        return {"job": await db.claim_worker_job(worker_id)}
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/worker/jobs/{job_id}/complete")
async def worker_complete(job_id: str, payload: dict, authorization: str | None = Header(default=None)) -> dict:
    require_worker_key(authorization)
    ok = bool(payload.get("ok"))
    completed = await db.complete_worker_job(job_id, result=payload.get("result") if ok else None, error=None if ok else str(payload.get("error", "Worker request failed.")))
    if not completed:
        raise HTTPException(409, "Job is no longer awaiting Worker completion.")
    return {"completed": True}


class TradeRequest(BaseModel):
    signal_id: int = Field(gt=0)
    mode: str = Field(pattern="^(DEMO|REAL|PROP)$")
    risk_pct: float | None = Field(default=None, gt=0, le=5)


class ManualOrderRequest(BaseModel):
    pair: str = Field(min_length=3, max_length=24)
    side: str = Field(pattern="^(BUY|SELL)$")
    volume: float = Field(gt=0, le=100)
    sl: float | None = Field(default=None, gt=0)
    tp: float | None = Field(default=None, gt=0)


class ManualSignalRequest(BaseModel):
    side: str = Field(pattern="^(BUY|SELL)$")
    pair: str = Field(min_length=3, max_length=24)
    entry: float = Field(gt=0)
    stop_loss: float = Field(gt=0)
    take_profit: float = Field(gt=0)
    mode: str = Field(pattern="^(DEMO|REAL|PROP)$")
    risk_pct: float | None = Field(default=None, gt=0, le=5)


class WinImageRequest(BaseModel):
    image: str = Field(min_length=100, max_length=6_000_000)


class PropRequest(BaseModel):
    initial_balance: float = Field(gt=0, le=100000000)
    daily_limit_pct: float = Field(default=5, gt=0, le=100)
    max_drawdown_pct: float = Field(default=10, gt=0, le=100)
    firm: str = Field(default="Custom", max_length=64)
    phase: str = Field(default="Phase 1", max_length=40)
    plan: str = Field(default="Custom", max_length=80)
    confirm: bool = False


class BacktestRequest(BaseModel):
    pair: str = Field(min_length=3, max_length=24)
    timeframe: str = Field(min_length=2, max_length=4)
    bars: int = Field(default=500, ge=100, le=1000)


async def current_user(x_telegram_init_data: str | None = Header(default=None)) -> dict:
    user = verify_telegram_init_data(x_telegram_init_data or "")
    if not user:
        raise HTTPException(401, "Open this Mini App from the Telegram bot to continue.")
    settings = await db.get_settings()
    if settings["features"].get("maintenance") and not is_admin(user["id"]):
        raise HTTPException(503, "The bot is under maintenance. Try again later.")
    if await db.get_setting(f"user_status:{user['id']}", "active") == "banned":
        raise HTTPException(403, "This Telegram account has been blocked by the Admin.")
    await db.upsert_user(user["id"], user.get("username"), user.get("first_name", ""))
    return user


async def admin_user(user: dict = Depends(current_user)) -> dict:
    if not is_admin(user["id"]):
        raise HTTPException(403, "Admin access required.")
    return user


async def require_feature(name: str) -> dict:
    settings = await db.get_settings()
    if not settings["features"].get(name, False):
        raise HTTPException(403, f"{name.replace('_',' ').title()} is switched off by the Admin.")
    return settings


async def accessible_pairs(user: dict, settings: dict) -> list[str]:
    configured = list(settings["pairs"])
    prefs = await db.get_user_preferences(user["id"], configured)
    selected = set(prefs["active_pairs"])
    configured = [pair for pair in configured if pair in selected]
    if is_admin(user["id"]):
        return configured
    if await subscriptions.premium_active(user["id"]):
        premium_pairs = set(settings.get("premium_pairs", configured))
        return [pair for pair in configured if pair in selected and pair in premium_pairs]
    return configured[:int(settings.get("free_pairs_limit", 2))]


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "service": "HamzzyFX MT5", "mt5_terminal_connected": await asyncio.to_thread(_mt5_connected) if TRADING_MODE == "railway_only" else None, "mt5_bridge_configured": bool(VPS_URL) if TRADING_MODE == "railway_plus_vps" and not WORKER_QUEUE_ENABLED else False, "mt5_worker_configured": bool(WORKER_QUEUE_ENABLED), "mt5_worker_online": await db.worker_is_online() if WORKER_QUEUE_ENABLED else False, "metaapi": await metaapi_engine.status(), "trading_mode": TRADING_MODE, "trading_role": TRADING_ROLE}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)) -> dict:
    from .config import BOT_TOKEN
    import hashlib
    expected = hashlib.sha256((BOT_TOKEN + ":telegram-webhook").encode()).hexdigest()[:48]
    if not x_telegram_bot_api_secret_token or not __import__("hmac").compare_digest(x_telegram_bot_api_secret_token, expected):
        raise HTTPException(401, "Invalid Telegram webhook signature.")
    application = app.state.telegram_application
    if application is None:
        raise HTTPException(503, "Telegram bot is starting.")
    from telegram import Update
    payload = await request.json()
    update_id = int(payload.get("update_id", 0))
    if update_id <= 0:
        raise HTTPException(400, "Telegram update ID is missing.")
    if REDIS_URL:
        try:
            from redis.asyncio import Redis
            redis = Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)
            claimed = await redis.set(f"hamzzyfx:telegram:update:{update_id}", "1", nx=True, ex=86400)
            await redis.aclose()
            if not claimed:
                return {"ok": True, "duplicate": True}
        except Exception as exc:
            raise HTTPException(503, "Telegram webhook replay guard is unavailable.") from exc
    else:
        seen = getattr(app.state, "telegram_update_ids", set())
        if update_id in seen:
            return {"ok": True, "duplicate": True}
        seen.add(update_id)
        if len(seen) > 10000:
            seen.clear()
            seen.add(update_id)
        app.state.telegram_update_ids = seen
    await application.update_queue.put(Update.de_json(payload, application.bot))
    return {"ok": True}


@app.get("/api/me")
async def me(user: dict = Depends(current_user)) -> dict:
    row = await db.get_user(user["id"])
    settings = await db.get_settings()
    ai_cfg = await ai_engine.settings_for_ai()
    trial = await db.trial_status(user["id"])
    active_plan = row["plan"] if row and (row["plan"] == "Lifetime" or await subscriptions.premium_active(user["id"])) else "Free"
    workspace = await db.get_workspace(user["id"])
    user_mode = await db.selected_trading_mode(user["id"])
    return {"user": {"id": user["id"], "name": user.get("first_name", ""), "username": user.get("username"), "plan": active_plan, "premium_until": row["premium_until"] if row else None, "trial": trial, "is_admin": is_admin(user["id"]), "workspace_status": workspace.get("status") if workspace else "not_created", "selected_mode": user_mode.get("name", "SAFE")}, "features": settings["features"], "trial_settings": {"enabled": bool(settings.get("trial_enabled", True)), "days": int(settings.get("trial_days", 3))}, "ai": {"enabled": bool(ai_cfg["enabled"] and ai_cfg["api_key"]), "key_source": ai_cfg["key_source"]}}


@app.get("/api/public-settings")
async def public_settings(user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    return {"pairs": await accessible_pairs(user, settings), "timeframes": settings["timeframes"], "features": settings["features"], "score_threshold": settings["score_threshold"], "plans": settings["plans"], "payment_methods": settings["payment_methods"], "execution_mode": settings.get("execution_mode", "AUTO")}


@app.get("/api/user/preferences")
async def get_user_preferences(user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    prefs = await db.get_user_preferences(user["id"], settings["pairs"])
    premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
    if not premium:
        prefs["active_pairs"] = prefs["active_pairs"][:int(settings.get("free_pairs_limit", 2))]
    elif not await db.get_setting(f"user_preferences:{user['id']}", {}):
        prefs["active_pairs"] = [p for p in ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "GBPJPY", "EURJPY", "AUDUSD") if p in settings["pairs"]] or settings["pairs"]
    allowed_strategies = strategy_engine.STRATEGIES if is_admin(user["id"]) else {key: value for key, value in strategy_engine.STRATEGIES.items() if key in set(settings.get("premium_strategies", list(strategy_engine.STRATEGIES)))}
    record = await db.get_user(user["id"]) or {}
    return {**prefs, "available_pairs": settings["pairs"] if is_admin(user["id"]) else settings.get("premium_pairs", settings["pairs"]), "available_strategies": allowed_strategies, "premium": premium, "timezone": record.get("timezone", "Africa/Lagos"), "risk_profile": record.get("risk_profile", "SAFE")}


@app.get("/api/user/settings")
async def get_user_settings(user: dict = Depends(current_user)) -> dict:
    record = await db.get_user(user["id"]) or {}
    return {"timezone": record.get("timezone", "Africa/Lagos"), "risk_profile": record.get("risk_profile", "SAFE")}


@app.put("/api/user/settings")
async def save_user_settings(payload: dict, user: dict = Depends(current_user)) -> dict:
    values = {}
    if "timezone" in payload:
        values["timezone_name"] = str(payload["timezone"]).strip()
    if "risk_profile" in payload:
        values["risk_profile"] = str(payload["risk_profile"]).upper()
    try:
        record = await db.update_user_controls(user["id"], **values)
        await db.audit(user["id"], "user_settings_saved", {"timezone": record.get("timezone"), "risk_profile": record.get("risk_profile")})
        return {"saved": True, "timezone": record.get("timezone", "Africa/Lagos"), "risk_profile": record.get("risk_profile", "SAFE")}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/user/unlock-profit-lock")
async def unlock_user_profit_lock(payload: dict, user: dict = Depends(current_user)) -> dict:
    if payload.get("confirm") is not True:
        raise HTTPException(400, "Confirm YES to unlock this soft lock for today.")
    timezone_name = await db.get_user_timezone(user["id"])
    today = datetime.now(ZoneInfo(timezone_name)).date().isoformat()
    key = f"profit_lock_override:{user['id']}:{today}"
    await db.set_setting(key, True)
    await db.audit(user["id"], "daily_profit_lock_overridden", {"day": today, "timezone": timezone_name})
    return {"unlocked": True, "day": today, "timezone": timezone_name}


@app.put("/api/user/preferences")
async def save_user_preferences(payload: dict, user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    available = set(settings["pairs"] if is_admin(user["id"]) else settings.get("premium_pairs", settings["pairs"]))
    current = await db.get_user_preferences(user["id"], settings["pairs"])
    premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
    if not premium:
        raise HTTPException(403, "Free access is view-only. Pair and strategy settings are available with Premium.")
    active_pairs = payload.get("active_pairs", current["active_pairs"])
    favorites = payload.get("favorite_pairs", current["favorite_pairs"])
    if not isinstance(active_pairs, list) or any(str(p).upper() not in available for p in active_pairs):
        raise HTTPException(400, "Selected pairs must be in the Admin MT5 watchlist.")
    if not isinstance(favorites, list) or any(str(p).upper() not in available for p in favorites):
        raise HTTPException(400, "Favorite pairs must be in the Admin MT5 watchlist.")
    active_pairs = list(dict.fromkeys(str(p).upper() for p in active_pairs))
    if not premium and len(active_pairs) > int(settings.get("free_pairs_limit", 2)):
        raise HTTPException(403, f"Free users can enable up to {settings.get('free_pairs_limit', 2)} pairs.")
    next_prefs = {**current, "active_pairs": active_pairs, "favorite_pairs": list(dict.fromkeys(str(p).upper() for p in favorites))}
    if "experience_level" in payload:
        level = str(payload["experience_level"]).lower()
        if level not in {"beginner", "pro"}:
            raise HTTPException(400, "Experience level must be beginner or pro.")
        next_prefs["experience_level"] = level
    if "strategies" in payload:
        if not premium:
            raise HTTPException(403, "Strategy selection is a Premium feature.")
        strategies = payload["strategies"]
        if not isinstance(strategies, list) or any(s not in strategy_engine.STRATEGIES or (not is_admin(user["id"]) and s not in settings.get("premium_strategies", list(strategy_engine.STRATEGIES))) for s in strategies):
            raise HTTPException(400, "Select only strategies listed by HAMZZYFX BOT.")
        next_prefs["strategies"] = list(dict.fromkeys([*strategies, "ftmo_safe"]))
    await db.save_user_preferences(user["id"], next_prefs)
    await db.audit(user["id"], "user_preferences_saved", {"active_pairs": active_pairs, "strategies_changed": "strategies" in payload})
    allowed_strategies = strategy_engine.STRATEGIES if is_admin(user["id"]) else {key: value for key, value in strategy_engine.STRATEGIES.items() if key in set(settings.get("premium_strategies", list(strategy_engine.STRATEGIES)))}
    return {**next_prefs, "available_pairs": settings["pairs"] if is_admin(user["id"]) else settings.get("premium_pairs", settings["pairs"]), "available_strategies": allowed_strategies, "premium": premium}


@app.get("/api/dashboard")
async def dashboard(user: dict = Depends(current_user)) -> dict:
    result = await tracker_engine.dashboard(user["id"])
    settings = await db.get_settings()
    result["subscription_active"] = await subscriptions.premium_active(user["id"])
    result["user_mode"] = (await db.get_user(user["id"]) or {}).get("preferred_mode", "DEMO")
    result["news_filter_enabled"] = bool(settings.get("news_filter_enabled", False))
    result["news_filter_override"] = bool(await db.get_setting("news_filter_override", False))
    result["execution_mode"] = settings.get("execution_mode", "AUTO")
    return result


@app.get("/api/workspace")
async def workspace(user: dict = Depends(current_user)) -> dict:
    row = await db.get_workspace(user["id"])
    if await subscriptions.premium_active(user["id"]) and (not row or row.get("status") != "active"):
        row = await db.activate_workspace(user["id"])
    elif row and row.get("status") == "active" and not is_admin(user["id"]) and not await subscriptions.premium_active(user["id"]):
        await db.set_workspace_status(user["id"], "suspended")
        row = await db.get_workspace(user["id"])
    account = await db.get_user_broker_summary(user["id"])
    if row and row.get("status") == "active" and account:
        try:
            async with mt5_engine.account_session(user["id"]):
                live = await mt5_engine.get_account_info()
            await db.update_user_broker_snapshot(user["id"], live)
            account = await db.get_user_broker_summary(user["id"])
            account["connected"] = True
            account["session"] = live
        except RuntimeError as exc:
            account["connected"] = False
            account["error"] = str(exc)
    return {"workspace": row, "account": account, "modes": [m["name"] for m in await db.list_trading_modes() if m["active"]], "created_after_payment": bool(row and row.get("status") == "active")}


@app.post("/api/workspace/mt5")
async def connect_workspace_mt5(payload: dict, user: dict = Depends(current_user)) -> dict:
    workspace_row = await db.get_workspace(user["id"])
    if (not is_admin(user["id"]) and not await subscriptions.premium_active(user["id"])) or not workspace_row or workspace_row.get("status") != "active":
        raise HTTPException(403, "Your private workspace is created when a payment is verified. Complete payment first.")
    credentials = {"login": str(payload.get("login", "")).strip(), "password": str(payload.get("password", "")), "server": str(payload.get("server", "")).strip()}
    if not credentials["login"].isdigit() or not credentials["password"] or not credentials["server"]:
        raise HTTPException(400, "Enter your numeric MT5 login, password, and exact broker server.")
    try:
        account = await mt5_engine.test_user_connection(credentials)
        await db.save_user_broker_account(user["id"], credentials, account)
        await db.audit(user["id"], "workspace_mt5_connected", {"login_last4": credentials["login"][-4:], "server": credentials["server"][:80]})
        return {"saved": True, "login": account["login"], "server": account["server"], "currency": account["currency"], "balance": account["balance"], "equity": account["equity"]}
    except (RuntimeError, ValueError, aiosqlite.IntegrityError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/workspace/mt5")
async def disconnect_workspace_mt5(user: dict = Depends(current_user)) -> dict:
    open_rows = [t for t in await db.open_trades(user["id"]) if t["mode"] != "DEMO"]
    if open_rows:
        raise HTTPException(409, "Close or reconcile your open live trades before disconnecting this broker account.")
    deleted = await db.delete_user_broker_account(user["id"])
    await db.audit(user["id"], "workspace_mt5_disconnected", {})
    return {"deleted": deleted}


@app.get("/api/chart/{pair}")
async def chart(pair: str, timeframe: str = "15m", limit: int = 500, user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("chart")
    pair = pair.upper()
    if pair not in await accessible_pairs(user, settings):
        raise HTTPException(404, "Pair is not in the active Admin watchlist.")
    if timeframe not in settings["timeframes"]:
        raise HTTPException(400, "Timeframe is not enabled by the Admin.")
    try:
        async with mt5_engine.account_session(user["id"]):
            data = await mt5_engine.get_candles(pair, timeframe, limit, settings)
            quote = await mt5_engine.get_quote(pair, settings)
        latest = await db.recent_signals(100, pair)
        signal = next((item for item in latest if item["side"] in {"BUY", "SELL"}), None)
        premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
        if signal and not premium:
            try:
                created = datetime.fromisoformat(signal["created_at"].replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - created).total_seconds() < int(settings.get("free_signal_delay_minutes", 15)) * 60:
                    signal = None
            except (ValueError, TypeError, KeyError):
                signal = None
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        if signal and not ai_allowed:
            if signal["core_score"] < settings["score_threshold"]:
                signal = None
            else:
                signal["score"], signal["ai_score"] = signal["core_score"], 0
                signal["details"]["ai"] = {"status": "OFF (80% Score)", "score": 0, "out_of": 20}
        analysis = analysis_engine.analyze_timeframe(data)
        return {"pair": pair, "symbol": quote["symbol"], "timeframe": timeframe, "candles": data, "quote": quote, "signal": signal, "patterns": analysis}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/signals")
async def get_signals(limit: int = 50, pair: str | None = None, user: dict = Depends(current_user)) -> list[dict]:
    settings = await require_feature("signals")
    if pair:
        pair = pair.upper()
        if pair not in await accessible_pairs(user, settings):
            raise HTTPException(404, "Pair is not enabled by the Admin.")
    allowed = await accessible_pairs(user, settings)
    rows = await db.recent_signals(min(max(limit, 1), 100), pair)
    premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
    if not premium:
        cutoff = datetime.now(timezone.utc).timestamp() - int(settings.get("free_signal_delay_minutes", 15)) * 60
        delayed = []
        for row in rows:
            try:
                stamp = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if stamp.timestamp() <= cutoff:
                    delayed.append(row)
            except (ValueError, TypeError, KeyError):
                continue
        rows = delayed
    ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
    if ai_allowed:
        return rows
    rows = [row for row in rows if row["pair"] in allowed]
    for row in rows:
        row["side"] = row["side"] if row["core_score"] >= settings["score_threshold"] else "WAIT"
        row["score"], row["ai_score"] = row["core_score"], 0
        row["details"]["ai"] = {"status": "OFF (80% Score)", "score": 0, "out_of": 20}
    return rows


@app.post("/api/analyze/{pair}")
async def analyze(pair: str, user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("analysis")
    if pair.strip().upper() not in await accessible_pairs(user, settings):
        raise HTTPException(403, "Free plan pair limit reached. Admin can change it; Premium may unlock all configured pairs.")
    try:
        premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        prefs = await db.get_user_preferences(user["id"], settings["pairs"])
        async with mt5_engine.account_session(user["id"]):
            result = await signals.analyze_pair(pair, include_ai=ai_allowed, selected_strategies=prefs["strategies"] if premium else None)
        if not ai_allowed:
            result["score"] = result["core_score"]
        return result
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/live-quotes")
async def live_quotes(pairs: str = "", user: dict = Depends(current_user)) -> list[dict]:
    """Lightweight bid/ask feed for the home market-watch card (max 6 pairs)."""
    settings = await db.get_settings()
    requested = [p.strip().upper() for p in str(pairs).split(",") if p.strip()]
    pairs_list = requested or (await accessible_pairs(user, settings))[:4]
    pairs_list = pairs_list[:6]
    out = []
    for pair in pairs_list:
        try:
            q = await mt5_engine.get_quote(pair, settings)
            out.append({"pair": pair, "bid": q.get("bid"), "ask": q.get("ask"), "spread": round(float(q.get("ask", 0)) - float(q.get("bid", 0)), 5)})
        except (RuntimeError, ValueError):
            out.append({"pair": pair, "error": "n/a"})
    return out


@app.get("/api/trackers")
async def trackers(user: dict = Depends(current_user)) -> list[dict]:
    await require_feature("trackers")
    try:
        async with mt5_engine.account_session(user["id"]):
            rows = await tracker_engine.get_trackers()
        allowed = await accessible_pairs(user, await db.get_settings())
        return [row for row in rows if row["pair"] in allowed]
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/orderbook/{pair}")
async def orderbook(pair: str, user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("order_book")
    pair = pair.upper()
    if pair not in await accessible_pairs(user, settings):
        raise HTTPException(404, "Pair is not enabled by the Admin.")
    try:
        async with mt5_engine.account_session(user["id"]):
            quote, book = await asyncio.gather(mt5_engine.get_quote(pair, settings), mt5_engine.get_market_book(pair, settings))
        return {**book, "spread_points": quote["spread_points"], "bid": quote["bid"], "ask": quote["ask"], "time": quote["time"]}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/predict/{pair}")
async def predict(pair: str, timeframe: str = "1h", user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("analysis")
    pair = pair.upper()
    if pair not in await accessible_pairs(user, settings):
        raise HTTPException(404, "Pair is not enabled by the Admin.")
    if timeframe not in settings["timeframes"]:
        raise HTTPException(400, "Timeframe is not enabled by the Admin.")
    try:
        async with mt5_engine.account_session(user["id"]):
            candles = await mt5_engine.get_candles(pair, timeframe, 250, settings)
        return {"pair": pair, "timeframe": timeframe, **analysis_engine.predictive_trend(candles)}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/voice/query")
async def voice_query(payload: dict, user: dict = Depends(current_user)) -> dict:
    if not (await db.get_settings())["features"].get("voice", False):
        raise HTTPException(403, "Voice queries are switched off by the Admin.")
    text = str(payload.get("text", "")).strip().lower()
    if not text or len(text) > 500:
        raise HTTPException(400, "Speak or type a short question.")
    if any(word in text for word in ("profit", "p&l", "pnl", "loss", "equity", "balance")):
        rows = await db.user_trades(user["id"], limit=2000)
        today = datetime.now(timezone.utc).date().isoformat()
        day_rows = [row for row in rows if row["status"] == "CLOSED" and str(row.get("closed_at") or "").startswith(today)]
        pnl = sum(float(row["pnl"]) for row in day_rows)
        opened = sum(1 for row in rows if row["status"] == "OPEN")
        currency = "USD"
        try:
            credentials = await db.get_user_broker_credentials(user["id"])
            if credentials:
                async with mt5_engine.account_session(user["id"]):
                    currency = (await mt5_engine.get_account_info())["currency"]
        except RuntimeError:
            pass
        answer = f"Your recorded closed trade P/L today is {pnl:.2f} {currency}, across {len(day_rows)} closed trade(s). You have {opened} open recorded trade(s)."
        return {"answer": answer, "source": "SQLite user trade history", "pnl": round(pnl, 2), "closed_trades": len(day_rows), "open_trades": opened}
    # AI-powered answer with live account context (falls back to the built-in hint).
    try:
        summary = await demo_engine.demo_summary(user["id"])
        rows = await db.user_trades(user["id"], limit=500)
        today = datetime.now(timezone.utc).date().isoformat()
        day_rows = [row for row in rows if row["status"] == "CLOSED" and str(row.get("closed_at") or "").startswith(today)]
        context = (
            f"Live demo account: balance {float(summary.get('balance') or 0):.2f} {summary.get('currency') or 'USD'}, "
            f"equity {float(summary.get('equity') or 0):.2f}, open demo trades {summary.get('open_trades', 0)}. "
            f"Today: {len(day_rows)} closed recorded trade(s), P/L {sum(float(r['pnl']) for r in day_rows):.2f}."
        )
        ai_answer = await ai_engine.ask_teacher(
            f"You are the HamzzyFX trading assistant answering a spoken question. Reply in 2-3 short spoken sentences, plain English. "
            f"Account context: {context}. Question: {text}")
        if ai_answer:
            return {"answer": ai_answer, "source": "AI assistant", "ai": True}
    except Exception:
        log.warning("voice_query AI fallback failed")
    return {"answer": "I can answer recorded profit, loss, balance and equity questions right now. Ask: What is my profit today?", "source": "built-in voice query"}


@app.get("/api/voice/settings")
async def voice_settings(user: dict = Depends(current_user)) -> dict:
    available = bool((await db.get_settings()).get("features", {}).get("voice", True))
    enabled = await db.get_user_voice_enabled(user["id"])
    return {"available": available, "enabled": enabled and available}


@app.put("/api/voice/settings")
async def update_voice_settings(payload: dict, user: dict = Depends(current_user)) -> dict:
    enabled = bool(payload.get("enabled", False))
    available = bool((await db.get_settings()).get("features", {}).get("voice", True))
    if enabled and not available:
        raise HTTPException(403, "Voice notifications are disabled by the Admin.")
    await db.set_user_voice_enabled(user["id"], enabled)
    return {"available": available, "enabled": enabled}


@app.websocket("/ws/voice")
async def voice_websocket(websocket: WebSocket) -> None:
    init_data = websocket.query_params.get("initData", "")
    telegram_user = verify_telegram_init_data(init_data)
    if not telegram_user:
        await websocket.close(code=4401, reason="Open this Mini App from Telegram.")
        return
    user_id = int(telegram_user["id"])
    if not await voice.voice_is_enabled(user_id):
        await websocket.close(code=4403, reason="Enable voice notifications in Mini App Settings.")
        return
    await voice.connect(websocket, user_id)
    try:
        while True:
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=25)
            except asyncio.TimeoutError:
                await websocket.send_json({"type": "ping"})
    except WebSocketDisconnect:
        pass
    finally:
        await voice.disconnect(websocket, user_id)


@app.middleware("http")
async def no_cache_api(request: Request, call_next):
    response = await call_next(request)
    # /api and the mini-app shell: Telegram's webview caches aggressively, so the
    # HTML must never be cached either — otherwise users see an old version of the app.
    if request.url.path.startswith(("/api/", "/ws/")) or request.url.path in {"", "/", "/index.html", "/mini", "/mini2"}:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/api/trades")
async def trades(user: dict = Depends(current_user)) -> dict:
    try:
        await trade_engine.sync_user_trades(user["id"])
    except RuntimeError:
        pass
    rows = await db.user_trades(user["id"], limit=200)
    open_rows = [row for row in rows if row["status"] == "OPEN"]
    account_positions = []
    credentials = await db.get_user_broker_credentials(user["id"])
    if credentials or mt5_engine.metaapi_enabled():
        try:
            async with mt5_engine.account_session(user["id"]):
                live = await mt5_engine.get_positions()
            allowed = {str(row["ticket"]) for row in open_rows if row["mode"] != "DEMO"}
            account_positions = [p for p in live if str(p["ticket"]) in allowed]
        except RuntimeError:
            pass
    live_by_ticket = {str(p["ticket"]): {"price_current": p.get("price_current"), "profit": p.get("profit"), "sl": p.get("sl"), "tp": p.get("tp"), "volume": p.get("volume")} for p in account_positions}
    for row in rows:
        if row["status"] == "OPEN" and str(row["ticket"]) in live_by_ticket:
            row["live"] = live_by_ticket[str(row["ticket"])]
    return {"records": rows, "mt5_positions": account_positions}


@app.post("/api/trade")
async def take_trade(payload: TradeRequest, user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    if settings.get("execution_mode", "AUTO") == "SIGNAL":
        raise HTTPException(403, "Signal Mode is active. Use the manual BUY/SELL signal form.")
    try:
        return await trade_engine.open_trade(user["id"], payload.signal_id, payload.mode, settings, payload.risk_pct)
    except (RuntimeError, ValueError, PermissionError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/manual-trade")
async def manual_mt5_order(payload: ManualOrderRequest, user: dict = Depends(current_user)) -> dict:
    """Instant BUY/SELL executed as a REAL order on the connected MT5 account (demo terminal while MetaApi account is Demo)."""
    settings = await db.get_settings()
    user_row = await db.get_user(user["id"])
    plan = (user_row or {}).get("plan") or "Free"
    premium_until = (user_row or {}).get("premium_until")
    active_premium = plan in {"Lifetime", "Premium"} and (premium_until is None or str(premium_until) >= datetime.utcnow().strftime("%Y-%m-%d"))
    premium = active_premium or user["id"] in ADMIN_IDS
    if not premium:
        raise HTTPException(403, "Manual MT5 execution requires an active Premium plan or Admin access.")
    if await db.get_setting(f"user_status:{user['id']}", "active") != "active":
        raise HTTPException(403, "Trading access is paused or blocked by the Admin.")
    if not settings["features"].get("manual_trade", True):
        raise HTTPException(403, "Manual trade execution is currently switched off by the Admin.")
    if settings.get("execution_mode", "AUTO") == "SIGNAL":
        raise HTTPException(403, "Signal Mode is active. Use the Telegram bot chat to submit signals.")
    try:
        async with mt5_engine.account_session(user["id"]):
            spec = await mt5_engine.get_symbol_spec(payload.pair, settings)
            if payload.volume < spec["volume_min"] or payload.volume > spec["volume_max"]:
                raise ValueError(f"Lot must be between {spec['volume_min']} and {spec['volume_max']}.")
            result = await mt5_engine.place_order(payload.pair, payload.side, payload.volume, payload.sl or 0, payload.tp or 0, "MT5DEMO", settings)
        trade_id = await db.create_trade({
            "ticket": str(result["ticket"]), "user_id": user["id"], "mode": "REAL",
            "pair": payload.pair, "side": payload.side, "volume": result["volume"],
            "entry": result["entry"], "stop_loss": result["sl"], "take_profit": result["tp"],
            "meta": {"manual_mt5_order": True, "mt5_demo_terminal": True, "mt5_symbol": result["symbol"]},
        })
        from backend import telegram_notify
        await telegram_notify.notify_trade_opened(user["id"], {"mode": "MT5DEMO", "side": result["side"], "pair": payload.pair, "volume": result["volume"], "entry": result["entry"], "stop_loss": result["sl"], "take_profit": result["tp"], "ticket": result["ticket"]})
        if user["id"] in ADMIN_IDS:
            try:
                await copy_trader.mirror_trade({"pair": payload.pair, "side": payload.side, "volume": result["volume"], "entry": result["entry"], "stop_loss": result["sl"], "take_profit": result["tp"], "source_label": "Admin MT5 order"})
            except Exception as exc:
                log.warning("copy-trade mirror failed: %s", exc)
        return {"trade_id": trade_id, "ticket": result["ticket"], "symbol": result["symbol"], "side": result["side"], "volume": result["volume"], "entry": result["entry"], "sl": result["sl"], "tp": result["tp"]}
    except (RuntimeError, ValueError, PermissionError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"MT5 order failed: {exc}") from exc


@app.post("/api/admin/import-position")
async def import_position(payload: ManualOrderRequest, user: dict = Depends(current_user)) -> dict:
    """Admin: record an already-open MT5 position in the trade journal (finds it by symbol/side from the live terminal)."""
    if user["id"] not in ADMIN_IDS:
        raise HTTPException(403, "Admin only.")
    async with mt5_engine.account_session(user["id"]):
        positions = await mt5_engine.get_positions()
    settings = await db.get_settings()
    hit = None
    for p in positions:
        if str(p.get("symbol", "")).upper().startswith(payload.pair.upper()[:3]) is False:
            continue
        if str(p.get("type", "")).upper() == payload.side and abs(float(p.get("volume", 0)) - payload.volume) < 1e-9:
            hit = p
    if not hit:
        raise HTTPException(404, "No matching open position found on the MT5 terminal.")
    trade_id = await db.create_trade({
        "ticket": str(hit["ticket"]), "user_id": user["id"], "mode": "REAL", "pair": payload.pair,
        "side": payload.side, "volume": hit["volume"], "entry": hit["price_open"],
        "stop_loss": hit.get("sl") or 0, "take_profit": hit.get("tp") or 0,
        "meta": {"manual_mt5_order": True, "mt5_demo_terminal": True, "imported": True, "mt5_symbol": hit.get("symbol")},
    })
    return {"trade_id": trade_id, "ticket": hit["ticket"], "entry": hit["price_open"]}


@app.post("/api/manual-signal")
async def take_manual_signal(payload: ManualSignalRequest, user: dict = Depends(current_user)) -> dict:
    raise HTTPException(403, "Signal Mode requires account selection, per-account review, and final confirmation. Submit the signal in the Telegram bot chat with /execute or send BUY/SELL directly.")


@app.post("/api/trades/{trade_id}/celebration")
async def send_win_celebration(trade_id: int, payload: WinImageRequest, request: Request, user: dict = Depends(current_user)) -> dict:
    try:
        row = await trade_engine._get_owned_closed_trade(user["id"], trade_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if float(row["pnl"] or 0) <= 0:
        raise HTTPException(400, "Celebration is only available for a winning closed trade.")
    try:
        encoded = payload.image.split(",", 1)[-1]
        image = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(400, "Celebration image is invalid.") from exc
    if not image.startswith(b"\x89PNG\r\n\x1a\n") or len(image) > 4_000_000:
        raise HTTPException(400, "Celebration must be a PNG image under 4 MB.")
    application = request.app.state.telegram_application
    if application is None:
        raise HTTPException(503, "Telegram bot is not running; use Save to download the image.")
    caption = f"🏆 Winning trade · {row['pair']} {row['side']} · P/L {float(row['pnl']):.2f}"
    try:
        await application.bot.send_photo(chat_id=user["id"], photo=BytesIO(image), caption=caption)
    except Exception as exc:
        log.warning("Telegram win card send failed for trade %s: %s", trade_id, type(exc).__name__)
        raise HTTPException(502, "Telegram could not deliver the win image. You can still save it to your device.") from exc
    return {"sent": True}


@app.put("/api/user/mode")
async def user_mode(payload: dict, user: dict = Depends(current_user)) -> dict:
    try:
        mode = str(payload.get("mode", "")).upper()
        await db.set_user_mode(user["id"], mode)
        return {"saved": True, "mode": mode}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/user/modes")
async def user_modes(user: dict = Depends(current_user)) -> dict:
    return {"selected": (await db.selected_trading_mode(user["id"])).get("name", "SAFE"), "modes": [{"name": x["name"], "rules": x["rules"]} for x in await db.list_trading_modes() if x["active"]]}


@app.post("/api/bestpair")
async def bestpair(user: dict = Depends(current_user)) -> dict:
    await require_feature("analysis")
    try:
        settings = await db.get_settings()
        premium = is_admin(user["id"]) or await subscriptions.premium_active(user["id"])
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        async with mt5_engine.account_session(user["id"]):
            result = await signals.best_pair(await accessible_pairs(user, settings), include_ai=ai_allowed)
        if result and not ai_allowed:
            result["score"] = result["core_score"]
        return result or {"side": "WAIT", "reason": "No pair currently meets the active score threshold."}
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/backtest")
async def backtest(payload: BacktestRequest, user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("backtesting")
    if payload.pair.upper() not in await accessible_pairs(user, settings):
        raise HTTPException(403, "This pair is not available on your plan or Admin watchlist.")
    try:
        async with mt5_engine.account_session(user["id"]):
            return await backtest_engine.run_backtest(payload.pair, payload.timeframe, payload.bars, settings)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(502, str(exc)) from exc


@app.post("/api/trades/close-all")
async def close_all_trades(user: dict = Depends(current_user)) -> dict:
    """Immediately close every open non-DEMO position belonging to this user on the MT5 terminal."""
    settings = await db.get_settings()
    rows = [r for r in await db.open_trades(user["id"]) if r["mode"] != "DEMO"]
    if not rows:
        return {"closed": 0, "results": []}
    results = []
    async with mt5_engine.account_session(user["id"]):
        for row in rows:
            try:
                await trade_engine._manage_trade_scoped(user["id"], row["id"], "close", settings)
                results.append({"trade_id": row["id"], "ticket": row["ticket"], "closed": True})
            except (RuntimeError, ValueError) as exc:
                results.append({"trade_id": row["id"], "ticket": row["ticket"], "closed": False, "error": str(exc)[:200]})
    return {"closed": sum(1 for r in results if r["closed"]), "results": results}


@app.post("/api/trades/{trade_id}/{action}")
async def manage_trade(trade_id: int, action: str, user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    try:
        return await trade_engine.manage_trade(user["id"], trade_id, action, settings)
    except (RuntimeError, ValueError, PermissionError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/demo/start")
async def demo_start(user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("demo")
    return await demo_engine.start_demo(user["id"], settings)


@app.post("/api/trial/start")
async def trial_start(user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    if not settings.get("trial_enabled", True):
        raise HTTPException(403, "Free trials are currently disabled by the Admin.")
    if (await subscriptions.premium_active(user["id"])):
        raise HTTPException(400, "Your account already has Premium or active trial access.")
    try:
        trial = await db.start_trial(user["id"], int(settings.get("trial_days", 3)))
        return {"started": True, **trial, "demo_only": bool(settings.get("trial_demo_only", True))}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/prop/status")
async def prop_status(user: dict = Depends(current_user)) -> dict:
    if not (await db.get_settings())["features"].get("prop_mode"):
        raise HTTPException(403, "Prop mode is switched off by the Admin.")
    try:
        async with mt5_engine.account_session(user["id"]):
            result = await risk_manager.get_prop_status(user["id"])
        return result or {"configured": False}
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/prop/rule-templates")
async def prop_rule_templates(user: dict = Depends(current_user)) -> list[dict]:
    return await prop_rule_engine.list_rules()


@app.get("/api/admin/prop/rules")
async def admin_prop_rules(user: dict = Depends(admin_user)) -> list[dict]:
    return await prop_rule_engine.list_rules()


@app.put("/api/admin/prop/rules")
async def save_admin_prop_rule(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        await prop_rule_engine.save_rule(user["id"], str(payload.get("firm", "")), str(payload.get("plan", "")), str(payload.get("phase", "")), payload.get("rules", {}), str(payload.get("source_url", "")), bool(payload.get("verified", False)))
        return {"saved": True, "rules": await prop_rule_engine.list_rules()}
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/prop/rules")
async def prop_rules(payload: PropRequest, user: dict = Depends(current_user)) -> dict:
    if not (await db.get_settings())["features"].get("prop_mode", True):
        raise HTTPException(403, "Prop mode is switched off by the Admin.")
    if not payload.confirm:
        raise HTTPException(400, "Review the firm rule summary and confirm YES before starting this account profile.")
    try:
        async with mt5_engine.account_session(user["id"]):
            account = await mt5_engine.get_account_info()
            return await risk_manager.set_prop_rules(user["id"], float(account["balance"]), payload.daily_limit_pct, payload.max_drawdown_pct, payload.firm, payload.phase, payload.plan)
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/user/risk-goals")
async def save_user_risk_goals(payload: dict, user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    if not (is_admin(user["id"]) or await subscriptions.premium_active(user["id"])):
        raise HTTPException(403, "Personal loss and profit goals are available to Premium users.")
    try:
        daily = float(payload.get("daily_loss_pct"))
        maximum = float(payload.get("max_loss_pct"))
        profit = float(payload.get("profit_goal_pct"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Enter numeric daily loss, max loss, and profit goal percentages.") from exc
    admin_daily = float(settings.get("prop_daily_loss_limit_pct", 5))
    admin_max = float(settings.get("prop_max_loss_pct", 10))
    if not all(map(lambda x: 0.1 <= x <= 100, (daily, maximum, profit))):
        raise HTTPException(400, "Each goal must be between 0.1% and 100%.")
    if daily > admin_daily or maximum > admin_max:
        raise HTTPException(400, f"Your personal limits can be tighter than Admin's limits, but cannot exceed Admin caps ({admin_daily:g}% daily, {admin_max:g}% max loss).")
    goals = {"daily_loss_pct": daily, "max_loss_pct": maximum, "profit_goal_pct": profit}
    await db.set_setting(f"user_risk_goals:{user['id']}", goals)
    await db.audit(user["id"], "personal_risk_goals_saved", goals)
    return {"saved": True, **goals}


@app.get("/api/news")
async def news(user: dict = Depends(current_user)) -> list[dict]:
    if not (await db.get_settings())["features"].get("news"):
        raise HTTPException(403, "News is switched off by the Admin.")
    return await news_engine.get_events(48, ["USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD"])


@app.get("/api/news/articles")
async def news_articles(user: dict = Depends(current_user), refresh: bool = True) -> dict:
    settings = await db.get_settings()
    if not settings["features"].get("news", True):
        raise HTTPException(403, "News is switched off by the Admin.")
    status = await news_engine.refresh_finnhub_news() if refresh else {"enabled": bool(news_engine.finnhub_status()["configured"]), "error": ""}
    return {"articles": await db.list_news_articles(100), "provider": "Finnhub" if news_engine.finnhub_status()["configured"] else "Not configured", "last_error": status.get("error", ""), "warning": status.get("warning", "")}


@app.get("/api/news/status")
async def public_news_status(user: dict = Depends(current_user)) -> dict:
    cfg = await news_engine.admin_news_settings()
    return {"connected": cfg["primary_set"] and not bool(cfg["last_error"]), "provider": "Finnhub", "warning": cfg["last_error"]}


@app.get("/api/admin/news-settings")
async def admin_news_settings(user: dict = Depends(admin_user)) -> dict:
    return await news_engine.admin_news_settings()


@app.put("/api/admin/news-settings")
async def save_admin_news_settings(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        payload = {**payload, "actor_id": user["id"]}
        result = await news_engine.save_admin_news_settings(payload)
        if payload.get("finnhub_key") or payload.get("backup_key"):
            result["connection_test"] = await news_engine.test_news_connection()
        return result
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/news-settings/test")
async def test_admin_news_connection(user: dict = Depends(admin_user)) -> dict:
    return await news_engine.test_news_connection()


@app.get("/api/news/articles/{article_id}")
async def news_article_detail(article_id: str, user: dict = Depends(current_user)) -> dict:
    article = await db.get_news_article(article_id)
    if not article:
        raise HTTPException(404, "News article not found.")
    return article


@app.put("/api/admin/news-filter-control")
async def news_filter_control(payload: dict, user: dict = Depends(admin_user)) -> dict:
    if "enabled" in payload:
        settings = await db.get_settings()
        settings["news_filter_enabled"] = bool(payload["enabled"])
        await db.save_settings(settings)
        if settings["news_filter_enabled"]:
            await db.set_setting("news_filter_override", False)
        await db.audit(user["id"], "news_filter_toggled", {"enabled": settings["news_filter_enabled"]})
    if "override" in payload:
        await db.set_setting("news_filter_override", bool(payload["override"]))
        await db.audit(user["id"], "news_filter_override_toggled", {"override": bool(payload["override"])})
    settings = await db.get_settings()
    return {"enabled": bool(settings.get("news_filter_enabled", False)), "override": bool(await db.get_setting("news_filter_override", False))}


@app.get("/api/propfirms")
async def propfirms(user: dict = Depends(current_user)) -> list[dict]:
    if not (await db.get_settings())["features"].get("prop_watchdog"):
        raise HTTPException(403, "Prop Watchdog is switched off by the Admin.")
    return await prop_watchdog.list_firms()


@app.get("/api/propfirms/{firm}")
async def check_firm(firm: str, user: dict = Depends(current_user)) -> dict:
    try:
        return await prop_watchdog.assess_firm(firm)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@app.post("/api/ai/teacher")
async def teacher(payload: dict, user: dict = Depends(current_user)) -> dict:
    settings = await require_feature("ai_teacher")
    if not settings.get("ai_reply_targets", {}).get("school", True):
        raise HTTPException(403, "AI replies in School are switched off by the Admin.")
    question = str(payload.get("question", "")).strip()
    if not question or len(question) > 1500:
        raise HTTPException(400, "Enter a question up to 1,500 characters.")
    user_row = await db.get_user(user["id"])
    if not await subscriptions.premium_active(user["id"]):
        day = datetime.now(timezone.utc).date().isoformat()
        if not await db.consume_teacher_question(user["id"], int(settings["free_teacher_questions_per_day"]), day):
            raise HTTPException(429, f"Free users get {settings['free_teacher_questions_per_day']} teacher questions per day.")
    try:
        answer = await ai_engine.ask_teacher(question, "english")
        return {"answer": answer, "ai": True}
    except RuntimeError as exc:
        return {"answer": f"AI OFF: {exc}. I can still show the built-in lessons from the Learn page.", "ai": False}


@app.post("/api/subscribe")
async def subscribe(payload: dict, request: Request, user: dict = Depends(current_user)) -> dict:
    try:
        request_id = await subscriptions.request_plan(user["id"], str(payload.get("plan", "")), str(payload.get("method", "bank")))
        current_settings = await db.get_settings()
        instructions = current_settings["payment_instructions"]
        if payload.get("method") == "crypto" and current_settings.get("usdt_wallet_address"):
            instructions = f"{instructions}\nUSDT wallet address: {current_settings['usdt_wallet_address']}"
        result = {"request_id": request_id, "status": "PENDING", "instructions": instructions}
        if payload.get("method") == "stars":
            application = request.app.state.telegram_application
            if application is None:
                raise HTTPException(503, "Telegram payments are not ready yet.")
            plan = (await db.get_settings())["plans"][str(payload.get("plan"))]
            invoice = await application.bot.create_invoice_link(title=f"HamzzyFX {payload['plan']}", description=f"{payload['plan']} subscription", payload=str(request_id), provider_token="", currency="XTR", prices=[LabeledPrice(str(payload["plan"]), int(plan["stars_price"]))])
            result["invoice_url"] = invoice
        elif payload.get("method") == "stripe":
            plan = current_settings["plans"][str(payload.get("plan"))]
            try:
                checkout = await payment_engine.create_stripe_checkout(request_id, float(plan["price"]), str(plan["currency"]), str(payload["plan"]), f"{MINI_APP_URL}/?payment=success", f"{MINI_APP_URL}/?payment=cancelled")
            except Exception as exc:
                async with aiosqlite.connect(DB_PATH) as conn:
                    await conn.execute("UPDATE subscriptions SET status='FAILED' WHERE id=? AND status='PENDING'", (request_id,))
                    await conn.commit()
                raise HTTPException(400, f"Could not create Stripe checkout: {str(exc)[:180]}") from exc
            async with aiosqlite.connect(DB_PATH) as conn:
                await conn.execute("UPDATE subscriptions SET provider_ref=? WHERE id=?", (checkout["session_id"], request_id))
                await conn.commit()
            result.update(checkout)
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/subscriptions/{payment_id}/reference")
async def add_payment_reference(payment_id: int, payload: dict, user: dict = Depends(current_user)) -> dict:
    reference = str(payload.get("reference", "")).strip()
    if not reference or len(reference) > 300:
        raise HTTPException(400, "Enter a payment reference up to 300 characters.")
    async with aiosqlite.connect(DB_PATH) as conn:
        cur = await conn.execute("UPDATE subscriptions SET provider_ref=? WHERE id=? AND user_id=? AND status='PENDING' AND payment_method!='stars'", (reference, payment_id, user["id"]))
        await conn.commit()
        if cur.rowcount != 1:
            raise HTTPException(404, "Pending manual payment request not found.")
    await db.audit(user["id"], "payment_reference_added", {"payment_id": payment_id})
    return {"saved": True, "status": "PENDING_ADMIN_REVIEW"}


@app.post("/api/webhooks/stripe")
async def stripe_webhook(request: Request, stripe_signature: str | None = Header(default=None)) -> dict:
    body = await request.body()
    event = await payment_engine.verify_stripe_webhook(body, stripe_signature or "")
    if not event:
        raise HTTPException(401, "Stripe signature verification failed.")
    payment_id = int(event.get("payment_id") or 0)
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM subscriptions WHERE id=? AND payment_method='stripe'", (payment_id,)) as cur:
            row = await cur.fetchone()
    if not row:
        return {"received": True, "matched": False}
    if row["status"] == "APPROVED":
        return {"received": True, "matched": True, "status": "APPROVED"}
    valid = str(row["provider_ref"] or "") == event["session_id"] and abs(float(row["amount"]) - float(event["amount"])) < 0.011 and str(row["currency"]).upper() == event["currency"]
    if not valid:
        await db.audit(0, "payment_webhook_amount_mismatch", {"payment_id": payment_id, "provider": "stripe"})
        raise HTTPException(400, "Stripe amount, currency, or checkout ID does not match the pending order.")
    if event["paid"]:
        activated = await subscriptions.approve_payment(payment_id, 0, event["session_id"])
        await notify_payment_activation(activated)
        return {"received": True, "matched": True, "status": "APPROVED"}
    if event["event"] in {"checkout.session.expired", "checkout.session.async_payment_failed"}:
        async with aiosqlite.connect(DB_PATH) as conn:
            await conn.execute("UPDATE subscriptions SET status='FAILED' WHERE id=? AND status='PENDING'", (payment_id,))
            await conn.commit()
        return {"received": True, "matched": True, "status": "FAILED"}
    return {"received": True, "matched": True, "status": "PENDING"}


@app.post("/api/payments/stripe/verify")
async def verify_stripe_payment(payload: dict, user: dict = Depends(current_user)) -> dict:
    payment_id = int(payload.get("payment_id") or 0)
    session_id = str(payload.get("session_id") or "")[:180]
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT * FROM subscriptions WHERE id=? AND user_id=? AND payment_method='stripe'", (payment_id, user["id"])) as cur:
            row = await cur.fetchone()
    if not row or not session_id or str(row["provider_ref"] or "") != session_id:
        raise HTTPException(404, "Stripe checkout does not match your pending order.")
    if row["status"] == "APPROVED":
        return {"verified": True, "status": "APPROVED", "plan": row["plan"]}
    try:
        session = await payment_engine.verify_stripe_session(session_id)
    except Exception as exc:
        raise HTTPException(502, f"Stripe verification failed: {str(exc)[:160]}") from exc
    if session["payment_status"] != "paid" or session["payment_id"] != payment_id or abs(float(row["amount"]) - session["amount"]) >= 0.011 or str(row["currency"]).upper() != session["currency"]:
        raise HTTPException(400, "Stripe has not confirmed the expected payment amount and currency.")
    activated = await subscriptions.approve_payment(payment_id, 0, session_id)
    await notify_payment_activation(activated)
    return {"verified": True, "status": "APPROVED", "plan": activated["plan"]}


@app.get("/api/leaderboard")
async def leaderboard(user: dict = Depends(current_user)) -> list[dict]:
    if not (await db.get_settings())["features"].get("leaderboard"):
        raise HTTPException(403, "Leaderboard is switched off by the Admin.")
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT u.user_id,u.first_name,u.username,COUNT(t.id) AS trades,SUM(CASE WHEN t.pnl>0 THEN 1 ELSE 0 END) AS wins,COALESCE(SUM(t.pnl),0) AS pnl FROM users u JOIN trades t ON t.user_id=u.user_id WHERE t.status='CLOSED' AND t.mode!='DEMO' GROUP BY u.user_id ORDER BY pnl DESC LIMIT 10")
        rows = [dict(r) async for r in cur]
    for row in rows:
        row["win_rate"] = round(100 * row["wins"] / row["trades"], 1) if row["trades"] else 0
    return rows


@app.get("/api/journal")
async def journal(user: dict = Depends(current_user)) -> list[dict]:
    if not (await db.get_settings())["features"].get("journal"):
        raise HTTPException(403, "Trade Journal is switched off by the Admin.")
    return await journal_engine.get_reports(user["id"], 30)


@app.post("/api/journal/generate")
async def journal_generate(payload: dict, user: dict = Depends(current_user)) -> dict:
    if not (await db.get_settings())["features"].get("journal"):
        raise HTTPException(403, "Trade Journal is switched off by the Admin.")
    period = payload.get("period", "weekly")
    if period not in {"daily", "weekly"}:
        raise HTTPException(400, "Period must be daily or weekly.")
    return await journal_engine.build_journal(user["id"], period)


@app.get("/api/streak")
async def streak(user: dict = Depends(current_user)) -> dict:
    return await journal_engine.discipline_streak(user["id"])


@app.get("/api/admin/settings")
async def admin_settings(user: dict = Depends(admin_user)) -> dict:
    settings = await db.get_settings()
    ai_cfg = await ai_engine.settings_for_ai()
    settings["ai"] = {"base_url": ai_cfg["base_url"], "model": ai_cfg["model"], "enabled": ai_cfg["enabled"], "key_set": bool(ai_cfg["api_key"]), "key_source": ai_cfg["key_source"]}
    settings["admin_ids"] = sorted(ADMIN_IDS)
    settings["ai_last_test"] = await db.get_setting("ai_last_test", None)
    settings["mt5_terminal_connected"] = await _mt5_ready()
    mt5_credentials = await db.get_setting("mt5_credentials", {})
    settings["mt5_credentials"] = {"login": decrypt_secret(mt5_credentials.get("login", "")), "server": decrypt_secret(mt5_credentials.get("server", "")), "password_set": bool(mt5_credentials.get("password"))}
    return settings


@app.put("/api/admin/mt5-credentials")
async def save_mt5_credentials(payload: dict, user: dict = Depends(admin_user)) -> dict:
    if payload.get("clear_credentials"):
        await db.set_setting("mt5_credentials", {})
        await db.audit(user["id"], "mt5_credentials_cleared", {})
    else:
        stored = await db.get_setting("mt5_credentials", {})
        login = str(payload.get("login", "")).strip() or decrypt_secret(stored.get("login", ""))
        server = str(payload.get("server", "")).strip() or decrypt_secret(stored.get("server", ""))
        password = str(payload.get("password", "")) or decrypt_secret(stored.get("password", ""))
        if not login.isdigit() or not server or not password:
            raise HTTPException(400, "Enter the numeric MT5 login, broker server, and password before saving.")
        await db.set_setting("mt5_credentials", {"login": encrypt_secret(login), "server": encrypt_secret(server), "password": encrypt_secret(password)})
        await db.audit(user["id"], "mt5_credentials_saved", {"login_last4": login[-4:], "server": server[:80]})
    try:
        connection = await mt5_engine.reconnect()
        return {"saved": True, **connection}
    except (RuntimeError, ValueError) as exc:
        return {"saved": True, "connected": False, "message": str(exc)[:220]}


def _mt5_connected() -> bool:
    try:
        mt5 = mt5_engine._library()
        return bool(mt5.terminal_info() and mt5.terminal_info().connected)
    except Exception:
        return False


async def _mt5_ready() -> bool:
    if WORKER_QUEUE_ENABLED:
        return await db.worker_is_online()
    if TRADING_MODE == "railway_plus_vps" and TRADING_ROLE != "bridge":
        try:
            await mt5_engine.get_account_info()
            return True
        except (RuntimeError, ValueError):
            return False
    return await asyncio.to_thread(_mt5_connected)


@app.put("/api/admin/settings")
async def save_admin_settings(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        settings = await admin.update_settings(payload, user["id"])
        return {"saved": True, "settings": settings}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/admin/ai")
async def save_ai(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        return await ai_engine.set_admin_ai(str(payload.get("base_url", "")), str(payload.get("model", "")), payload.get("api_key"), bool(payload.get("enabled", True)), bool(payload.get("clear_key", False)))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/ai/test")
async def test_ai(user: dict = Depends(admin_user)) -> dict:
    try:
        return await ai_engine.test_connection()
    except RuntimeError as exc:
        await db.set_setting("ai_last_test", {"status": "failed", "error": str(exc)[:250]})
        raise HTTPException(502, str(exc)) from exc


@app.get("/api/admin/ai/providers")
async def ai_providers(user: dict = Depends(admin_user)) -> dict:
    return await ai_engine.list_providers()


@app.post("/api/admin/ai/providers")
async def save_ai_provider(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        result = await ai_engine.save_provider(payload)
        await db.audit(user["id"], "ai_provider_saved", {"active_id": result["active_id"]})
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/ai/providers/{provider_id}/activate")
async def activate_ai_provider(provider_id: str, user: dict = Depends(admin_user)) -> dict:
    try:
        result = await ai_engine.activate_provider(provider_id)
        await db.audit(user["id"], "ai_provider_activated", {"provider_id": provider_id})
        return result
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/admin/auto-trade")
async def get_auto_trade(user: dict = Depends(admin_user)) -> dict:
    return await auto_trader.get_config()


@app.post("/api/admin/auto-trade")
async def set_auto_trade(payload: dict, user: dict = Depends(admin_user)) -> dict:
    result = await auto_trader.set_config(payload)
    await db.audit(user["id"], "ai_auto_trade_config", {"enabled": result["enabled"]})
    return result


@app.post("/api/admin/auto-trade/run")
async def run_auto_trade(user: dict = Depends(admin_user)) -> dict:
    try:
        return await auto_trader.run_cycle()
    except Exception as exc:
        raise HTTPException(502, str(exc)[:300])


@app.get("/api/admin/auto-trade/run")
async def run_auto_trade_alias(user: dict = Depends(admin_user)) -> dict:
    return await run_auto_trade(user)


@app.get("/api/ai-vs-manual")
async def ai_vs_manual_stats(user: dict = Depends(current_user)) -> dict:
    return await auto_trader.ai_vs_manual(days=7)


@app.get("/api/copy-trading")
async def copy_trading_status(user: dict = Depends(current_user)) -> dict:
    cfg = await copy_trader.get_config()
    return {**cfg, "following": await copy_trader.is_following(user["id"])}


@app.post("/api/copy-trading")
async def copy_trading_follow(payload: dict, user: dict = Depends(current_user)) -> dict:
    try:
        result = await copy_trader.follow(user["id"], bool(payload.get("follow")))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    await db.audit(user["id"], "copy_trading_follow", {"following": result["following"]})
    return result


@app.get("/api/admin/copy-trading")
async def admin_copy_trading(user: dict = Depends(admin_user)) -> dict:
    return await copy_trader.get_config()


@app.post("/api/admin/copy-trading")
async def admin_copy_trading_set(payload: dict, user: dict = Depends(admin_user)) -> dict:
    result = await copy_trader.admin_set_enabled(bool(payload.get("enabled")))
    await db.audit(user["id"], "copy_trading_toggled", {"enabled": result["enabled"]})
    return result


@app.post("/api/admin/auto-trade/manage")
async def manage_auto_trades(user: dict = Depends(admin_user)) -> dict:
    return await auto_trader.manage_ai_trades()


@app.post("/api/voice/trade")
async def voice_trade(payload: dict, user: dict = Depends(current_user)) -> dict:
    """Voice trading: 'close all', 'close eurusd', 'close losing', 'buy gold 0.02', 'status'."""
    text = str(payload.get("text", "")).lower().strip()
    if not text:
        raise HTTPException(400, "Say or type a command.")
    settings = await db.get_settings()
    open_rows = await db.open_trades(user["id"])
    open_rows = [r for r in open_rows if r.get("mode") == "DEMO" or str(r.get("ticket") or "").isdigit()]

    def _match_pair(row: dict) -> bool:
        return str(row.get("pair", "")).lower() in text or str(row.get("pair", "")).lower().replace("usd", "") in text

    if text.startswith("status"):
        if not open_rows:
            return {"answer": "You have no open trades."}
        lines = [f"{r['mode']} {r['side']} {r['pair']} · {r['volume']} lot" for r in open_rows[:10]]
        return {"answer": "Open trades:\n" + "\n".join(lines)}

    if text.startswith("close"):
        targets = []
        if "all" in text:
            targets = open_rows
        elif "losing" in text:
            targets = [r for r in open_rows if float(r.get("live", {}).get("profit") or 0) < 0] if any(isinstance(r.get("live"), dict) for r in open_rows) else open_rows
        elif "profit" in text or "winning" in text:
            targets = [r for r in open_rows if float(r.get("live", {}).get("profit") or 0) > 0] if any(isinstance(r.get("live"), dict) for r in open_rows) else []
        else:
            targets = [r for r in open_rows if _match_pair(r)]
        if not targets:
            return {"answer": "No matching open trades to close."}
        closed, failed = 0, []
        for row in targets:
            try:
                await trade_engine.manage_trade(user["id"], row["id"], "close", settings)
                closed += 1
            except (PermissionError, ValueError, RuntimeError) as exc:
                failed.append(f"{row.get('pair')}: {safe_error(exc)}")
        answer = f"Closed {closed} trade(s)."
        if failed:
            answer += "\nFailed: " + "; ".join(failed[:3])
        await db.audit(user["id"], "voice_close", {"closed": closed, "text": text[:80]})
        return {"answer": answer}

    if text.startswith(("buy", "sell")):
        side = "BUY" if text.startswith("buy") else "SELL"
        pair = None
        for candidate in settings["pairs"]:
            token = candidate.lower()
            if token in text or (token.endswith("usd") and token[:-3] in text):
                pair = candidate
                break
        if not pair:
            return {"answer": "Which pair? Say the pair name, e.g. 'buy gold 0.01'."}
        import re as _re
        lot_match = _re.search(r"(\d+(?:\.\d+)?)\s*(?:lot|lots)?$", text)
        volume = float(lot_match.group(1)) if lot_match else 0.01
        volume = max(0.01, min(volume, 10.0))
        quote = await mt5_engine.get_quote(pair, settings)
        spec = await mt5_engine.get_symbol_spec(pair, settings)
        point = float(spec["point"]) * (10 if int(spec["digits"]) in {3, 5} else 1)
        entry = quote["ask"] if side == "BUY" else quote["bid"]
        sl = entry - 20 * point if side == "BUY" else entry + 20 * point
        tp = entry + 40 * point if side == "BUY" else entry - 40 * point
        signal = {"id": None, "pair": pair, "side": side, "entry": round(entry, int(spec["digits"])), "stop_loss": round(sl, int(spec["digits"])), "take_profit": round(tp, int(spec["digits"])), "score": 100, "core_score": 100, "timeframe": "VOICE", "details": {"voice_trade": True}}
        result = await demo_engine.open_demo_trade(user["id"], signal, settings, lot_override=volume)
        await telegram_notify.notify_trade_opened(user["id"], {"trade_id": result["trade_id"], "ticket": result["ticket"], "pair": pair, "side": side, "volume": volume, "mode": "DEMO"})
        await db.audit(user["id"], "voice_trade_open", {"pair": pair, "side": side, "volume": volume})
        return {"answer": f"Opened DEMO {side} {pair} · {volume} lot. Track it in the Trade tab."}

    return {"answer": "Try: 'buy gold 0.01', 'sell eurusd', 'close all', 'close eurusd', or 'status'."}


@app.post("/api/hooks/tradingview")
async def tradingview_hook(request: Request) -> dict:
    """TradingView alert webhook → opens a DEMO trade on the admin account. Secret required."""
    secret = (request.query_params.get("secret") or "").strip()
    expected = await db.get_setting("tradingview_hook_secret", "")
    if not expected or not secret or secret != expected:
        raise HTTPException(403, "Invalid webhook secret.")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body.")
    pair = str(payload.get("pair", "")).upper()
    side = str(payload.get("side", "")).upper()
    if side not in {"BUY", "SELL"} or not pair:
        raise HTTPException(400, "Body must include pair and side (BUY/SELL).")
    settings = await db.get_settings()
    if pair not in settings["pairs"]:
        raise HTTPException(400, f"{pair} is not an enabled pair.")
    volume = max(0.01, min(float(payload.get("volume") or 0.01), 10.0))
    quote = await mt5_engine.get_quote(pair, settings)
    spec = await mt5_engine.get_symbol_spec(pair, settings)
    point = float(spec["point"]) * (10 if int(spec["digits"]) in {3, 5} else 1)
    entry = quote["ask"] if side == "BUY" else quote["bid"]
    sl_pips = float(payload.get("sl_pips") or 20)
    tp_pips = float(payload.get("tp_pips") or 40)
    sl = entry - sl_pips * point if side == "BUY" else entry + sl_pips * point
    tp = entry + tp_pips * point if side == "BUY" else entry - tp_pips * point
    admin_id = next(iter(ADMIN_IDS))
    signal = {"id": None, "pair": pair, "side": side, "entry": round(entry, int(spec["digits"])), "stop_loss": round(sl, int(spec["digits"])), "take_profit": round(tp, int(spec["digits"])), "score": 100, "core_score": 100, "timeframe": "TV-WEBHOOK", "details": {"tradingview": True}}
    result = await demo_engine.open_demo_trade(admin_id, signal, settings, lot_override=volume)
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("UPDATE trades SET meta=? WHERE id=?", (json.dumps({"risk_cash": result.get("risk_cash"), "tradingview": True}), result["trade_id"]))
        await conn.commit()
    await telegram_notify.notify_trade_opened(admin_id, {"trade_id": result["trade_id"], "ticket": result["ticket"], "pair": pair, "side": side, "volume": volume, "mode": "DEMO"})
    await copy_trader.mirror_trade({"pair": pair, "side": side, "volume": volume, "entry": signal["entry"], "stop_loss": signal["stop_loss"], "take_profit": signal["take_profit"], "source_label": "TradingView"})
    return {"ok": True, "trade_id": result["trade_id"], "ticket": result["ticket"]}


@app.get("/api/admin/tradingview-hook")
async def tradingview_hook_info(user: dict = Depends(admin_user)) -> dict:
    secret = await db.get_setting("tradingview_hook_secret", "")
    if not secret:
        import secrets as _secrets
        secret = _secrets.token_urlsafe(24)
        await db.set_setting("tradingview_hook_secret", secret)
    return {"url": f"https://hamzzyfx-app-production.up.railway.app/api/hooks/tradingview?secret={secret}"}


@app.get("/api/admin/users")
async def admin_users(user: dict = Depends(admin_user)) -> list[dict]:
    rows = await db.list_users()
    for row in rows:
        row["status"] = await db.get_setting(f"user_status:{row['user_id']}", "active")
    return rows


@app.get("/api/admin/trades")
async def admin_trades(user: dict = Depends(admin_user)) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT t.*,u.username,u.first_name FROM trades t LEFT JOIN users u ON u.user_id=t.user_id ORDER BY t.id DESC LIMIT 500") as cur:
            rows = [dict(row) async for row in cur]
    live_by_user = {}
    user_ids = {int(row["user_id"]) for row in rows if row["status"] == "OPEN" and row["mode"] != "DEMO"}
    for owner_id in user_ids:
        try:
            async with mt5_engine.account_session(owner_id):
                live_by_user[owner_id] = {str(position["ticket"]): position for position in await mt5_engine.get_positions()}
        except RuntimeError:
            live_by_user[owner_id] = {}
    for row in rows:
        row["realized_pnl"] = float(row["pnl"] or 0)
        position = live_by_user.get(int(row["user_id"]), {}).get(str(row.get("ticket"))) if row["status"] == "OPEN" and row["mode"] != "DEMO" else None
        row["floating_pnl"] = round(float(position["profit"] + position.get("swap", 0)), 2) if position else 0.0
    return rows


@app.put("/api/admin/users/{user_id}/plan")
async def set_user_plan(user_id: int, payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        await subscriptions.set_plan(user_id, str(payload.get("plan", "Free")), user["id"])
        return {"saved": True, "user_id": user_id, "plan": payload.get("plan", "Free")}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/admin/users/{user_id}/settings")
async def admin_user_settings(user_id: int, payload: dict, user: dict = Depends(admin_user)) -> dict:
    values = {}
    if "timezone" in payload:
        values["timezone_name"] = str(payload["timezone"]).strip()
    if "risk_profile" in payload:
        values["risk_profile"] = str(payload["risk_profile"]).upper()
    try:
        record = await db.update_user_controls(user_id, **values)
        if not record:
            raise HTTPException(404, "User not found.")
        await db.audit(user["id"], "admin_user_settings_saved", {"user_id": user_id, "timezone": record.get("timezone"), "risk_profile": record.get("risk_profile")})
        return {"saved": True, "timezone": record.get("timezone"), "risk_profile": record.get("risk_profile")}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/admin/users/{user_id}/status")
async def set_user_status(user_id: int, payload: dict, user: dict = Depends(admin_user)) -> dict:
    status = str(payload.get("status", "")).lower()
    if status not in {"active", "paused", "banned"}:
        raise HTTPException(400, "Status must be active, paused, or banned.")
    if not await db.get_user(user_id):
        raise HTTPException(404, "Telegram user not found.")
    await db.set_setting(f"user_status:{user_id}", status)
    await db.audit(user["id"], "user_status_changed", {"user_id": user_id, "status": status})
    return {"saved": True, "user_id": user_id, "status": status}


@app.get("/api/admin/payments")
async def admin_payments(user: dict = Depends(admin_user)) -> list[dict]:
    return await subscriptions.pending_payments()


@app.get("/api/admin/payments/providers")
async def payment_provider_status(user: dict = Depends(admin_user)) -> dict:
    return await payment_engine.public_provider_status()


@app.get("/api/admin/modes")
async def admin_modes(user: dict = Depends(admin_user)) -> list[dict]:
    return await db.list_trading_modes()


@app.post("/api/admin/modes")
async def create_mode(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        mode_id = await db.save_trading_mode(str(payload.get("name", "")), dict(payload.get("rules") or {}), actor=user["id"])
        await db.audit(user["id"], "trading_mode_created", {"mode_id": mode_id, "name": str(payload.get("name", ""))[:40]})
        return {"saved": True, "mode_id": mode_id}
    except (ValueError, aiosqlite.IntegrityError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/admin/modes/{mode_id}")
async def update_mode(mode_id: int, payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        await db.save_trading_mode(str(payload.get("name", "")), dict(payload.get("rules") or {}), mode_id=mode_id, actor=user["id"])
        await db.audit(user["id"], "trading_mode_updated", {"mode_id": mode_id, "name": str(payload.get("name", ""))[:40]})
        return {"saved": True, "mode_id": mode_id}
    except (ValueError, aiosqlite.IntegrityError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/admin/modes/{mode_id}")
async def remove_mode(mode_id: int, user: dict = Depends(admin_user)) -> dict:
    try:
        await db.delete_trading_mode(mode_id)
        await db.audit(user["id"], "trading_mode_deleted", {"mode_id": mode_id})
        return {"deleted": True}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.put("/api/admin/payments/providers")
async def save_payment_providers(payload: dict, user: dict = Depends(admin_user)) -> dict:
    result = await payment_engine.save_provider_keys(payload)
    await db.audit(user["id"], "payment_provider_keys_saved", {"configured": result})
    return result


@app.post("/api/admin/payments/{payment_id}/approve")
async def approve_payment(payment_id: int, payload: dict | None = None, user: dict = Depends(admin_user)) -> dict:
    try:
        activated = await subscriptions.approve_payment(payment_id, user["id"], (payload or {}).get("provider_ref", ""))
        await notify_payment_activation(activated)
        return activated
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/news")
async def admin_news(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        event_id = await news_engine.add_event(user["id"], str(payload["title"]), str(payload["currency"]), str(payload["impact"]), str(payload["event_at"]), "admin", str(payload.get("actual", "")), str(payload.get("forecast", "")))
        return {"id": event_id, "saved": True}
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.put("/api/admin/prop-firm")
async def admin_firm(payload: dict, user: dict = Depends(admin_user)) -> dict:
    try:
        await prop_watchdog.set_firm_status(user["id"], str(payload["firm"]), str(payload["status"]), str(payload.get("notes", "")), str(payload.get("source_url", "")))
        await db.audit(user["id"], "prop_firm_status_updated", {"firm": payload.get("firm"), "status": payload.get("status")})
        return {"saved": True}
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/backup")
async def backup(user: dict = Depends(admin_user)) -> dict:
    return {"backup_file": await asyncio.to_thread(admin.create_backup)}


@app.post("/api/admin/broadcast")
async def broadcast(payload: dict, request: Request, user: dict = Depends(admin_user)) -> dict:
    if not (await db.get_settings())["features"].get("broadcasts"):
        raise HTTPException(403, "Broadcasts are switched off by the Admin.")
    text = str(payload.get("text", "")).strip()
    if not text or len(text) > 3500:
        raise HTTPException(400, "Broadcast text must be 1–3,500 characters.")
    application = request.app.state.telegram_application
    if application is None:
        raise HTTPException(503, "Telegram bot is not running.")
    users = await db.list_users(10000)
    sent, failed = 0, 0
    for target in users:
        try:
            await voice.notify_user(application.bot, target["user_id"], text, category="admin_broadcast")
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.04)
    await db.audit(user["id"], "broadcast_sent", {"sent": sent, "failed": failed})
    return {"sent": sent, "failed": failed}


@app.get("/api/admin/overview")
async def admin_overview(user: dict = Depends(admin_user)) -> dict:
    return await admin.get_overview()


@app.post("/api/admin/close-all")
async def admin_close_all(user: dict = Depends(admin_user)) -> dict:
    try:
        result = await trade_engine.close_all_positions(user["id"])
        for trader in await db.list_users(10000):
            await trade_engine.sync_user_trades(trader["user_id"])
        return result
    except (RuntimeError, ValueError, PermissionError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/emergency-stop")
async def admin_emergency_stop(user: dict = Depends(admin_user)) -> dict:
    settings = await db.get_settings()
    settings["live_trading_enabled"] = False
    settings["auto_trade_enabled"] = False
    settings["auto_trade_modes_session"] = []
    await db.save_settings(settings)
    await db.set_setting("bot_paused", True)
    result = await trade_engine.close_all_positions(user["id"])
    for trader in await db.list_users(10000):
        await trade_engine.sync_user_trades(trader["user_id"])
    await db.audit(user["id"], "emergency_stop", result)
    return {"stopped": True, **result}


@app.get("/api/admin/audit")
async def admin_audit(user: dict = Depends(admin_user)) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")
        return [dict(row) async for row in cur]


@app.get("/api/subscribe/plans")
async def subscription_plans(user: dict = Depends(current_user)) -> dict:
    settings = await db.get_settings()
    methods = dict(settings["payment_methods"])
    if not settings["features"].get("subscriptions", True):
        methods = {key: False for key in methods}
    else:
        methods["telegram_stars"] = methods.get("telegram_stars", False) and settings["features"].get("telegram_stars", True)
        for key in ("bank_transfer", "crypto"):
            methods[key] = methods.get(key, False) and settings["features"].get("manual_payments", True)
    providers = await payment_engine.public_provider_status()
    methods["stripe"] = methods.get("stripe", False) and providers.get("stripe_secret", False) and providers.get("stripe_webhook_secret", False)
    return {"plans": settings["plans"], "payment_methods": methods, "instructions": settings["payment_instructions"], "usdt_wallet_address": settings.get("usdt_wallet_address", ""), "plan": (await db.get_user(user["id"]) or {}).get("plan", "Free")}


@app.on_event("startup")
async def on_startup() -> None:
    await db.init_db()


@app.get("/", include_in_schema=False)
async def home() -> FileResponse:
    return FileResponse(ROOT / "mini_app" / "index.html")


@app.post("/api/client-log")
async def client_log(request: Request) -> dict:
    """Diagnostics: the mini app reports JS errors/boot progress here (no auth; message only, no initData)."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    log.warning("CLIENT: %s", str(payload.get("msg") or payload)[:400])
    return {"ok": True}


@app.get("/api/build")
async def build_id() -> dict:
    """Mini app self-healing: the page compares this against its localStorage build and reloads itself when stale."""
    return {"build": _mini_build()}


def _mini_build() -> str:
    try:
        return str(int((ROOT / "mini_app" / "index.html").stat().st_mtime))
    except OSError:
        return "0"


@app.get("/mini")
@app.get("/mini/")
@app.get("/mini2")
async def mini_app_fresh():
    """Fresh copy of the mini app under a new path — Telegram's webview caches the old URL forever."""
    return FileResponse(ROOT / "mini_app" / "index.html")

app.mount("/", StaticFiles(directory=ROOT / "mini_app", html=True), name="mini_app")
