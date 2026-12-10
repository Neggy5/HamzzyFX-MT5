from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL and DATABASE_URL.startswith(("sqlite:///", "sqlite+aiosqlite:///")):
    prefix = "sqlite+aiosqlite:///" if DATABASE_URL.startswith("sqlite+aiosqlite:///") else "sqlite:///"
    db_path_from_url = unquote(DATABASE_URL[len(prefix):])
    DB_PATH = Path(db_path_from_url if db_path_from_url.startswith("/") or (len(db_path_from_url) > 1 and db_path_from_url[1] == ":") else ROOT / db_path_from_url).resolve()
elif DATABASE_URL and not DATABASE_URL.startswith(("sqlite:///", "sqlite+aiosqlite:///")):
    raise RuntimeError("This release uses SQLite. Set DATABASE_URL=sqlite:////data/hamzzyfx.sqlite3 and attach a persistent Railway Volume at /data; PostgreSQL URLs are not supported by the existing database layer.")
else:
    DB_PATH = Path(os.getenv("DB_PATH", DATA_DIR / "hamzzyfx.sqlite3")).resolve()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
BACKUP_DIR = Path(os.getenv("BACKUP_DIR", DATA_DIR / "backups")).resolve()
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(item.strip())
    for item in (os.getenv("ADMIN_CHAT_IDS") or os.getenv("ADMIN_ID") or os.getenv("ADMIN_CHAT_ID", "")).split(",")
    if item.strip().isdigit()
}
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
MINI_APP_URL = os.getenv("MINI_APP_URL", WEBHOOK_URL).strip().rstrip("/")
FINNHUB_API_KEY = os.getenv("FINNHUB_API_KEY", "").strip()
TRADING_MODE = os.getenv("TRADING_MODE", "railway_only").strip().lower()
TRADING_ROLE = os.getenv("TRADING_ROLE", "all").strip().lower()
VPS_URL = os.getenv("VPS_URL", "").strip().rstrip("/")
VPS_API_KEY = os.getenv("VPS_API_KEY", "").strip()
WORKER_API_KEY = os.getenv("WORKER_API_KEY", "").strip()
WORKER_QUEUE_ENABLED = os.getenv("WORKER_QUEUE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
WORKER_API_URL = os.getenv("WORKER_API_URL", "").strip().rstrip("/")
REDIS_URL = os.getenv("REDIS_URL", "").strip()
METAAPI_TOKEN = os.getenv("METAAPI_TOKEN", "").strip()
METAAPI_ACCOUNT_ID = os.getenv("METAAPI_ACCOUNT_ID", "").strip()
METAAPI_REGION = os.getenv("METAAPI_REGION", "new-york").strip()
if TRADING_MODE not in {"railway_only", "railway_plus_vps"}:
    raise RuntimeError("TRADING_MODE must be railway_only or railway_plus_vps.")
MT5_TERMINAL_PATH = os.getenv("MT5_TERMINAL_PATH", "").strip()
TIMEZONE = os.getenv("TIMEZONE", "Africa/Lagos").strip()

AI_DEFAULTS = {
    "base_url": os.getenv("AI_BASE_URL", "https://100millionseek.top/v1").strip(),
    "model": os.getenv("AI_MODEL_ID", "deepseek-v4.1-flash-free").strip(),
    "api_key": os.getenv("AI_API_KEY", "").strip(),
    "enabled": True,
}

DEFAULT_SETTINGS = {
    "features": {
        "signals": True, "analysis": True, "pin_bar": True, "trackers": True,
        "chart": True, "demo": True, "real_trading": True, "prop_mode": True,
        "auto_trade": False, "manual_trade": True, "ai_scoring": True,
        "ai_teacher": True, "news": True, "prop_watchdog": True,
        "subscriptions": True, "telegram_stars": True, "manual_payments": True,
        "leaderboard": True, "journal": True, "copy_trading": False,
        "voice": True, "push_alerts": True, "derivatives": False,
        "order_book": False, "market_sentiment": False, "backtesting": True,
        "broadcasts": True, "maintenance": False, "ai_group_replies": False, "ai_channel_replies": False,
    },
    "pairs": ["XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "BTCUSD", "ETHUSD", "GBPJPY", "EURJPY", "AUDUSD", "USDCAD", "USDCHF", "EURGBP", "NZDUSD", "EURAUD", "EURCAD", "EURNZD", "GBPCHF", "GBPAUD", "GBPCAD", "GBPNZD", "AUDJPY", "AUDCAD", "AUDNZD", "AUDCHF", "CADJPY", "CADCHF", "CHFJPY", "NZDCAD", "NZDJPY", "NZDCHF", "USDZAR", "USDTRY", "USDMXN", "XAGUSD", "US30", "NAS100", "SPX500", "UK100", "GER40", "USOIL", "UKOIL"],
    "premium_pairs": ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "BTCUSD", "ETHUSD", "GBPJPY", "EURJPY"],
    "premium_strategies": ["ict", "trend", "mamba", "price_action", "scalping", "intraday", "swing", "gold", "btc", "range", "breakout", "ftmo_safe"],
    "ai_reply_targets": {"private": True, "groups": False, "channel_comments": False, "school": True, "mini_app": True},
    "timeframes": ["5m", "15m", "1h", "4h"],
    "strategy_defaults": {"ict": True, "trend": True, "mamba": False, "price_action": False, "scalping": False, "intraday": False, "swing": False, "gold": False, "btc": False, "range": False, "breakout": False, "ftmo_safe": True},
    "symbol_map": {},
    "score_threshold": 75,
    "premium_signal_threshold": 85,
    "ai_min_confidence": 70,
    "ai_for_free": False,
    "ai_for_premium": True,
    "core_weights": {"smc": 25, "smart_money": 20, "maths": 20, "technical": 15},
    "risk_per_trade_pct": 1.0,
    "max_open_trades": 1,
    "max_trades_per_day": 3,
    "live_trading_enabled": False,
    "auto_trade_enabled": False,
    "execution_mode": "AUTO",
    "auto_trade_modes_session": [],
    "auto_trade_mode": "PROP",
    "trade_access_user_ids": [],
    "scan_interval_seconds": 60,
    "max_spread_points": 50,
    "daily_loss_limit_pct": 3.0,
    "daily_profit_lock_pct": 2.0,
    "max_drawdown_pct": 10.0,
    "prop_daily_loss_limit_pct": 5.0,
    "prop_max_loss_pct": 10.0,
    "prop_warning_pct": 80.0,
    "prop_phase1_target_pct": 8.0,
    "prop_phase2_target_pct": 5.0,
    "manual_entry_deviation_pips": 5.0,
    "consecutive_loss_limit": 2,
    "atr_sl_multiplier": 1.5,
    "atr_tp_multiplier": 3.0,
    "min_sl_pips": 15.0,
    "max_sl_pips": 30.0,
    "break_even_enabled": True,
    "break_even_pips": 20.0,
    "trailing_enabled": True,
    "trailing_start_pips": 30.0,
    "trailing_distance_pips": 15.0,
    "sessions": {"london": True, "new_york": True, "asia": False},
    "session_hours": {"london": [8, 12], "new_york": [13, 17], "asia": [0, 6]},
    "allowed_weekdays": [0, 1, 2, 3, 4],
    "friday_close_enabled": True,
    "friday_close_hour": 21,
    "news_pause_minutes_real": 15,
    "news_filter_enabled": False,
    "news_filter_before_minutes": 30,
    "news_filter_after_minutes": 30,
    "news_pause_minutes_prop": 30,
    "news_pause_minutes_prop_funded": 10,
    "news_block_before_minutes": 30,
    "news_block_before_minutes_prop_funded": 10,
    "news_pause_minutes_demo": 15,
    "require_demo_days": 3,
    "trial_enabled": True,
    "trial_days": 3,
    "trial_demo_only": True,
    "demo_start_balance": 10000.0,
    "free_pairs_limit": 2,
    "free_signal_delay_minutes": 15,
    "free_teacher_questions_per_day": 0,
    "plans": {
        "Free": {"price": 0, "currency": "USD", "duration_days": 0},
        "Starter": {"price": 50, "currency": "USD", "stars_price": 400, "duration_days": 30},
        "Pro": {"price": 99, "currency": "USD", "stars_price": 800, "duration_days": 30},
        "VIP": {"price": 199, "currency": "USD", "stars_price": 1600, "duration_days": 30},
        "Lifetime": {"price": 1000, "currency": "USD", "stars_price": 8000, "duration_days": 36500},
    },
    "payment_methods": {"telegram_stars": True, "bank_transfer": True, "crypto": True, "stripe": False},
    "payment_instructions": "Contact Admin for bank or crypto payment instructions.",
    "usdt_wallet_address": "",
    "ai": {"base_url": AI_DEFAULTS["base_url"], "model": AI_DEFAULTS["model"], "enabled": True},
    "market_data": {"news_url": ""},
}
