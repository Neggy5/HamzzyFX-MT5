"""Telegram push notifications for trade events.

The running Telegram Application registers itself at startup; trade events call
notify_user(), which is a no-op if the bot is not running or the send fails.
"""
from __future__ import annotations

import logging

log = logging.getLogger("uvicorn.error")

_application = None


def set_application(application) -> None:
    global _application
    _application = application


async def notify_user(user_id: int, text: str) -> None:
    app = _application
    if app is None:
        return
    try:
        await app.bot.send_message(chat_id=user_id, text=text, parse_mode=None)
    except Exception as exc:  # never let a notification break trading
        log.warning("Trade push notification to %s failed: %s", user_id, type(exc).__name__)


async def notify_trade_opened(user_id: int, trade: dict) -> None:
    if trade.get("mode") == "DEMO":
        label = "🧪 DEMO SIMULATION OPENED"
    elif trade.get("meta", {}).get("mt5_demo_terminal"):
        label = "🧪 MT5 DEMO TERMINAL ORDER OPENED"
    else:
        label = "🟢 MT5 ORDER OPENED"
    text = (
        f"{label}\n"
        f"{trade.get('side')} {trade.get('pair')} · {trade.get('volume')} lot\n"
        f"Entry {trade.get('entry')}\n"
        f"SL {trade.get('stop_loss') or '—'} · TP {trade.get('take_profit') or '—'}\n"
        f"Ticket {trade.get('ticket')}\n"
        f"Track it live in the Mini App → Trade tab."
    )
    await notify_user(user_id, text)


async def notify_trade_closed(user_id: int, trade: dict, pnl: float) -> None:
    emoji = "🏆" if pnl > 0 else "🔻"
    text = (
        f"{emoji} TRADE CLOSED\n"
        f"{trade.get('side')} {trade.get('pair')} · {trade.get('volume')} lot\n"
        f"Entry {trade.get('entry')}\n"
        f"Result: {pnl:+.2f} USD\n"
        f"Ticket {trade.get('ticket')}\n"
        f"Open the Mini App → Trade tab for the full record."
    )
    await notify_user(user_id, text)
