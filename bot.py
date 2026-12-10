from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, time as local_time, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, PreCheckoutQueryHandler, filters
import uvicorn

from backend import admin, ai_engine, db, demo_engine, journal_engine, mt5_engine, news_engine, prop_rules, prop_watchdog, risk_manager, signals, subscriptions, trade_engine, tracker_engine
from backend import manual_signal_flow, voice
from backend.leadership import execution_leadership
from backend.app import app as api_app
from backend.config import ADMIN_IDS, BOT_TOKEN, MINI_APP_URL, TIMEZONE, TRADING_MODE, TRADING_ROLE, WEBHOOK_URL, WORKER_QUEUE_ENABLED
from backend.security import is_admin, safe_error

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("hamzzyfx.bot")

COMMANDS = [
    ("start", "Open HamzzyFX"), ("menu", "Show bot commands"), ("trading", "Choose Demo, Prop or Real mode"),
    ("trial", "Start your one-time Demo-only trial"),
    ("signals", "Recent MT5 signals"), ("signal", "Analyze one pair"), ("execute", "Submit BUY/SELL signal (Signal Mode)"), ("pair", "Set your active pair"),
    ("timeframe", "Choose chart timeframe"), ("status", "MT5 and bot status"), ("help", "Help and safety"),
    ("demo", "Start or check Demo"), ("setprop", "Set Prop loss limits"), ("propstatus", "Check Prop health"),
    ("propfirms", "Prop firm status"), ("checkfirm", "Check one prop firm"), ("news", "Upcoming economic events"),
    ("newsfilter", "Choose currencies for news alerts"), ("learn", "Open trading lessons"), ("teacher", "Ask the AI Teacher"),
    ("quiz", "Test your trading knowledge"), ("bestpair", "Scan for the cleanest setup"), ("risk", "Calculate trade risk and size"),
    ("premium", "Plans and paid features"), ("subscribe", "Request a subscription"), ("mypremium", "Check your plan"),
    ("leaderboard", "Verified trade leaderboard"), ("journal", "Your trade journal"), ("weeklyreport", "Weekly performance report"),
    ("streak", "Check discipline streak"), ("support", "Ask support"),
    ("voice", "Turn voice alerts on/off or test them"),
    ("payout", "Where to withdraw broker profit"), ("positions", "Your open trades"), ("aitest", "Test AI connection (Admin)"),
    ("admin", "Open the Admin Panel"), ("pause", "Pause scans (Admin)"), ("resume", "Resume scans (Admin)"),
    ("enabletrading", "Enable live orders (Admin)"), ("autotrade", "Select Auto Mode accounts (Admin)"), ("disabletrading", "Emergency stop (Admin)"),
]


def mini_url(path: str = "") -> str | None:
    if not MINI_APP_URL:
        return None
    base = MINI_APP_URL if MINI_APP_URL.endswith("/") else MINI_APP_URL + "/"
    url = base + path.lstrip("/")
    return url if urlparse(url).scheme == "https" else None


def mini_keyboard(path: str = "") -> InlineKeyboardMarkup | None:
    url = mini_url(path)
    return InlineKeyboardMarkup([[InlineKeyboardButton("📊 Open Mini App", web_app=WebAppInfo(url=url))]]) if url else None


def user_name(update: Update) -> str:
    return update.effective_user.first_name or "Trader"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await db.upsert_user(user.id, user.username, user.first_name or "")
    welcome = (
        f"⚡ Welcome to HamzzyFX, {user_name(update)}.\n\n"
        "Start with Demo if you want to learn the controls. Demo trades are simulated.\n"
        "Signals use your configured MT5 terminal data. Real/Prop orders use MT5 only when the Admin grants access and enables live trading.\n\n"
        "No account registration or bot password is needed. Your Telegram ID is your bot profile."
    )
    keyboard = mini_keyboard()
    if keyboard:
        await update.effective_message.reply_text(welcome, reply_markup=keyboard)
    else:
        await update.effective_message.reply_text(welcome + "\n\nAdmin must set the HTTPS Mini App URL before the in-chat button can open.")
    settings = await db.get_settings()
    trial = await db.trial_status(user.id)
    if settings.get("trial_enabled", True) and not trial["used"] and not await subscriptions.premium_active(user.id):
        await update.effective_message.reply_text(f"You can start your one-time {settings.get('trial_days', 3)}-day Demo-only trial.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Start free Demo trial", callback_data="trial:start")]]))


async def trial_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    settings = await db.get_settings()
    if not settings.get("trial_enabled", True):
        await update.effective_message.reply_text("Free trials are currently disabled by the Admin.")
        return
    try:
        trial = await db.start_trial(user_id, int(settings.get("trial_days", 3)))
        await update.effective_message.reply_text(f"Your one-time {trial['trial_days']}-day trial has started. It is Demo-only; it cannot place live or Prop orders. Trial expires {trial['trial_until']}.")
    except ValueError as exc:
        await update.effective_message.reply_text(str(exc))


async def trial_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()
    await trial_command(update, context)


async def open_mini(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = mini_keyboard()
    if not keyboard:
        await update.effective_message.reply_text("Mini App URL is not set. Admin: set MINI_APP_URL to the HTTPS tunnel or production address.")
        return
    await update.effective_message.reply_text("Open your dashboard inside Telegram:", reply_markup=keyboard)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("This command is for the Admin only.")
        return
    keyboard = mini_keyboard("?page=admin")
    if keyboard:
        await update.effective_message.reply_text("Admin Panel: edit feature switches, subscriptions, risk, Prop rules, AI, data feeds, and user access.", reply_markup=keyboard)
    else:
        await update.effective_message.reply_text("Set MINI_APP_URL (HTTPS) in .env to open the in-Telegram Admin Panel.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = [f"/{name} — {description}" for name, description in COMMANDS]
    await update.effective_message.reply_text("HamzzyFX uses MT5 only.\n\n" + "\n".join(lines) + "\n\nTrading can lose money. A score is not a promise of profit.")


def format_signal(signal: dict) -> str:
    details = signal.get("details", {})
    ai = details.get("ai", {})
    reasons = details.get("reasons", [])
    direction = signal["side"]
    symbol = "🟢" if direction == "BUY" else "🔴" if direction == "SELL" else "⚪"
    parts = [
        f"{symbol} {direction} · {signal['pair']} · {signal['timeframe']}",
        f"Final Score {signal['score']}/100 · CORE {signal['core_score']}/80 · AI {ai.get('status', 'OFF (80% Score)')} +{signal.get('ai_score', 0)}/20",
        f"Entry {signal['entry']:.5f}" if signal.get("entry") is not None else "Entry —",
        f"SL {signal['stop_loss']:.5f} · TP {signal['take_profit']:.5f} · R:R {signal.get('risk_reward') or '—'}" if signal.get("stop_loss") is not None else "SL/TP —",
        f"Reason: {'; '.join(reasons[:4])}" if reasons else details.get("wait_reason", "No confirmed setup."),
    ]
    if details.get("pin_hitted"):
        parts.append("📌 PIN HITTED · rejection confirmed")
    if details.get("news_warning"):
        parts.append(f"⚠️ {details['news_warning']} · {details.get('news_event', {}).get('title', '')}")
    return "\n".join(parts)


def trade_keyboard(signal_id: int, side: str) -> InlineKeyboardMarkup | None:
    if side not in {"BUY", "SELL"}:
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Demo trade", callback_data=f"trade:{signal_id}:DEMO"),
        InlineKeyboardButton("Prop trade", callback_data=f"trade:{signal_id}:PROP"),
        InlineKeyboardButton("Real trade", callback_data=f"trade:{signal_id}:REAL"),
    ]])


async def send_analysis(update: Update, pair: str) -> dict | None:
    settings = await db.get_settings()
    if not settings["features"].get("analysis", True):
        await update.effective_message.reply_text("The Analyzing Engine is switched off by Admin.")
        return None
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    if not premium and pair not in settings["pairs"][:int(settings["free_pairs_limit"])]:
        await update.effective_message.reply_text("Free plan pair limit reached. Use /premium to see plans.")
        return None
    try:
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        signal = await signals.analyze_pair(pair, include_ai=ai_allowed)
        if not ai_allowed:
            signal["score"] = signal["core_score"]
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"MT5 analysis unavailable: {exc}")
        return None
    text = format_signal(signal)
    keyboard = trade_keyboard(signal["id"], signal["side"]) if settings.get("execution_mode", "AUTO") == "AUTO" else None
    await update.effective_message.reply_text(text, reply_markup=keyboard)
    if signal["details"].get("pin_hitted"):
        for admin_id in ADMIN_IDS:
            if admin_id != update.effective_user.id:
                try:
                    await context_send(update.get_bot(), admin_id, f"📌 PIN HITTED · {pair} · {signal['side']}")
                except Exception:
                    pass
    return signal


async def context_send(bot, chat_id: int, text: str) -> None:
    await bot.send_message(chat_id, text)


async def signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    args = context.args
    pair = args[0].upper() if args else (await db.get_user(update.effective_user.id) or {}).get("preferred_pair", settings["pairs"][0])
    await send_analysis(update, pair)


def signal_flow_keyboard(flow: dict) -> InlineKeyboardMarkup:
    rows = []
    if flow["stage"] == "accounts":
        selected = set(flow.get("selected_modes", ["DEMO"]))
        rows += [[InlineKeyboardButton(("✅ " if mode in selected else "⬜ ") + label, callback_data=f"flow:toggle:{mode}") for mode, label in (("DEMO", "DEMO"), ("PROP", "PROP FIRM"), ("REAL", "REAL"))]]
        rows += [[InlineKeyboardButton("ALL ACCOUNTS", callback_data="flow:all"), InlineKeyboardButton("Continue", callback_data="flow:continue")]]
    elif flow["stage"] == "news":
        rows += [[InlineKeyboardButton("Yes, run this signal", callback_data="flow:news_yes"), InlineKeyboardButton("No", callback_data="flow:news_no")]]
    elif flow["stage"] == "real_unlock":
        rows += [[InlineKeyboardButton("Unlock and Continue Trading", callback_data="flow:unlock"), InlineKeyboardButton("Keep Locked Until Tomorrow", callback_data="flow:keep_locked")]]
    elif flow["stage"] == "real_unlock_confirm":
        rows += [[InlineKeyboardButton("Yes, unlock REAL today", callback_data="flow:unlock_yes"), InlineKeyboardButton("No", callback_data="flow:unlock_no")]]
    elif flow["stage"] == "review":
        eligible = False
        for mode in flow.get("selected_modes", []):
            item = flow.get("account_settings", {}).get(mode, {})
            if not item.get("blocked"):
                eligible = True
                rows.append([InlineKeyboardButton(f"Edit {mode} settings", callback_data=f"flow:edit:{mode}")])
        if eligible:
            rows += [[InlineKeyboardButton("Continue to Final Confirmation", callback_data="flow:ready")]]
    elif flow["stage"] == "confirm":
        rows += [[InlineKeyboardButton("Yes — Place Selected Trades", callback_data="flow:confirm_yes"), InlineKeyboardButton("No", callback_data="flow:confirm_no")]]
    elif flow["stage"] == "edit":
        mode = flow["edit_mode"]
        rows += [[InlineKeyboardButton(name, callback_data=f"flow:field:{mode}:{field}") for name, field in (("Risk %", "risk"), ("Lot Size", "lot"))]]
        rows += [[InlineKeyboardButton(name, callback_data=f"flow:field:{mode}:{field}") for name, field in (("SL", "sl"), ("TP", "tp"))]]
    rows += [[InlineKeyboardButton("Back", callback_data="flow:back"), InlineKeyboardButton("Cancel Signal", callback_data="flow:cancel")]]
    return InlineKeyboardMarkup(rows)


def signal_review_text(flow: dict) -> str:
    lines = [f"Review signal: {flow['side']} {flow['pair']} · Entry {flow['entry']}"]
    for mode in flow.get("selected_modes", []):
        item = flow.get("account_settings", {}).get(mode, {})
        lines.append(f"\n{mode} · Risk {item.get('risk_pct', 0):.2f}% · Lot {item.get('lot', 0)} · SL {item.get('stop_loss', flow['stop_loss'])} · TP {item.get('take_profit', flow['take_profit'])}")
        if item.get("warning"):
            lines.append(f"⚠️ {item['warning']}")
        if item.get("blocked"):
            lines.append(f"⛔ Not eligible: {item['blocked']}")
    if flow.get("blocked"):
        lines.append("\n" + "\n".join("⛔ " + x for x in flow["blocked"]))
    lines.append("\nEach edit applies to this signal only. Confirm Yes places orders only on eligible selected accounts.")
    return "".join(lines)


def signal_confirmation_text(flow: dict) -> str:
    labels = {"DEMO": "DEMO", "PROP": "PROP FIRM", "REAL": "REAL"}
    accounts = [f"{labels[mode]} (Risk {flow['account_settings'][mode]['risk_pct']:.2f}%, Lot {flow['account_settings'][mode]['lot']})" for mode in flow.get("selected_modes", []) if not flow["account_settings"][mode].get("blocked")]
    if not accounts:
        return signal_review_text(flow) + "\n\nNo selected account is currently eligible."
    run = " and ".join(accounts)
    return f"Run {flow['side']} {flow['pair']} on {run}?\n\nEntry {flow['entry']} · Review the Risk, Lot, SL, and TP for every account before selecting Yes. No places nothing."


async def complete_manual_flow(user_id: int, flow: dict) -> str:
    flow["stage"] = "executing"
    await manual_signal_flow.save_flow(user_id, flow)
    await manual_signal_flow.clear_flow(user_id)
    settings = await db.get_settings()
    results = await manual_signal_flow.execute_flow(user_id, flow, settings)
    lines = [f"Signal result: {flow['side']} {flow['pair']} · Entry {flow['entry']}"]
    lines.extend(f"✅ {r['mode']} placed · Lot {r['lot']} · Ticket {r['ticket']}" if r["ok"] else f"⛔ {r['mode']} not placed: {r['reason']}" for r in results)
    return "\n".join(lines)


async def begin_signal_flow(update: Update, text: str) -> None:
    user_id = update.effective_user.id
    settings = await db.get_settings()
    if settings.get("execution_mode", "AUTO") != "SIGNAL":
        await update.effective_message.reply_text("Signal Mode is off. Ask Admin to switch it on before submitting a manual signal.")
        return
    try:
        signal = manual_signal_flow.parse_signal(text)
        if signal["pair"] not in settings["pairs"]:
            raise ValueError("That pair is not on the Admin MT5 watchlist.")
        flow = {**signal, "stage": "accounts", "selected_modes": ["DEMO"], "account_settings": {}, "news_approved": False, "real_daily_unlock_pending": False}
        await manual_signal_flow.save_flow(user_id, flow)
        await update.effective_message.reply_text(f"Signal received: {flow['side']} {flow['pair']} · Entry {flow['entry']} · SL {flow['stop_loss']} · TP {flow['take_profit']}\n\nWhich account(s) do you want to run this signal on? Select one or more. Default is DEMO only.", reply_markup=signal_flow_keyboard(flow))
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Signal not started: {exc}\nUse: BUY XAUUSD 2650 SL 2640 TP 2670")


async def execute_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await begin_signal_flow(update, " ".join(context.args))


async def signal_flow_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    uid = query.from_user.id
    flow = await manual_signal_flow.get_flow(uid)
    if not flow:
        await query.edit_message_text("This signal flow expired. Send the signal again to start over.")
        return
    data = query.data.split(":")
    action = data[1]
    try:
        if action == "cancel":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "back":
            stage = flow["stage"]
            if stage == "accounts":
                await query.edit_message_text("You are at account selection. Choose an account or cancel this signal.", reply_markup=signal_flow_keyboard(flow))
                return
            if stage == "edit":
                flow["stage"] = "review"
            elif stage == "input":
                flow["stage"] = "edit"
            elif stage == "confirm":
                flow["stage"] = "review"
            elif stage == "real_unlock_confirm":
                flow["stage"] = "real_unlock"
            elif stage == "review":
                flow["stage"] = "accounts"
            elif stage in {"news", "real_unlock"}:
                flow["stage"] = "accounts"
            await manual_signal_flow.save_flow(uid, flow)
            text = signal_review_text(flow) if flow["stage"] == "review" else "Which account(s) do you want to run this signal on? Default is DEMO only."
            await query.edit_message_text(text, reply_markup=signal_flow_keyboard(flow))
            return
        if action == "toggle":
            mode = data[2]
            selected = flow.setdefault("selected_modes", ["DEMO"])
            if mode in selected:
                selected.remove(mode)
            else:
                selected.append(mode)
            if not selected:
                selected.append("DEMO")
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text("Which account(s) do you want to run this signal on? Select one or more. Default is DEMO only.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "all":
            flow["selected_modes"] = list(manual_signal_flow.MODES)
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text("ALL ACCOUNTS selected. You can toggle any account off before continuing.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "continue":
            if not flow.get("selected_modes"):
                flow["selected_modes"] = ["DEMO"]
            settings = await db.get_settings()
            flow = await manual_signal_flow.prepare_flow(uid, flow, settings)
            await manual_signal_flow.save_flow(uid, flow)
            if flow["stage"] == "news":
                news = flow["news"]
                if news.get("source") == "calendar-status":
                    prompt = "⚠️ Finnhub economic calendar is unavailable. News Filter is ON, so the signal is paused. Do you want to override and run this signal? Yes / No"
                else:
                    when = f"in {news['minutes']} mins" if news["minutes"] >= 0 else f"{abs(news['minutes'])} mins ago"
                    prompt = f"⚠️ News is near {when}: {news['title']}. Do you still want to run this signal? Yes / No"
                await query.edit_message_text(prompt, reply_markup=signal_flow_keyboard(flow))
            elif flow.get("real_daily_unlock_pending"):
                flow["stage"] = "real_unlock"
                await manual_signal_flow.save_flow(uid, flow)
                await query.edit_message_text("Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?", reply_markup=signal_flow_keyboard(flow))
            else:
                await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "news_yes":
            flow["news_approved"] = True
            flow["stage"] = "real_unlock" if flow.get("real_daily_unlock_pending") else "review"
            await manual_signal_flow.save_flow(uid, flow)
            if flow["stage"] == "real_unlock":
                await query.edit_message_text("Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?", reply_markup=signal_flow_keyboard(flow))
            else:
                await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "news_no":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "unlock":
            flow["stage"] = "real_unlock_confirm"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text("Are you sure you want to continue trading on REAL after reaching Daily Loss Limit? Yes / No", reply_markup=signal_flow_keyboard(flow))
            return
        if action in {"keep_locked", "unlock_no"}:
            item = flow.get("account_settings", {}).get("REAL", {})
            item["blocked"] = "Real daily-loss protection remains locked until tomorrow."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "unlock_yes":
            day = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
            await db.set_setting(f"real_daily_unlock:{uid}:{day}", True)
            item = flow.get("account_settings", {}).get("REAL", {})
            if item.get("blocked") == "REAL_DAILY_UNLOCK_REQUIRED":
                item["blocked"] = ""
                item["warning"] = "Daily loss cap was passed. You confirmed REAL trading unlock for today."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "edit":
            mode = data[2]
            flow["edit_mode"] = mode
            flow["stage"] = "edit"
            item = flow["account_settings"][mode]
            text = f"Edit {mode} for this signal only.\nRisk {item['risk_pct']:.2f}% · Lot {item['lot']} · SL {item['stop_loss']} · TP {item['take_profit']}\nChoose one value to edit."
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(text, reply_markup=signal_flow_keyboard(flow))
            return
        if action == "field":
            mode, field = data[2], data[3]
            flow.update({"stage": "input", "edit_mode": mode, "edit_field": field})
            labels = {"risk": "Risk percent", "lot": "Lot size", "sl": "Stop Loss price", "tp": "Take Profit price"}
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(f"Send the new {labels[field]} for {mode}. This change is temporary for this signal. Use Back or Cancel anytime.", reply_markup=signal_flow_keyboard(flow))
            return
        if action == "ready":
            flow["stage"] = "confirm"
            await manual_signal_flow.save_flow(uid, flow)
            await query.edit_message_text(signal_confirmation_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if action == "confirm_no":
            await manual_signal_flow.clear_flow(uid)
            await query.edit_message_text("Signal Cancelled. No trade was placed.")
            return
        if action == "confirm_yes":
            if flow.get("stage") != "confirm":
                raise ValueError("Review the accounts and settings before final confirmation.")
            await query.edit_message_text(await complete_manual_flow(uid, flow))
            return
    except (RuntimeError, ValueError, PermissionError, KeyError) as exc:
        flow["stage"] = "review"
        await manual_signal_flow.save_flow(uid, flow)
        await query.edit_message_text(f"Cannot continue: {exc}\nNo unconfirmed order was placed.", reply_markup=signal_flow_keyboard(flow))


async def signal_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    text = update.effective_message.text.strip()
    flow = await manual_signal_flow.get_flow(uid)
    command = text.upper().lstrip("/").split()[0] if text else ""
    if command == "CANCEL" and flow:
        await manual_signal_flow.clear_flow(uid)
        await update.effective_message.reply_text("Signal Cancelled. No trade was placed. Return to the main menu with /menu.")
        return
    if command == "BACK" and flow:
        stage = flow.get("stage")
        flow["stage"] = {"edit": "review", "input": "edit", "confirm": "review", "real_unlock_confirm": "real_unlock"}.get(stage, "accounts")
        await manual_signal_flow.save_flow(uid, flow)
        text = signal_review_text(flow) if flow["stage"] == "review" else "Back to account selection. Choose one or more accounts or cancel this signal."
        await update.effective_message.reply_text(text, reply_markup=signal_flow_keyboard(flow))
        return
    if flow and command in {"YES", "NO"}:
        yes = command == "YES"
        stage = flow.get("stage")
        if stage == "news":
            if not yes:
                await manual_signal_flow.clear_flow(uid)
                await update.effective_message.reply_text("Signal Cancelled. No trade was placed.")
                return
            flow["news_approved"] = True
            flow["stage"] = "real_unlock" if flow.get("real_daily_unlock_pending") else "review"
            await manual_signal_flow.save_flow(uid, flow)
            prompt = "Trading Locked - Real Account Protection. Daily Loss Limit Reached. Unlock REAL for today or keep it locked until tomorrow?" if flow["stage"] == "real_unlock" else signal_review_text(flow)
            await update.effective_message.reply_text(prompt, reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "real_unlock":
            if yes:
                flow["stage"] = "real_unlock_confirm"
                await manual_signal_flow.save_flow(uid, flow)
                await update.effective_message.reply_text("Are you sure you want to continue trading on REAL after reaching Daily Loss Limit? Yes / No", reply_markup=signal_flow_keyboard(flow))
            else:
                flow["account_settings"].get("REAL", {})["blocked"] = "Real daily-loss protection remains locked until tomorrow."
                flow["stage"] = "review"
                await manual_signal_flow.save_flow(uid, flow)
                await update.effective_message.reply_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "real_unlock_confirm":
            item = flow["account_settings"].get("REAL", {})
            if yes:
                day = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                await db.set_setting(f"real_daily_unlock:{uid}:{day}", True)
                if item.get("blocked") == "REAL_DAILY_UNLOCK_REQUIRED":
                    item["blocked"] = ""
                    item["warning"] = "Daily loss cap was passed. You confirmed REAL trading unlock for today."
            else:
                item["blocked"] = "Real daily-loss protection remains locked until tomorrow."
            flow["stage"] = "review"
            await manual_signal_flow.save_flow(uid, flow)
            await update.effective_message.reply_text(signal_review_text(flow), reply_markup=signal_flow_keyboard(flow))
            return
        if stage == "confirm":
            if yes:
                await update.effective_message.reply_text(await complete_manual_flow(uid, flow))
            else:
                await manual_signal_flow.clear_flow(uid)
                await update.effective_message.reply_text("Signal Cancelled. No trade was placed.")
            return
    if flow and flow.get("stage") == "input":
        try:
            value = float(text)
            await manual_signal_flow.set_edit_value(uid, flow, flow["edit_mode"], flow["edit_field"], value, await db.get_settings())
            flow = await manual_signal_flow.get_flow(uid)
            flow["stage"] = "edit"
            await manual_signal_flow.save_flow(uid, flow)
            item = flow["account_settings"][flow["edit_mode"]]
            await update.effective_message.reply_text(f"{flow['edit_mode']} updated for this signal only. Risk {item['risk_pct']:.2f}% · Lot {item['lot']} · SL {item['stop_loss']} · TP {item['take_profit']}\nChoose another value or go Back to review.", reply_markup=signal_flow_keyboard(flow))
        except (RuntimeError, ValueError, PermissionError, KeyError) as exc:
            await update.effective_message.reply_text(f"Value not accepted: {exc}\nTry again, or use Back / Cancel Signal.", reply_markup=signal_flow_keyboard(flow))
        return
    if re.match(r"^(?:/execute\s+)?(?:BUY|SELL)\s", text, flags=re.I):
        await begin_manual_signal(update, text)
        return
    await ai_chat_message(update, context)


async def cancel_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await manual_signal_flow.clear_flow(update.effective_user.id)
    await update.effective_message.reply_text("Signal Cancelled. No trade was placed. Return to the main menu with /menu.")


async def back_signal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    flow = await manual_signal_flow.get_flow(uid)
    if not flow:
        await update.effective_message.reply_text("There is no pending signal to go back to.")
        return
    flow["stage"] = "review" if flow.get("stage") in {"edit", "input", "real_unlock_confirm"} else "accounts"
    await manual_signal_flow.save_flow(uid, flow)
    text = signal_review_text(flow) if flow["stage"] == "review" else "Back to account selection. Choose one or more accounts or cancel this signal."
    await update.effective_message.reply_text(text, reply_markup=signal_flow_keyboard(flow))


async def pair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not context.args:
        await update.effective_message.reply_text("Your active MT5 pairs: " + ", ".join(settings["pairs"]))
        return
    pair = context.args[0].upper()
    if pair not in settings["pairs"]:
        await update.effective_message.reply_text("That pair is not on the current Admin watchlist.")
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        await conn.execute("UPDATE users SET preferred_pair=? WHERE user_id=?", (pair, update.effective_user.id))
        await conn.commit()
    await update.effective_message.reply_text(f"Your pair is now {pair}.")


async def timeframe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not context.args:
        await update.effective_message.reply_text("Enabled timeframes: " + ", ".join(settings["timeframes"]))
        return
    tf = context.args[0].lower()
    if tf not in settings["timeframes"]:
        await update.effective_message.reply_text("That timeframe is not enabled by the Admin.")
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        await conn.execute("UPDATE users SET timeframe=? WHERE user_id=?", (tf, update.effective_user.id))
        await conn.commit()
    await update.effective_message.reply_text(f"Your timeframe is now {tf}.")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    try:
        broker = await db.get_user_broker_summary(update.effective_user.id)
        if not broker:
            state = "Your private MT5 workspace is not connected yet. Open Workspace in the Mini App to connect your account."
        else:
            async with mt5_engine.account_session(update.effective_user.id):
                account = await mt5_engine.get_account_info()
            state = f"Your MT5 workspace connected · {account['server']} · login {str(account['login'])[-4:]} · balance {account['balance']:.2f} {account['currency']} · equity {account['equity']:.2f}"
    except RuntimeError as exc:
        state = f"MT5 disconnected: {exc}"
    ai_cfg = await ai_engine.settings_for_ai()
    await update.effective_message.reply_text(f"{state}\nAI: {'ON' if ai_cfg['enabled'] and ai_cfg['api_key'] else 'OFF (80% Score)'}\nLive trading: {'Admin enabled' if settings.get('live_trading_enabled') else 'OFF'}\nAuto-trade: {'ON' if settings.get('auto_trade_enabled') else 'OFF'}\nPairs: {len(settings['pairs'])} · Timeframes: {', '.join(settings['timeframes'])}")


async def signals_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("signals", True):
        await update.effective_message.reply_text("Signals are switched off by Admin.")
        return
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
    rows = await db.recent_signals(40)
    if not premium:
        allowed = settings["pairs"][:int(settings["free_pairs_limit"])]
        rows = [r for r in rows if r["pair"] in allowed][:12]
        if not ai_allowed:
            for row in rows:
                row["side"] = row["side"] if row["core_score"] >= settings["score_threshold"] else "WAIT"
                row["score"] = row["core_score"]
    if not rows:
        await update.effective_message.reply_text("No signal history yet. Use /signal EURUSD to analyze MT5 data.")
        return
    await update.effective_message.reply_text("Recent MT5 results (latest first):\n\n" + "\n\n".join(f"#{r['id']} {r['side']} {r['pair']} {r['timeframe']} · {r['score']}/100 (CORE {r['core_score']}/80)" for r in rows))


async def callback_trade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        _, signal_id, mode = query.data.split(":")
        settings = await db.get_settings()
        result = await trade_engine.open_trade(query.from_user.id, int(signal_id), mode, settings)
        await query.message.reply_text(f"{mode} order opened · {result.get('symbol','DEMO')} · {result['volume']} lot · entry {result.get('entry','simulated')} · ticket {result.get('ticket', result.get('trade_id'))}")
    except (ValueError, RuntimeError, PermissionError) as exc:
        await query.message.reply_text(f"Trade not placed: {exc}")


async def demo_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("demo", True):
        await update.effective_message.reply_text("Demo mode is switched off by Admin.")
        return
    if context.args and context.args[0].lower() == "reset" and is_admin(update.effective_user.id):
        result = await demo_engine.start_demo(update.effective_user.id, settings, reset=True)
    elif not (await demo_engine.demo_summary(update.effective_user.id))["started"]:
        result = await demo_engine.start_demo(update.effective_user.id, settings)
    else:
        result = await demo_engine.update_demo_equity(update.effective_user.id, settings)
    await update.effective_message.reply_text(f"DEMO MODE · fake balance {result['balance']:.2f} · equity {result['equity']:.2f}\nOpen demo trades {result.get('open_trades', 0)} · Demo days {result.get('days', 0)}\nNo order was sent to your MT5 account.")


async def trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔵 Demo", callback_data="mode:DEMO"),
        InlineKeyboardButton("🟡 Prop", callback_data="mode:PROP"),
        InlineKeyboardButton("🟢 Real", callback_data="mode:REAL"),
    ]])
    await update.effective_message.reply_text("Choose the side you want the bot to use for your next trade action. Each trade record keeps its mode label.", reply_markup=keyboard)


async def callback_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    mode = q.data.split(":")[1]
    await db.set_user_mode(q.from_user.id, mode)
    await q.edit_message_text(f"Your selected mode is {mode}. A live trade still needs Admin access, an active plan, and all risk checks.")


async def setprop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    allowed = is_admin(update.effective_user.id) or update.effective_user.id in {int(x) for x in settings.get("trade_access_user_ids", [])}
    if not allowed:
        await update.effective_message.reply_text("Prop risk uses the MT5 account connected by the Admin. Ask Admin to grant this Telegram ID trading access first.")
        return
    values = re.findall(r"\d+(?:\.\d+)?", " ".join(context.args))
    if len(values) >= 3:
        size, daily, maximum = map(float, values[:3])
        if size <= 0 or not (0 < daily <= 100 and 0 < maximum <= 100):
            await update.effective_message.reply_text("Custom account size and both loss limits must be positive.")
            return
        context.user_data["custom_prop_pending"] = {"size": size, "daily": daily, "maximum": maximum}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("YES · Save Custom Rules", callback_data="propset:custom_yes"), InlineKeyboardButton("NO · Cancel", callback_data="propset:cancel")]])
        await update.effective_message.reply_text(f"Custom firm · Phase 1 · ${size:,.0f} · Daily loss {daily:g}% · Max loss {maximum:g}% · Hedging OFF. Confirm YES before starting.", reply_markup=keyboard)
        return
    rules = await prop_rules.list_rules()
    firms = list(dict.fromkeys(row["firm"] for row in rules)) + ["Custom"]
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(firm, callback_data=f"propset:firm:{index}") for index, firm in enumerate(firms[index:index+2], start=index)] for index in range(0, len(firms), 2)])
    context.user_data["prop_setup_firms"] = firms
    await update.effective_message.reply_text("Choose your Prop firm first. You will review the plan, phase, size, and exact rules before confirming YES.", reply_markup=keyboard)


async def prop_setup_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    stage = parts[1]
    if stage == "cancel":
        context.user_data.pop("custom_prop_pending", None)
        context.user_data.pop("prop_setup", None)
        await query.edit_message_text("Prop setup cancelled. No account rules were changed.")
        return
    if stage == "custom_yes":
        pending = context.user_data.pop("custom_prop_pending", None)
        if not pending:
            await query.edit_message_text("That confirmation expired. Run /setprop again.")
            return
        try:
            async with mt5_engine.account_session(query.from_user.id):
                result = await risk_manager.set_prop_rules(query.from_user.id, pending["size"], pending["daily"], pending["maximum"], "Custom", "Phase 1", "Custom")
            await query.edit_message_text(f"Custom rules saved to MT5 account ending {result['account_key'][-4:]}. Daily remaining {result['daily_remaining']:.2f}; max remaining {result['max_remaining']:.2f}. Status: {result['health']}.")
        except (RuntimeError, ValueError) as exc:
            await query.edit_message_text(f"Could not set rules: {exc}")
        return
    state = context.user_data.setdefault("prop_setup", {})
    rules = await prop_rules.list_rules()
    if stage == "firm":
        firms = context.user_data.get("prop_setup_firms", list(dict.fromkeys(x["firm"] for x in rules)) + ["Custom"])
        firm = firms[int(parts[2])]
        if firm == "Custom":
            await query.edit_message_text("For a custom firm, enter /setprop <account-size> <daily-loss-%> <max-loss-%>. The bot will show the rule summary and ask for YES before saving.")
            return
        state.clear()
        state["firm"] = firm
        plans = list(dict.fromkeys(row["plan"] for row in rules if row["firm"] == firm))
        state["plans"] = plans
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(plan, callback_data=f"propset:plan:{i}")] for i, plan in enumerate(plans)])
        await query.edit_message_text(f"{firm}: choose plan.", reply_markup=keyboard)
    elif stage == "plan":
        state["plan"] = state["plans"][int(parts[2])]
        phases = list(dict.fromkeys(row["phase"] for row in rules if row["firm"] == state["firm"] and row["plan"] == state["plan"]))
        state["phases"] = phases
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(phase, callback_data=f"propset:phase:{i}")] for i, phase in enumerate(phases)])
        await query.edit_message_text(f"{state['firm']} · {state['plan']}: choose phase.", reply_markup=keyboard)
    elif stage == "phase":
        state["phase"] = state["phases"][int(parts[2])]
        sizes = [5000, 10000, 25000, 50000, 100000, 200000]
        state["sizes"] = sizes
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(f"${size:,}", callback_data=f"propset:size:{i}") for i, size in enumerate(sizes[index:index+3], start=index)] for index in range(0, len(sizes), 3)])
        await query.edit_message_text(f"{state['firm']} · {state['plan']} · {state['phase']}: choose account size.", reply_markup=keyboard)
    elif stage == "size":
        state["size"] = state["sizes"][int(parts[2])]
        row = next((x for x in rules if x["firm"] == state["firm"] and x["plan"] == state["plan"] and x["phase"] == state["phase"]), None)
        if not row:
            await query.edit_message_text("No saved rules exist for this choice. Ask Admin to add the exact firm rules first.")
            return
        state["rules"] = row["rules"]
        r = row["rules"]
        summary = f"{state['firm']} · {state['plan']} · {state['phase']} · ${state['size']:,}\nTarget {r.get('target_pct') if r.get('target_pct') is not None else 'None'}% · Daily {r.get('daily_loss_pct') if r.get('daily_loss_pct') is not None else 'None'}% · Max {r.get('max_loss_pct') if r.get('max_loss_pct') is not None else 'None'}% ({r.get('max_loss_type')}) · Consistency {r.get('consistency_pct') if r.get('consistency_pct') is not None else 'None'}% · News {r.get('news_before_minutes', 0)}/{r.get('news_after_minutes', 0)} min · Hedging OFF\nSource: {row.get('source_url') or 'Admin-configured'}\n\nConfirm YES to apply these rules to the connected MT5 login?"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("YES · Start this profile", callback_data="propset:yes"), InlineKeyboardButton("NO · Cancel", callback_data="propset:cancel")]])
        await query.edit_message_text(summary, reply_markup=keyboard)
    elif stage == "yes":
        try:
            async with mt5_engine.account_session(query.from_user.id):
                account = await mt5_engine.get_account_info()
                result = await risk_manager.set_prop_rules(query.from_user.id, account["balance"], 5, 10, state["firm"], state["phase"], state["plan"])
            await query.edit_message_text(f"{result['firm']} · {result['plan']} · {result['phase']} saved for MT5 account ending {result['account_key'][-4:]}. Daily remaining {result['daily_remaining'] if result['daily_remaining'] is not None else 'n/a'} · Max remaining {result['max_remaining'] if result['max_remaining'] is not None else 'n/a'} · {result['health']}.")
        except (RuntimeError, ValueError) as exc:
            await query.edit_message_text(f"Could not save Prop rules: {exc}")
        context.user_data.pop("prop_setup", None)
    try:
        async with mt5_engine.account_session(update.effective_user.id):
            account = await mt5_engine.get_account_info()
            result = await risk_manager.set_prop_rules(update.effective_user.id, account["balance"], float(values[1]), float(values[2]))
        await update.effective_message.reply_text(f"Prop rules saved. Daily remaining {result['daily_remaining']:.2f}; maximum remaining {result['max_remaining']:.2f}. Health: {result['health']}.")
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(f"Could not set Prop rules: {exc}")


async def propstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await db.get_user_broker_summary(update.effective_user.id):
        await update.effective_message.reply_text("Connect your own MT5 account from Workspace in the Mini App before checking Prop protection.")
        return
    try:
        async with mt5_engine.account_session(update.effective_user.id):
            result = await risk_manager.get_prop_status(update.effective_user.id)
        if not result:
            await update.effective_message.reply_text("No Prop rules set. Use /setprop account_size daily_loss% max_drawdown%.")
            return
            daily_line = "Daily loss limit: none" if result["daily_limit"] is None else f"Daily loss {result['daily_loss']:.2f}/{result['daily_limit']:.2f}; remain {result['daily_remaining']:.2f}"
            max_line = "Maximum loss limit: none" if result["max_limit"] is None else f"Max loss {result['max_loss']:.2f}/{result['max_limit']:.2f}; remain {result['max_remaining']:.2f}"
            await update.effective_message.reply_text(f"{result['firm']} · {result.get('plan', 'Legacy')} · {result['phase']} · {result['health']}\n{daily_line}\n{max_line}")
    except RuntimeError as exc:
        await update.effective_message.reply_text(f"MT5 Prop status unavailable: {exc}")


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("news"):
        await update.effective_message.reply_text("News is switched off by the Admin.")
        return
    events = await news_engine.get_events(48, ["USD", "EUR", "GBP", "JPY"])
    articles = await db.list_news_articles(15)
    user_timezone = await db.get_user_timezone(update.effective_user.id)
    lines = []
    filter_enabled = bool(settings.get("news_filter_enabled", False)) and not await db.get_setting("news_filter_override", False)
    for e in events[:15]:
        when_utc = datetime.fromisoformat(e["event_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
        when_local = when_utc.astimezone(ZoneInfo(user_timezone))
        blocking = f"Blocks matching pairs ±30m while News Filter is ON" if filter_enabled and e["impact"] == "HIGH" else "Not blocking"
        lines.append(f"{when_local:%d %b %H:%M} {user_timezone} ({when_utc:%H:%M UTC}) · {e['currency']} · {e['impact']} · {e['title']} · {blocking}")
    for article in articles[:8]:
        when_utc = datetime.fromtimestamp(int(article["published_at"]), timezone.utc)
        when_local = when_utc.astimezone(ZoneInfo(user_timezone))
        lines.append(f"Headline · {when_local:%d %b %H:%M} {user_timezone} ({when_utc:%H:%M UTC}) · Impact unrated · {article['headline']}")
    if not lines:
        lines.append("News feed unavailable, trading with caution. The filter fails open and will not block entries without fresh event data.")
    summary = await news_engine.english_summary(events[:10])
    await update.effective_message.reply_text("Today's calendar and Finnhub headlines:\n" + "\n".join(lines) + "\n\nAI: " + summary)


async def propfirms_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("prop_watchdog", True):
        await update.effective_message.reply_text("Prop firm watchdog is switched off by Admin.")
        return
    rows = await prop_watchdog.list_firms()
    await update.effective_message.reply_text("Prop firm status (UNVERIFIED means no Admin-supplied evidence):\n\n" + "\n".join(f"{r['status']} · {r['firm']} — {r['summary']}" for r in rows))


async def checkfirm_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("prop_watchdog", True):
        await update.effective_message.reply_text("Prop firm watchdog is switched off by Admin.")
        return
    if not context.args:
        await update.effective_message.reply_text("Usage: /checkfirm FTMO")
        return
    try:
        result = await prop_watchdog.assess_firm(" ".join(context.args))
        await update.effective_message.reply_text(f"{result['firm']} · {result['status']}\n{result['advice']}\nEvidence URL provided: {'yes' if result.get('evidence_url_provided') else 'no'} · Live complaint/news feed: not connected")
    except (RuntimeError, ValueError) as exc:
        await update.effective_message.reply_text(str(exc))


async def aitest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Only the Admin can test the AI key.")
        return
    try:
        result = await ai_engine.test_connection()
        await update.effective_message.reply_text(f"AI Connected ✅ · provider replied {result['reply']!r}")
    except RuntimeError as exc:
        await db.set_setting("ai_last_test", {"status": "failed", "at": datetime.now(timezone.utc).isoformat(), "error": safe_error(exc)})
        await update.effective_message.reply_text(f"AI Failed ❌ · {exc}")


async def teacher_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = " ".join(context.args).strip()
    if not question:
        await update.effective_message.reply_text("Usage: /teacher What is an FVG?")
        return
    settings = await db.get_settings()
    if not await subscriptions.premium_active(update.effective_user.id):
        used = await db.consume_teacher_question(update.effective_user.id, int(settings["free_teacher_questions_per_day"]), datetime.now(timezone.utc).date().isoformat())
        if not used:
            await update.effective_message.reply_text(f"Free plan limit reached ({settings['free_teacher_questions_per_day']} questions/day). Use /premium to see plans.")
            return
    row = await db.get_user(update.effective_user.id)
    try:
        answer = await ai_engine.ask_teacher(question, "english")
    except RuntimeError as exc:
        answer = f"AI OFF: {exc}\nThe core MT5 signal system still works without AI."
    await update.effective_message.reply_text(answer)


LESSONS = {
    "forex": "Forex is a market where currencies are exchanged. EUR/USD compares the euro with the US dollar. If the pair rises, the euro is gaining relative to the dollar. Practice on Demo and remember that prices can move against you.",
    "pin": "A Pin Bar has a long wick and a small body. It may show price rejection. Wait for structure confirmation; one candle does not guarantee a reversal.",
    "bos": "BOS means Break of Structure: price closes beyond a previous swing. CHoCH means Change of Character: structure breaks against its recent direction.",
    "smc": "SMC studies structure, liquidity and imbalances. The bot uses observable candles, not secret access to institutional orders.",
    "martingale": "Martingale raises stake after losses. That can grow losses fast. HamzzyFX does not use Martingale by default.",
    "prop": "Prop protection tracks daily and total loss limits. If a configured limit is reached, new trades stop.",
    "bot": "MT5 candles go to the core scoring engine. Optional AI adds confirmation only. Core WAIT always stays WAIT.",
}


async def learn_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    choices = [("forex", "Free · What is Forex?")] if not premium else [("forex", "What is Forex?"), ("pin", "Pin Bar"), ("bos", "BOS / CHoCH"), ("smc", "SMC"), ("martingale", "Martingale"), ("prop", "Prop Protection"), ("bot", "How the Bot Works")]
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"learn:{key}")] for key, label in choices])
    if not premium:
        keyboard.inline_keyboard.append([InlineKeyboardButton("Premium lessons · Subscribe", callback_data="learn:subscribe")])
    await update.effective_message.reply_text("HAMZZYFX BOT School · English lessons. Choose a topic:", reply_markup=keyboard)


async def callback_lesson(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    lesson = q.data.split(":")[1]
    if lesson == "subscribe":
        await q.message.reply_text("Use /premium to review plans and subscription options.")
        return
    if lesson != "forex" and not (is_admin(q.from_user.id) or await subscriptions.premium_active(q.from_user.id)):
        await q.message.reply_text("This lesson is included with Premium. Use /premium to review plans.")
        return
    await q.message.reply_text(LESSONS.get(lesson, "Lesson not found."))


async def quiz_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("A · Trade every Pin Bar", callback_data="quiz:wrong"), InlineKeyboardButton("B · Wait for confirmation", callback_data="quiz:right")]])
    await update.effective_message.reply_text("Quiz: A Pin Bar appears. What should you do?", reply_markup=keyboard)


async def callback_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer("Correct — wait for confirmation." if q.data.endswith("right") else "Not quite. A single candle is not a guarantee.", show_alert=True)


async def bestpair_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("analysis", True):
        await update.effective_message.reply_text("The Analyzing Engine is switched off by Admin.")
        return
    await update.effective_message.reply_text("Scanning MT5 pairs…")
    premium = is_admin(update.effective_user.id) or await subscriptions.premium_active(update.effective_user.id)
    ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
    allowed = settings["pairs"] if premium else settings["pairs"][:int(settings["free_pairs_limit"])]
    result = await signals.best_pair(allowed, include_ai=ai_allowed)
    if not result:
        await update.effective_message.reply_text("No configured pair currently passes the Admin threshold.")
    else:
        if not ai_allowed:
            result["score"] = result["core_score"]
        keyboard = trade_keyboard(result["id"], result["side"]) if settings.get("execution_mode", "AUTO") == "AUTO" else None
        await update.effective_message.reply_text(format_signal(result), reply_markup=keyboard)


async def risk_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if len(context.args) < 4:
        await update.effective_message.reply_text("Give the broker symbol, account balance, risk %, and stop distance in MT5 points. Example: /risk EURUSD 10000 0.5 250")
        return
    settings = await db.get_settings()
    try:
        pair, balance, pct, points = context.args[0].upper(), float(context.args[1]), float(context.args[2]), float(context.args[3])
        quote = await mt5_engine.get_quote(pair, settings)
        stop = quote["ask"] - points * quote["point"]
        sizing = await risk_manager.calculate_volume(pair, "BUY", quote["ask"], stop, balance, settings, pct)
        await update.effective_message.reply_text(f"Risk budget {sizing['risk_cash']:.2f} {settings.get('account_currency','account currency')} · safe size {sizing['volume']} lot · stop {points:g} points. This is a size estimate, not a signal.")
    except (ValueError, RuntimeError, KeyError) as exc:
        await update.effective_message.reply_text(f"Risk calculation unavailable: {exc}")


async def premium_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    lines = ["Free: signals for limited pairs, delayed delivery, 3 AI Teacher questions/day, Demo mode.", "Premium plans can unlock more pairs, faster alerts, AI analysis, Mini App modules and eligible execution features. Admin controls plan contents.", "No plan guarantees a profit. Check /subscribe for current prices."]
    await update.effective_message.reply_text("\n\n".join(lines), reply_markup=mini_keyboard())


async def subscribe_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("subscriptions", True):
        await update.effective_message.reply_text("Subscriptions are switched off by the Admin.")
        return
    plans = [(n, p) for n, p in settings["plans"].items() if n != "Free"]
    rows = []
    for i, (name, plan) in enumerate(plans):
        rows.append([InlineKeyboardButton(f"{name} · {plan['price']} {plan['currency']}", callback_data=f"subplan:{i}")])
    context.user_data["plans"] = [n for n, _ in plans]
    await update.effective_message.reply_text("Choose a plan. Payment methods and prices can be changed by Admin:", reply_markup=InlineKeyboardMarkup(rows))


async def callback_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    index = int(q.data.split(":")[1])
    settings = await db.get_settings()
    plans = [n for n in settings["plans"] if n != "Free"]
    if index >= len(plans):
        await q.message.reply_text("Plan is no longer available. Run /subscribe again.")
        return
    name = plans[index]
    methods = settings["payment_methods"]
    buttons = []
    if methods.get("telegram_stars") and settings["features"].get("telegram_stars", True) and settings["plans"][name].get("stars_price", 0) > 0:
        buttons.append(InlineKeyboardButton(f"Pay {settings['plans'][name]['stars_price']} Stars", callback_data=f"subpay:{index}:stars"))
    if methods.get("bank_transfer") and settings["features"].get("manual_payments", True):
        buttons.append(InlineKeyboardButton("Bank transfer", callback_data=f"subpay:{index}:bank"))
    if methods.get("crypto") and settings["features"].get("manual_payments", True):
        buttons.append(InlineKeyboardButton("Crypto", callback_data=f"subpay:{index}:crypto"))
    await q.message.reply_text(f"{name} · {settings['plans'][name]['price']} {settings['plans'][name]['currency']} · {settings['plans'][name]['duration_days']} days\nChoose a payment method:", reply_markup=InlineKeyboardMarkup([buttons] if buttons else []))


async def callback_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    _, idx, method = q.data.split(":")
    settings = await db.get_settings()
    plans = [n for n in settings["plans"] if n != "Free"]
    name = plans[int(idx)]
    try:
        request_id = await subscriptions.request_plan(q.from_user.id, name, method)
        if method == "stars":
            plan = settings["plans"][name]
            await q.message.reply_invoice(title=f"HamzzyFX {name}", description=f"{name} subscription", payload=str(request_id), provider_token="", currency="XTR", prices=[LabeledPrice(name, int(plan["stars_price"]))])
        else:
            text = f"Payment request #{request_id} created for {name}.\n\n{settings['payment_instructions']}\n\nOpen the Mini App → Plans to submit your transfer reference. Admin review is required before activation."
            await q.message.reply_text(text)
            for admin_id in ADMIN_IDS:
                try:
                    await voice.notify_user(context.bot, admin_id, f"Pending {method} payment #{request_id}: user {q.from_user.id}, plan {name}.", category="payment_admin")
                except Exception:
                    pass
    except (ValueError, RuntimeError) as exc:
        await q.message.reply_text(f"Payment request failed: {exc}")


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.pre_checkout_query
    valid = False
    try:
        payment_id = int(query.invoice_payload)
        async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
            async with conn.execute("SELECT user_id,payment_method,amount,currency,status FROM subscriptions WHERE id=?", (payment_id,)) as cur:
                row = await cur.fetchone()
        valid = bool(row and row[0] == query.from_user.id and row[1] == "stars" and row[3] == "XTR" and row[4] == "PENDING" and int(row[2]) == query.total_amount and query.currency == "XTR")
    except (ValueError, TypeError):
        valid = False
    await query.answer(ok=valid, error_message="This Stars invoice could not be matched to your pending subscription. Start again with /subscribe.")


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    payment = update.effective_message.successful_payment
    try:
        request_id = int(payment.invoice_payload)
        async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
            async with conn.execute("SELECT user_id,payment_method,amount,currency,status FROM subscriptions WHERE id=?", (request_id,)) as cur:
                row = await cur.fetchone()
        if not row or row[0] != update.effective_user.id or row[1] != "stars" or row[3] != "XTR" or row[4] != "PENDING" or int(row[2]) != payment.total_amount or payment.currency != "XTR":
            raise ValueError("Payment does not match the pending Stars invoice.")
        approved = await subscriptions.approve_payment(request_id, 0, payment.telegram_payment_charge_id)
        message = f"Payment received. {approved['plan']} is active until {approved['expires_at'] or 'lifetime'}. Your private workspace is ready."
        await voice.notify_user(context.bot, update.effective_user.id, message, category="payment")
    except (ValueError, RuntimeError) as exc:
        log.error("Telegram Stars payment approval failed: %s", exc)
        await update.effective_message.reply_text("Payment was received, but subscription activation needs Admin review. Your payment is recorded by Telegram.")


async def voice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await db.upsert_user(user.id, user.username, user.first_name or "")
    args = [value.lower() for value in context.args]
    action = args[0] if args else "status"
    available = bool((await db.get_settings()).get("features", {}).get("voice", True))
    if action == "on":
        if not available:
            await update.effective_message.reply_text("Voice notifications are currently disabled by the Admin.")
            return
        await db.set_user_voice_enabled(user.id, True)
        await update.effective_message.reply_text("Voice alerts are ON. Trade, payment and admin notifications will include text and a voice note. Use /voice off to mute audio.")
    elif action == "off":
        await db.set_user_voice_enabled(user.id, False)
        await update.effective_message.reply_text("Voice alerts are OFF. Notifications will be text only.")
    elif action == "test":
        await voice.notify_user(context.bot, user.id, "Voice test. HamzzyFX voice alerts are working.", category="voice_test", force_voice=available)
    else:
        state = "ON" if available and await db.get_user_voice_enabled(user.id) else "OFF"
        await update.effective_message.reply_text(f"Voice alerts are {state}. Use /voice on, /voice off, or /voice test.")


async def mypremium_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await db.get_user(update.effective_user.id)
    if not user:
        await update.effective_message.reply_text("Use /start to activate your Telegram profile.")
        return
    active = await subscriptions.premium_active(update.effective_user.id)
    await update.effective_message.reply_text(f"Plan: {user['plan']}\nStatus: {'Active' if active else 'Free/Expired'}\nExpires: {user['premium_until'] or '—'}")


async def leaderboard_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    import aiosqlite
    if not (await db.get_settings())["features"].get("leaderboard"):
        await update.effective_message.reply_text("Leaderboard is switched off by the Admin.")
        return
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT u.first_name,u.username,u.user_id,COUNT(t.id) n,SUM(t.pnl>0) wins,SUM(t.pnl) pnl FROM users u JOIN trades t ON t.user_id=u.user_id WHERE t.status='CLOSED' AND t.mode!='DEMO' GROUP BY u.user_id ORDER BY pnl DESC LIMIT 10")
        rows = [dict(x) async for x in cur]
    if not rows:
        await update.effective_message.reply_text("No verified closed Real/Prop trades yet.")
        return
    text = "Verified completed trades only:\n" + "\n".join(f"{i+1}. {r['first_name'] or r['username'] or r['user_id']} · {100*r['wins']/r['n']:.0f}% wins · P/L {r['pnl']:.2f}" for i, r in enumerate(rows))
    await update.effective_message.reply_text(text)


async def positions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rows = await db.open_trades(update.effective_user.id)
    if not rows:
        await update.effective_message.reply_text("You have no open trades recorded in HamzzyFX.")
        return
    text = "\n".join(f"#{r['id']} {r['mode']} {r['side']} {r['pair']} · {r['volume']} lot · entry {r['entry']} · SL {r['stop_loss']} · TP {r['take_profit']}" for r in rows[:20])
    await update.effective_message.reply_text(text)


async def enable_trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    settings = await db.get_settings()
    try:
        account = await mt5_engine.get_account_info()
    except RuntimeError as exc:
        await update.effective_message.reply_text(f"Cannot enable live trading: {exc}")
        return
    settings["live_trading_enabled"] = True
    await db.save_settings(settings)
    await db.audit(update.effective_user.id, "live_trading_enabled", {"login": account["login"], "trade_mode": account["trade_mode"]})
    await update.effective_message.reply_text("Live order switch enabled. Order checks, Demo days, Premium access, trade limits, spread guard, prop limits, and MT5 permission checks still run before every order.")


def auto_mode_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(("✅ " if mode in selected else "⬜ ") + label, callback_data=f"auto:toggle:{mode}") for mode, label in (("DEMO", "DEMO"), ("PROP", "PROP FIRM"), ("REAL", "REAL"))]]
    rows.append([InlineKeyboardButton("ALL ACCOUNTS", callback_data="auto:all")])
    rows.append([InlineKeyboardButton("Start Auto Mode", callback_data="auto:start"), InlineKeyboardButton("Cancel", callback_data="auto:cancel")])
    return InlineKeyboardMarkup(rows)


async def auto_trade_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.effective_message.reply_text("Admin only. Auto Mode account selection is controlled by Admin.")
        return
    selected = await db.get_setting(f"auto_mode_selection:{uid}", [])
    await update.effective_message.reply_text("Select the account(s) Auto Mode may trade. It will stay off until you select and confirm at least one account. Choose DEMO, PROP FIRM, REAL, or ALL ACCOUNTS.", reply_markup=auto_mode_keyboard(selected))


async def auto_mode_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if not is_admin(uid):
        await q.edit_message_text("Admin access is required to select Auto Mode accounts.")
        return
    data = q.data.split(":")
    action = data[1]
    if action == "cancel":
        await db.set_setting(f"auto_mode_selection:{uid}", [])
        await q.edit_message_text("Auto Mode selection cancelled. Automatic execution remains off.")
        return
    selected = await db.get_setting(f"auto_mode_selection:{uid}", [])
    if action == "toggle":
        mode = data[2]
        selected = list(selected)
        if mode in selected:
            selected.remove(mode)
        else:
            selected.append(mode)
    elif action == "all":
        selected = list(manual_signal_flow.MODES)
    elif action == "start":
        if not selected:
            await q.edit_message_text("Select at least one account before starting Auto Mode.", reply_markup=auto_mode_keyboard(selected))
            return
        settings = await db.get_settings()
        if settings.get("execution_mode", "AUTO") != "AUTO":
            await q.edit_message_text("Admin must set Auto Mode in the Admin panel before starting this session.")
            return
        if not settings["features"].get("auto_trade", False):
            await q.edit_message_text("The Auto-trade feature switch is off. Turn it on in Admin Settings first.")
            return
        if set(selected) & {"REAL", "PROP"} and not settings.get("live_trading_enabled"):
            await q.edit_message_text("Enable live MT5 orders in Admin Settings before selecting REAL or PROP for Auto Mode.")
            return
        settings["auto_trade_enabled"] = True
        settings["auto_trade_modes_session"] = list(dict.fromkeys(selected))
        await db.save_settings(settings)
        await db.audit(uid, "auto_mode_started", {"accounts": selected})
        await q.edit_message_text("Auto Mode started for this session on: " + ", ".join(selected) + ". Only these selected account modes can receive scanner orders.")
        return
    await db.set_setting(f"auto_mode_selection:{uid}", selected)
    await q.edit_message_text("Select the account(s) Auto Mode may trade. Automatic execution stays off until you confirm Start Auto Mode.", reply_markup=auto_mode_keyboard(selected))


async def disable_trading_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    settings = await db.get_settings()
    settings["live_trading_enabled"] = False
    settings["auto_trade_enabled"] = False
    settings["auto_trade_modes_session"] = []
    await db.save_settings(settings)
    await db.set_setting("bot_paused", True)
    try:
        result = await trade_engine.close_all_positions(update.effective_user.id)
        for trader in await db.list_users(10000):
            await trade_engine.sync_user_trades(trader["user_id"])
        await db.audit(update.effective_user.id, "emergency_stop", {"source": "telegram", **result})
        await update.effective_message.reply_text(f"Emergency stop active. Scanning and new orders are paused. Closed {result['closed']} MT5 account positions; {result['failed']} failed. Review failed tickets in the Admin audit log and MT5.")
    except (RuntimeError, ValueError, PermissionError) as exc:
        await update.effective_message.reply_text(f"Emergency stop is active and new orders are blocked, but position closure needs review: {safe_error(exc)}")


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    await db.set_setting("bot_paused", True)
    await update.effective_message.reply_text("Signal scanning paused.")


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("Admin only.")
        return
    await db.set_setting("bot_paused", False)
    await update.effective_message.reply_text("Signal scanning resumed.")


async def payout_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("HamzzyFX does not pay trading profits. Withdraw through your broker or Prop firm using its official process. HamzzyFX subscriptions are separate from trading withdrawals.")


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    question = " ".join(context.args).strip()
    if not question:
        keyboard = mini_keyboard()
        await update.effective_message.reply_text("Tell me the issue after /support, or open the Mini App for help.", reply_markup=keyboard)
        return
    try:
        answer = await ai_engine.ask_teacher("Support question: " + question, "english")
    except RuntimeError as exc:
        answer = f"AI support is off: {exc}. Ask the Admin for help."
    await update.effective_message.reply_text(answer)


async def journal_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    period = "weekly" if context.args and context.args[0].lower() == "weekly" else "daily"
    try:
        report = await journal_engine.build_journal(update.effective_user.id, period)
        win_rate = f"{report['win_rate']}%" if report['win_rate'] is not None else "—"
        await update.effective_message.reply_text(f"{period.title()} verified trade report · {report['trades']} trades · {win_rate} wins · Net P/L {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'} · Weakest pair: {report['worst_pair'] or '—'}\n\n{report['advice']}")
    except RuntimeError as exc:
        await update.effective_message.reply_text(f"Journal unavailable: {safe_error(exc)}")


async def weeklyreport_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    report = await journal_engine.build_journal(update.effective_user.id, "weekly")
    win_rate = f"{report['win_rate']}%" if report['win_rate'] is not None else "—"
    await update.effective_message.reply_text(f"Weekly verified trade report · {report['trades']} trades · {win_rate} wins · Net P/L {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'} · Weakest pair: {report['worst_pair'] or '—'}\n\n{report['advice']}")


async def streak_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not (await db.get_settings())["features"].get("journal", True):
        await update.effective_message.reply_text("Trade Journal is switched off by Admin.")
        return
    result = await journal_engine.discipline_streak(update.effective_user.id)
    await update.effective_message.reply_text(f"Discipline streak: {result['days']} day(s) · {result['badge']}\nStreaks use recorded Prop protection snapshots, not profits.")


async def newsfilter_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    key = f"news_filter:{update.effective_user.id}"
    currencies = [x.upper() for x in context.args]
    if currencies:
        allowed = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"}
        if set(currencies) - allowed:
            await update.effective_message.reply_text("Use currency codes such as /newsfilter USD EUR GBP.")
            return
        await db.set_setting(key, list(dict.fromkeys(currencies)))
    active = await db.get_setting(key, ["USD", "EUR", "GBP"])
    await update.effective_message.reply_text("News alert currencies: " + ", ".join(active) + "\nSet with /newsfilter USD EUR GBP.")


async def scan_markets(context: ContextTypes.DEFAULT_TYPE) -> None:
    async with execution_leadership() as leader:
        if not leader:
            log.warning("Market scanner skipped: this process does not hold the Redis execution-leader lease.")
            return
        await _scan_markets_inner(context)


async def _scan_markets_inner(context: ContextTypes.DEFAULT_TYPE) -> None:
    app = context.application
    if app.bot_data.get("scan_lock"):
        return
    settings = await db.get_settings()
    if await db.get_setting("bot_paused", False) or not settings["features"].get("analysis", True):
        return
    now = time.monotonic()
    if now - app.bot_data.get("last_scan", 0) < int(settings.get("scan_interval_seconds", 60)):
        return
    app.bot_data["scan_lock"] = True
    app.bot_data["last_scan"] = now
    try:
        for pair in settings["pairs"]:
            try:
                result = await signals.analyze_pair(pair, include_ai=bool(settings["ai_for_free"] or settings["ai_for_premium"]))
            except (RuntimeError, ValueError) as exc:
                log.warning("MT5 scan failed for %s: %s", pair, safe_error(exc))
                continue
            if result["details"].get("analysis_direction") not in {"BUY", "SELL"} or result["core_score"] < float(settings["score_threshold"]):
                continue
            signature = f"{result['side']}:{result['timeframe']}:{result['details'].get('patterns',{}).get(result['timeframe'],{}).get('as_of','')}"
            last_key = f"scan_notice_{pair}"
            if await db.get_setting(last_key, "") == signature:
                continue
            await db.set_setting(last_key, signature)
            await notify_signal(app, result)
            news_event = result.get("details", {}).get("news_event")
            if result.get("side") == "WAIT" and news_event and settings.get("news_filter_enabled") and not await db.get_setting("news_filter_override", False):
                news_key = f"news_block_log:{pair}:{news_event.get('title', '')}:{news_event.get('event_at', '')}"
                if not await db.get_setting(news_key, False):
                    reason = f"Blocked by News Filter: {news_event.get('title', 'high-impact event')}"
                    log.warning("%s for %s", reason, pair)
                    await db.audit(0, "trade_blocked_by_news_filter", {"pair": pair, "reason": reason, "event_at": news_event.get("event_at")})
                    await db.set_setting(news_key, True)
                continue
            if settings.get("execution_mode", "AUTO") == "AUTO" and settings.get("auto_trade_enabled") and settings["features"].get("auto_trade"):
                selected_modes = settings.get("auto_trade_modes_session") or []
                if not selected_modes:
                    log.warning("Auto Mode is enabled without a selected account; scanner execution skipped.")
                for admin_id in ADMIN_IDS:
                    for mode in selected_modes:
                        if mode in {"REAL", "PROP"} and not settings.get("live_trading_enabled"):
                            log.warning("Auto %s skipped for %s: live MT5 execution is disabled.", mode, pair)
                            continue
                        try:
                            order = await trade_engine.open_trade(admin_id, result["id"], mode, settings, is_auto=True)
                            await voice.notify_user(app.bot, admin_id, f"AUTO-TRADE OPENED · {mode} · {result['pair']} {result['side']} · {order['volume']} lot · ticket {order.get('ticket', order.get('trade_id'))}", category="admin_trade")
                        except (RuntimeError, ValueError, PermissionError) as exc:
                            log.warning("Auto %s blocked for %s: %s", mode, pair, safe_error(exc))
    except Exception:
        log.exception("Scan cycle failed")
    finally:
        app.bot_data["scan_lock"] = False


async def notify_signal(app: Application, signal: dict) -> None:
    users = await db.list_users(10000)
    settings = await db.get_settings()
    if not settings["features"].get("push_alerts", True):
        return
    for user in users:
        user_id = user["user_id"]
        prefs = await db.get_user_preferences(user_id, settings["pairs"])
        if signal["pair"] not in prefs["active_pairs"]:
            continue
        currency_filter = await db.get_setting(f"news_filter:{user_id}", ["USD", "EUR", "GBP"])
        pair_currencies = {signal["pair"][:3], signal["pair"][3:6]} if len(signal["pair"]) >= 6 else set()
        if pair_currencies and not pair_currencies.intersection(currency_filter):
            continue
        premium = await subscriptions.premium_active(user_id)
        ai_allowed = bool(settings["ai_for_premium"] if premium else settings["ai_for_free"])
        outgoing = signal
        if premium and not ai_allowed:
            outgoing = {**signal, "score": signal["core_score"], "ai_score": 0, "details": {**signal["details"], "ai": {"status": "OFF (80% Score)", "score": 0, "out_of": 20}}}
        if premium and outgoing["score"] < float(settings.get("premium_signal_threshold", 85) if ai_allowed else settings["score_threshold"]):
            continue
        if not premium and user_id not in ADMIN_IDS:
            allowed = settings["pairs"][:int(settings["free_pairs_limit"])]
            if signal["pair"] not in allowed:
                continue
            if (signal["score"] if ai_allowed else signal["core_score"]) < float(settings["score_threshold"]):
                continue
            # Free signal access is delayed and then checked again against a fresh MT5 analysis.
            app.job_queue.run_once(delayed_signal, when=int(settings["free_signal_delay_minutes"] * 60), data={"user_id": user_id, "pair": signal["pair"], "signal_id": signal["id"]}, name=f"free-signal-{user_id}-{signal['id']}")
            continue
        try:
            keyboard = trade_keyboard(outgoing["id"], outgoing["side"]) if (premium or user_id in ADMIN_IDS) and settings.get("execution_mode", "AUTO") == "AUTO" else None
            await voice.notify_user(app.bot, user_id, format_signal(outgoing), category="trade_signal", reply_markup=keyboard)
        except Exception as exc:
            log.info("Signal notification failed for Telegram user %s: %s", user_id, safe_error(exc))


async def ai_chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text or message.text.startswith("/"):
        return
    settings = await db.get_settings()
    chat = update.effective_chat
    is_group = chat and chat.type in {"group", "supergroup"}
    if is_group:
        targets = settings.get("ai_reply_targets", {})
        target_key = "channel_comments" if getattr(message, "is_automatic_forward", False) else "groups"
        if not targets.get(target_key, False):
            return
        bot_name = context.application.bot_data.get("bot_username")
        if bot_name is None:
            bot_name = (await context.bot.get_me()).username
            context.application.bot_data["bot_username"] = bot_name
        if not bot_name or f"@{bot_name}" not in message.text:
            return
        question = message.text.replace(f"@{bot_name}", "").strip()
    else:
        if not settings.get("ai_reply_targets", {}).get("private", True):
            return
        question = message.text.strip()
    if not question:
        return
    await db.upsert_user(user.id, user.username, user.first_name or "")
    if not is_admin(user.id) and not await subscriptions.premium_active(user.id):
        await message.reply_text("Free access is view-only. Use /premium to review plans and subscription options.")
        return
    try:
        answer = await ai_engine.ask_teacher(question, "english")
        await message.reply_text(answer)
    except RuntimeError:
        await message.reply_text("AI is unavailable right now. The deterministic MT5 core continues to operate without AI.")


async def delayed_signal(context: ContextTypes.DEFAULT_TYPE) -> None:
    data = context.job.data
    try:
        settings = await db.get_settings()
        result = await signals.analyze_pair(data["pair"], save=False, include_ai=bool(settings["ai_for_free"]))
        result_score = result["score"] if settings["ai_for_free"] else result["core_score"]
        if result["side"] != "WAIT" and result_score >= float(settings["score_threshold"]):
            await voice.notify_user(context.bot, data["user_id"], f"Delayed free signal ({settings['free_signal_delay_minutes']}-minute refresh):\n" + format_signal(result), category="trade_signal")
    except (RuntimeError, ValueError):
        return


async def daily_news(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    channel = __import__("os").getenv("NEWS_CHAT_ID", "").strip()
    if not settings["features"].get("news") or not channel:
        return
    events = await news_engine.get_events(24, ["USD", "EUR", "GBP"])
    text = "Daily economic news: " + ("\n".join(f"{x['currency']} · {x['impact']} · {x['title']} · {x['event_at']}" for x in events[:20]) if events else "No high-impact events are configured for today.")
    await context.bot.send_message(channel, text)


async def refresh_news_feed(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        finnhub = await news_engine.refresh_finnhub_news()
        if finnhub.get("error"):
            log.warning("Finnhub news update: %s", finnhub["error"])
        if finnhub.get("backup_active"):
            if not await db.get_setting("news_backup_alert_active", False):
                for admin_id in ADMIN_IDS:
                    try:
                        await voice.notify_user(context.bot, admin_id, "Finnhub primary key failed three or more times. News headlines are using the encrypted backup key; the calendar remains fail-open.", category="admin_alert")
                    except Exception as exc:
                        log.warning("Could not deliver news backup alert: %s", safe_error(exc))
                await db.set_setting("news_backup_alert_active", True)
        elif await db.get_setting("news_backup_alert_active", False):
            await db.set_setting("news_backup_alert_active", False)
        await news_engine.import_configured_feed()
    except Exception as exc:
        log.warning("Configured news feed refresh failed: %s", safe_error(exc))


async def weekly_reports(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    if not settings["features"].get("journal", True):
        return
    for user in await db.list_users(10000):
        if not await subscriptions.premium_active(user["user_id"]):
            continue
        timezone_name = await db.get_user_timezone(user["user_id"])
        local_now = datetime.now(ZoneInfo(timezone_name))
        if local_now.weekday() != 6 or local_now.hour != 20:
            continue
        sent_key = f"weekly_report_sent:{user['user_id']}:{local_now.date().isoformat()}"
        if await db.get_setting(sent_key, False):
            continue
        try:
            report = await journal_engine.build_journal(user["user_id"], "weekly")
            await context.bot.send_message(user["user_id"], f"Your weekly HamzzyFX review · {report['trades']} completed trades · {report['win_rate'] if report['win_rate'] is not None else '—'}% wins · Net {report['net_pnl']:.2f}\nBest pair: {report['best_pair'] or '—'}\n\n{report['advice']}\n\nReport time: {local_now:%Y-%m-%d %H:%M} {timezone_name} ({local_now.astimezone(timezone.utc):%H:%M UTC})")
            await db.set_setting(sent_key, True)
        except Exception as exc:
            log.info("Weekly report failed for user %s: %s", user["user_id"], safe_error(exc))


async def risk_watchdog(context: ContextTypes.DEFAULT_TYPE) -> None:
    settings = await db.get_settings()
    try:
        await trade_engine.manage_positions(settings)
    except Exception as exc:
        log.info("Position maintenance waiting for MT5: %s", safe_error(exc))
    if WORKER_QUEUE_ENABLED:
        if await db.worker_is_online():
            for account_user in await db.list_users(10000):
                owner_id = int(account_user["user_id"])
                if not await db.get_user_broker_summary(owner_id):
                    continue
                try:
                    async with mt5_engine.account_session(owner_id):
                        status = await risk_manager.account_risk_status(settings, owner_id)
                    if status["health"] != "HEALTHY":
                        today = datetime.now(timezone.utc).date().isoformat()
                        key = f"risk_notice:{owner_id}:{today}:{status['health']}"
                        if not await db.get_setting(key, False):
                            await voice.notify_user(context.bot, owner_id, f"Your MT5 workspace protection is {status['health']}. Daily loss {status['daily_loss']:.2f} of {status['daily_limit']:.2f}. Max loss {status['drawdown']:.2f} of {status['max_drawdown_limit']:.2f}. New orders will stop at configured limits.", category="risk_alert")
                            await db.set_setting(key, True)
                except Exception as exc:
                    log.info("Workspace risk check failed for user %s: %s", owner_id, safe_error(exc))
    else:
        try:
            status = await risk_manager.account_risk_status(settings)
            if status["health"] != "HEALTHY":
                today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                key = f"risk_notice:{today}:{status['health']}"
                if not await db.get_setting(key, False):
                    text = f"⚠️ MT5 account protection {status['health']} · Daily loss {status['daily_loss']:.2f}/{status['daily_limit']:.2f} · Drawdown {status['drawdown']:.2f}/{status['max_drawdown_limit']:.2f}. New orders will stop at the configured limits."
                    for recipient in ADMIN_IDS:
                        try:
                            await voice.notify_user(context.bot, recipient, text, category="admin_alert")
                        except Exception as exc:
                            log.info("Risk alert delivery failed for %s: %s", recipient, safe_error(exc))
                    await db.set_setting(key, True)
        except RuntimeError as exc:
            log.info("Risk watchdog waiting for MT5: %s", safe_error(exc))
    if WORKER_QUEUE_ENABLED and not await db.worker_is_online():
        return
    async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
        async with conn.execute("SELECT user_id FROM prop_accounts") as cur:
            prop_users = [int(row[0]) async for row in cur]
        async with conn.execute("SELECT DISTINCT owner_user_id FROM prop_account_profiles") as cur:
            prop_users = sorted(set(prop_users) | {int(row[0]) async for row in cur})
    for user_id in prop_users:
        try:
            if not await db.get_user_broker_summary(user_id):
                continue
            async with mt5_engine.account_session(user_id):
                prop = await risk_manager.get_prop_status(user_id)
            if prop and prop["health"] in {"WARNING", "BREACHED"}:
                today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
                key = f"prop_notice:{user_id}:{today}:{prop['health']}"
                if not await db.get_setting(key, False):
                    await voice.notify_user(context.bot, user_id, f"Prop protection {prop['health']}. Daily loss {prop['daily_loss']:.2f} of {prop['daily_limit']:.2f}; remaining {prop['daily_remaining']:.2f}. Max loss {prop['max_loss']:.2f} of {prop['max_limit']:.2f}; remaining {prop['max_remaining']:.2f}. Check the Prop page.", category="risk_alert")
                    await db.set_setting(key, True)
        except Exception as exc:
            log.info("Prop risk alert failed for user %s: %s", user_id, safe_error(exc))


async def post_init(application: Application) -> None:
    settings = await db.get_settings()
    if not WORKER_QUEUE_ENABLED and (TRADING_MODE == "railway_only" or TRADING_ROLE in {"worker", "all"}) and (settings.get("auto_trade_enabled") or settings.get("auto_trade_modes_session")):
        settings["auto_trade_enabled"] = False
        settings["auto_trade_modes_session"] = []
        await db.save_settings(settings)
    application.bot_data["bot_username"] = (await application.bot.get_me()).username
    await application.bot.set_my_commands([BotCommand(command=name, description=description) for name, description in COMMANDS])
    if mini_url():
        try:
            await application.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Open Mini App", web_app=WebAppInfo(url=mini_url())))
        except Exception as exc:
            log.warning("Telegram Mini App menu button could not be set: %s", safe_error(exc))
    if TRADING_ROLE in {"chat", "all"} or TRADING_MODE == "railway_only":
        news_status = await news_engine.refresh_finnhub_news(force=True)
        if news_status.get("error"):
            log.info("Finnhub startup refresh: %s", news_status["error"])
    if application.job_queue:
        if (TRADING_MODE == "railway_only" or TRADING_ROLE in {"worker", "all"}) and not WORKER_QUEUE_ENABLED:
            application.job_queue.run_repeating(scan_markets, interval=15, first=10, name="mt5-market-scanner")
            application.job_queue.run_repeating(risk_watchdog, interval=30, first=25, name="mt5-risk-watchdog")
        if TRADING_ROLE in {"chat", "all"} or TRADING_MODE == "railway_only":
            application.job_queue.run_repeating(refresh_news_feed, interval=30, first=0, name="news-feed-refresh")
            application.job_queue.run_repeating(ai_auto_cycle_job, interval=300, first=60, name="ai-auto-demo-cycle")
            application.job_queue.run_repeating(ai_auto_tick_job, interval=60, first=20, name="ai-auto-tick")
        app_tz = ZoneInfo(TIMEZONE)
        application.job_queue.run_daily(daily_news, time=local_time(hour=7, minute=0, tzinfo=app_tz), name="daily-news")
        application.job_queue.run_repeating(weekly_reports, interval=60, first=5, name="weekly-user-reports")
        application.job_queue.run_daily(ai_daily_report_job, time=local_time(hour=20, minute=0, tzinfo=app_tz), name="ai-daily-report")
        application.job_queue.run_daily(trial_reminders, time=local_time(hour=9, minute=0, tzinfo=app_tz), name="trial-reminders")


async def ai_auto_cycle_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """AI auto demo trading cycle (runs every 5 min; only acts when Admin enabled it)."""
    from backend import auto_trader
    async with execution_leadership() as leader:
        if not leader:
            return
        try:
            paused = await db.get_setting("ai_auto_paused_until", "")
            if paused:
                try:
                    if datetime.fromisoformat(paused) > datetime.now(timezone.utc):
                        return
                except ValueError:
                    pass
            managed = await auto_trader.manage_ai_trades()
            if managed.get("closed"):
                log.info("AI auto-manage closed: %s", json.dumps(managed["closed"])[:300])
            state = await auto_trader.run_cycle(context)
            if state.get("executed"):
                log.info("AI auto-demo opened trade: %s", json.dumps(state["executed"])[:300])
        except Exception as exc:
            log.warning("AI auto-demo cycle failed: %s", safe_error(exc))


async def ai_daily_report_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Daily AI performance report to all admins at 20:00 app time."""
    from backend import auto_trader
    try:
        report = await auto_trader.daily_report()
        for admin_id in ADMIN_IDS:
            await telegram_notify.notify_user(admin_id, report)
    except Exception as exc:
        log.warning("AI daily report failed: %s", safe_error(exc))


async def ai_auto_tick_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sample live quotes every minute into the AI 15m candle table (leader only, silent)."""
    from backend import auto_trader, db
    config = await db.get_setting("ai_auto_trade", {})
    if not config.get("enabled"):
        return
    async with execution_leadership() as leader:
        if not leader:
            return
        try:
            settings = await db.get_settings()
            pairs = [p for p in (config.get("pairs") or settings["pairs"][:4])][:6]
            await auto_trader._record_quote_candles(pairs, settings)
        except Exception as exc:
            log.debug("ai auto tick failed: %s", exc)


async def trial_reminders(context: ContextTypes.DEFAULT_TYPE) -> None:
    today = datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()
    for user in await db.list_users(10000):
        if not user.get("trial_used") or user.get("plan") != "Free" or not user.get("trial_until"):
            continue
        trial = await db.trial_status(user["user_id"])
        if trial["active"]:
            key = f"trial-reminder:{user['user_id']}:{today}"
            message = f"Your Demo-only trial has {trial['days_left']} day(s) remaining. Real and Prop orders stay disabled during trial access. Use /premium to review paid plans."
        else:
            key = f"trial-ended:{user['user_id']}"
            message = "Your Demo-only trial has ended. Your account is now view-only. Use /premium to review paid plans."
        if await db.get_setting(key, False):
            continue
        try:
            await voice.notify_user(context.bot, user["user_id"], message, category="subscription")
            await db.set_setting(key, True)
        except Exception:
            log.info("Trial reminder could not be delivered to user %s", user["user_id"])


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Telegram update failed", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        await update.effective_message.reply_text("The request failed. Your MT5 account was not changed unless an order confirmation was returned.")


def build_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Copy .env.example to .env and set the new token from BotFather.")
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()
    handlers = {
        "start": start, "trial": trial_command, "open": open_mini, "menu": help_command, "help": help_command,
        "status": status_command, "signal": signal_command, "signals": signals_command, "execute": execute_signal_command, "voice": voice_command,
        "pair": pair_command, "timeframe": timeframe_command, "demo": demo_command,
        "trading": trading_command, "setprop": setprop_command, "propstatus": propstatus_command,
        "news": news_command, "propfirms": propfirms_command, "checkfirm": checkfirm_command,
        "aitest": aitest_command, "teacher": teacher_command, "support": support_command,
        "learn": learn_command, "quiz": quiz_command, "bestpair": bestpair_command, "risk": risk_command,
        "premium": premium_command, "subscribe": subscribe_command, "mypremium": mypremium_command,
        "leaderboard": leaderboard_command, "positions": positions_command, "admin": admin_command,
        "journal": journal_command, "weeklyreport": weeklyreport_command, "streak": streak_command, "newsfilter": newsfilter_command,
        "enabletrading": enable_trading_command, "autotrade": auto_trade_command, "disabletrading": disable_trading_command,
        "cancel": cancel_signal_command, "back": back_signal_command,
        "pause": pause_command, "resume": resume_command, "payout": payout_command,
    }
    for name, handler in handlers.items():
        app.add_handler(CommandHandler(name, handler))
    app.add_handler(CallbackQueryHandler(signal_flow_callback, pattern=r"^flow:"))
    app.add_handler(CallbackQueryHandler(prop_setup_callback, pattern=r"^propset:"))
    app.add_handler(CallbackQueryHandler(auto_mode_callback, pattern=r"^auto:"))
    app.add_handler(CallbackQueryHandler(callback_trade, pattern=r"^trade:\d+:(DEMO|REAL|PROP)$"))
    app.add_handler(CallbackQueryHandler(callback_mode, pattern=r"^mode:(DEMO|REAL|PROP)$"))
    app.add_handler(CallbackQueryHandler(callback_lesson, pattern=r"^learn:"))
    app.add_handler(CallbackQueryHandler(trial_callback, pattern=r"^trial:start$"))
    app.add_handler(CallbackQueryHandler(callback_quiz, pattern=r"^quiz:"))
    app.add_handler(CallbackQueryHandler(callback_plan, pattern=r"^subplan:\d+$"))
    app.add_handler(CallbackQueryHandler(callback_payment, pattern=r"^subpay:\d+:(stars|bank|crypto)$"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, signal_text_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ai_chat_message))
    app.add_error_handler(error_handler)
    return app


async def main() -> None:
    await db.init_db()
    if (TRADING_MODE == "railway_only" or TRADING_ROLE in {"worker", "all"}) and not WORKER_QUEUE_ENABLED:
        try:
            if TRADING_MODE == "railway_plus_vps" and TRADING_ROLE != "bridge":
                account = await mt5_engine.get_account_info()
                log.info("VPS MT5 bridge connected for account ending %s.", str(account.get("login", ""))[-4:])
            else:
                await asyncio.to_thread(mt5_engine._ensure)
                log.info("MT5 terminal connected.")
        except RuntimeError as exc:
            log.warning("MT5 is not connected at startup: %s", safe_error(exc))
    elif WORKER_QUEUE_ENABLED:
        log.info("MT5 Worker queue enabled; waiting for the outbound Windows account Worker.")
    application = None
    if not BOT_TOKEN:
        log.error("BOT_TOKEN is missing — Telegram is DISABLED. The web/Mini App server still runs; set BOT_TOKEN to enable the bot.")
    else:
        application = build_application()
        api_app.state.telegram_application = application
        from backend import telegram_notify
        telegram_notify.set_application(application)
    config = uvicorn.Config(api_app, host="0.0.0.0", port=int(__import__("os").getenv("PORT", "8000")), log_level="warning")
    server = uvicorn.Server(config)
    try:
        if application is not None:
            async with application:
                await post_init(application)
                await application.start()
                if WEBHOOK_URL:
                    import hashlib
                    webhook_secret = hashlib.sha256((BOT_TOKEN + ":telegram-webhook").encode()).hexdigest()[:48]
                    await application.bot.set_webhook(f"{WEBHOOK_URL}/telegram/webhook", secret_token=webhook_secret, allowed_updates=Update.ALL_TYPES)
                elif TRADING_ROLE != "worker":
                    if application.updater is None:
                        raise RuntimeError("Telegram updater is not available.")
                    await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)
                try:
                    await server.serve()
                finally:
                    if application.updater and application.updater.running:
                        await application.updater.stop()
                    await application.stop()
        else:
            await server.serve()
    finally:
        await mt5_engine.shutdown()


if __name__ == "__main__":
    asyncio.run(main())

