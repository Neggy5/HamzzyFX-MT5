from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
import contextvars
from contextlib import asynccontextmanager
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import DB_PATH, MT5_TERMINAL_PATH, TRADING_MODE, TRADING_ROLE, VPS_API_KEY, VPS_URL, WORKER_QUEUE_ENABLED
from .security import decrypt_secret

_mt5 = None
_lock = threading.RLock()
_initialized = False
_connection_fingerprint = ""
_credentials_override: dict[str, str] | None = None
_account_credentials: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("mt5_account_credentials", default=None)
_account_user_id: contextvars.ContextVar[int | None] = contextvars.ContextVar("mt5_account_user_id", default=None)


@asynccontextmanager
async def account_session(user_id: int):
    """Scope broker requests to one user's saved account for this async task.

    When MetaApi is configured it acts as the shared cloud terminal, so no
    per-user broker credentials are required (and none are expected)."""
    if metaapi_enabled():
        from . import db  # noqa: F401  (kept for parity with other modes)
        token = _account_credentials.set(None)
        user_token = _account_user_id.set(int(user_id))
        try:
            yield
        finally:
            _account_credentials.reset(token)
            _account_user_id.reset(user_token)
        return
    if not WORKER_QUEUE_ENABLED and not _remote_enabled():
        raise RuntimeError("Private multi-user MT5 workspaces require WORKER_QUEUE_ENABLED=true or the signed HTTPS MT5 bridge. The single-terminal legacy mode cannot safely switch user accounts.")
    from . import db
    credentials = await db.get_user_broker_credentials(int(user_id))
    if not credentials:
        raise RuntimeError("Connect your own MT5 account in Workspace Settings before using live trading.")
    token = _account_credentials.set(credentials)
    user_token = _account_user_id.set(int(user_id))
    try:
        yield
    finally:
        _account_credentials.reset(token)
        _account_user_id.reset(user_token)


@asynccontextmanager
async def credentials_session(credentials: dict[str, str]):
    token = _account_credentials.set({k: str(credentials.get(k, "")).strip() for k in ("login", "password", "server")})
    user_token = _account_user_id.set(None)
    try:
        yield
    finally:
        _account_credentials.reset(token)
        _account_user_id.reset(user_token)


def _remote_enabled() -> bool:
    return TRADING_MODE == "railway_plus_vps" and TRADING_ROLE != "bridge"


def metaapi_enabled() -> bool:
    """MetaApi cloud terminal is configured — it serves as the shared MT5 executor."""
    from . import metaapi_engine
    return metaapi_engine.is_configured()


async def _remote_request(operation: str, payload: dict | None = None) -> Any:
    from . import metaapi_engine
    if metaapi_engine.is_configured():
        try:
            return await metaapi_engine.route(operation, payload or {})
        except metaapi_engine.MetaApiNotConfigured:
            pass  # fall through to the worker/VPS bridge paths
    if WORKER_QUEUE_ENABLED:
        from . import db
        credentials = _account_credentials.get() or _read_connection_credentials()
        if not all(credentials.get(key) for key in ("login", "password", "server")):
            raise RuntimeError("A private MT5 account or Worker fallback credentials are required.")
        job_id = await db.create_worker_job(operation, payload or {}, credentials, _account_user_id.get())
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            state = await db.worker_job_status(job_id)
            if not state:
                raise RuntimeError("Worker request disappeared before execution.")
            if state["status"] == "DONE":
                return state["result"]
            if state["status"] == "FAILED":
                raise RuntimeError(str(state["error"] or "Windows MT5 Worker rejected the request.")[:300])
            await asyncio.sleep(0.2)
        await db.timeout_worker_job(job_id)
        raise RuntimeError("Windows MT5 Worker did not confirm this request within 75 seconds. Check Worker status; do not repeat an order until you verify its account history.")
    if not VPS_URL or not VPS_API_KEY:
        raise RuntimeError("VPS MT5 bridge is selected but VPS_URL or VPS_API_KEY is missing.")
    if not VPS_URL.startswith("https://"):
        raise RuntimeError("VPS_URL must use HTTPS because signed requests include Admin MT5 credentials.")
    import httpx
    body_data = dict(payload or {})
    body_data["credentials"] = _account_credentials.get() or _read_connection_credentials()
    body = json.dumps(body_data, separators=(",", ":"), ensure_ascii=False).encode()
    timestamp, nonce = str(int(time.time())), uuid.uuid4().hex
    signature = hmac.new(VPS_API_KEY.encode(), timestamp.encode() + b"." + nonce.encode() + b"." + body, hashlib.sha256).hexdigest()
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(f"{VPS_URL}/bridge/{operation}", content=body, headers={"Content-Type": "application/json", "X-VPS-Timestamp": timestamp, "X-VPS-Nonce": nonce, "X-VPS-Signature": signature})
        data = response.json()
        if response.is_error:
            raise RuntimeError(str(data.get("detail", data.get("error", "VPS MT5 bridge rejected the request.")))[:300])
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(str(data["error"])[:300])
        return data
    except httpx.HTTPError as exc:
        raise RuntimeError(f"VPS MT5 bridge unavailable ({type(exc).__name__}). No execution confirmation was received.") from exc

TF_NAMES = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15", "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "4h": "TIMEFRAME_H4", "1d": "TIMEFRAME_D1"}


def _library():
    global _mt5
    if _mt5 is None:
        try:
            import MetaTrader5 as mt5
        except ImportError as exc:
            raise RuntimeError("Install the MetaTrader5 package on Windows and keep the MT5 terminal installed.") from exc
        _mt5 = mt5
    return _mt5


def _ensure() -> Any:
    global _initialized, _connection_fingerprint
    mt5 = _library()
    with _lock:
        credentials = _credentials_override or _account_credentials.get() or _read_connection_credentials()
        fingerprint = hashlib.sha256("\0".join((MT5_TERMINAL_PATH, credentials["login"], credentials["password"], credentials["server"])).encode()).hexdigest()
        terminal = mt5.terminal_info() if _initialized else None
        if _initialized and (_connection_fingerprint != fingerprint or terminal is None or not terminal.connected):
            mt5.shutdown()
            _initialized = False
        if not _initialized:
            kwargs = {}
            if credentials["login"] and credentials["password"] and credentials["server"]:
                try:
                    kwargs = {"login": int(credentials["login"]), "password": credentials["password"], "server": credentials["server"]}
                except ValueError as exc:
                    raise RuntimeError("Admin MT5 login must be a numeric account number.") from exc
            if MT5_TERMINAL_PATH:
                kwargs["path"] = MT5_TERMINAL_PATH
            ok = mt5.initialize(**kwargs)
            if not ok:
                raise RuntimeError(f"MT5 terminal connection failed: {mt5.last_error()}")
            _initialized = True
            _connection_fingerprint = fingerprint
        terminal = mt5.terminal_info()
        if terminal is None or not terminal.connected:
            raise RuntimeError("MT5 terminal is not connected to the broker.")
        return mt5


def _read_connection_credentials() -> dict[str, str]:
    stored: dict = {}
    if DB_PATH.exists():
        try:
            with closing(sqlite3.connect(DB_PATH, timeout=5)) as conn:
                row = conn.execute("SELECT value FROM settings WHERE key='mt5_credentials'").fetchone()
            stored = json.loads(row[0]) if row else {}
        except (sqlite3.Error, json.JSONDecodeError, OSError) as exc:
            raise RuntimeError("Could not safely read saved Admin MT5 settings; refusing to switch to another account.") from exc
    admin_values = {name: decrypt_secret(stored.get(name, "")) for name in ("login", "password", "server")}
    if any(stored.get(name) for name in ("login", "password", "server")):
        if not all(admin_values.values()):
            raise RuntimeError("Saved Admin MT5 credentials could not be decrypted. Re-enter them in Admin Settings; environment fallback was not used.")
        return admin_values
    return {
        "login": os.getenv("MT5_LOGIN", "").strip(),
        "password": os.getenv("MT5_PASSWORD", "").strip(),
        "server": os.getenv("MT5_SERVER", "").strip(),
    }


def _reconnect() -> dict:
    global _initialized, _connection_fingerprint
    mt5 = _library()
    with _lock:
        if _initialized:
            mt5.shutdown()
        _initialized = False
        _connection_fingerprint = ""
    account = _ensure().account_info()
    if account is None:
        raise RuntimeError(f"MT5 account information unavailable: {mt5.last_error()}")
    return {"connected": True, "login": int(account.login), "server": str(account.server), "currency": str(account.currency), "trade_mode": int(account.trade_mode)}


async def reconnect() -> dict:
    if _remote_enabled():
        return await _remote_request("reconnect")
    return await asyncio.to_thread(_reconnect)


async def test_user_connection(credentials: dict[str, str]) -> dict:
    if metaapi_enabled():
        # MetaApi cloud terminal is the executor — verify it answers and report its account
        return await get_account_info()
    if not WORKER_QUEUE_ENABLED and not _remote_enabled():
        raise RuntimeError("Enable the outbound Windows Worker or signed HTTPS MT5 bridge before connecting private user accounts.")
    async with credentials_session(credentials):
        account = await get_account_info()
    if str(account.get("login")) != str(credentials.get("login", "")):
        raise RuntimeError("MT5 connected to a different login than the one submitted; account was not saved.")
    if str(account.get("server")) != str(credentials.get("server", "")):
        raise RuntimeError("MT5 connected to a different broker server than submitted; account was not saved.")
    return account


def _symbol(pair: str, settings: dict) -> str:
    mapped = settings.get("symbol_map", {}).get(pair)
    symbol = (mapped or pair).strip()
    mt5 = _ensure()
    info = mt5.symbol_info(symbol)
    if info is None:
        candidates = mt5.symbols_get(group=f"*{symbol}*") or ()
        if len(candidates) == 1:
            symbol = candidates[0].name
            info = mt5.symbol_info(symbol)
    if info is None:
        raise RuntimeError(f"MT5 broker does not offer {symbol}; configure its exact symbol in Admin Settings.")
    if not info.visible and not mt5.symbol_select(symbol, True):
        raise RuntimeError(f"Could not enable {symbol} in MT5 Market Watch.")
    return symbol


def _candles(pair: str, timeframe: str, count: int, settings: dict) -> list[dict]:
    mt5 = _ensure()
    symbol = _symbol(pair, settings)
    constant = getattr(mt5, TF_NAMES.get(timeframe, ""), None)
    if constant is None:
        raise ValueError(f"Unsupported MT5 timeframe: {timeframe}")
    with _lock:
        rates = mt5.copy_rates_from_pos(symbol, constant, 0, min(max(int(count), 50), 1000))
    if rates is None:
        raise RuntimeError(f"MT5 candle request failed: {mt5.last_error()}")
    return [
        {"time": int(row["time"]), "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"]), "volume": float(row["tick_volume"])}
        for row in rates
    ]


async def get_candles(pair: str, timeframe: str, count: int, settings: dict) -> list[dict]:
    if _remote_enabled():
        return await _remote_request("candles", {"pair": pair, "timeframe": timeframe, "count": count, "settings": settings})
    return await asyncio.to_thread(_candles, pair, timeframe, count, settings)


def _quote(pair: str, settings: dict) -> dict:
    mt5 = _ensure()
    symbol = _symbol(pair, settings)
    tick = mt5.symbol_info_tick(symbol)
    info = mt5.symbol_info(symbol)
    if tick is None or info is None:
        raise RuntimeError(f"MT5 quote unavailable for {symbol}: {mt5.last_error()}")
    return {"symbol": symbol, "bid": float(tick.bid), "ask": float(tick.ask), "time": int(tick.time), "digits": int(info.digits), "point": float(info.point), "spread_points": float((tick.ask - tick.bid) / info.point)}


async def get_quote(pair: str, settings: dict) -> dict:
    if _remote_enabled():
        return await _remote_request("quote", {"pair": pair, "settings": settings})
    return await asyncio.to_thread(_quote, pair, settings)


def _spec(pair: str, settings: dict) -> dict:
    mt5 = _ensure()
    symbol = _symbol(pair, settings)
    info = mt5.symbol_info(symbol)
    return {"symbol": symbol, "digits": int(info.digits), "point": float(info.point), "volume_min": float(info.volume_min), "volume_max": float(info.volume_max), "volume_step": float(info.volume_step), "trade_stops_level": int(info.trade_stops_level), "trade_tick_value": float(info.trade_tick_value), "trade_tick_size": float(info.trade_tick_size)}


async def get_symbol_spec(pair: str, settings: dict) -> dict:
    if _remote_enabled():
        return await _remote_request("spec", {"pair": pair, "settings": settings})
    return await asyncio.to_thread(_spec, pair, settings)


def _account_info() -> dict:
    mt5 = _ensure()
    info = mt5.account_info()
    if info is None:
        raise RuntimeError(f"MT5 account information unavailable: {mt5.last_error()}")
    return {"login": int(info.login), "server": str(info.server), "currency": str(info.currency), "balance": float(info.balance), "equity": float(info.equity), "margin": float(info.margin), "free_margin": float(info.margin_free), "profit": float(info.profit), "trade_mode": int(info.trade_mode), "leverage": int(info.leverage)}


async def get_account_info() -> dict:
    if _remote_enabled():
        return await _remote_request("account-info")
    return await asyncio.to_thread(_account_info)


def _positions() -> list[dict]:
    mt5 = _ensure()
    rows = mt5.positions_get() or ()
    return [{"ticket": int(p.ticket), "identifier": int(p.identifier), "symbol": p.symbol, "type": "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL", "volume": float(p.volume), "price_open": float(p.price_open), "price_current": float(p.price_current), "sl": float(p.sl), "tp": float(p.tp), "profit": float(p.profit), "swap": float(p.swap), "magic": int(p.magic), "comment": str(p.comment), "time": int(p.time)} for p in rows]


async def get_positions() -> list[dict]:
    if _remote_enabled():
        return await _remote_request("positions")
    return await asyncio.to_thread(_positions)


def _market_book(pair: str, settings: dict) -> dict:
    mt5 = _ensure()
    symbol = _symbol(pair, settings)
    if not hasattr(mt5, "market_book_add") or not mt5.market_book_add(symbol):
        return {"available": False, "symbol": symbol, "reason": f"Broker does not expose market depth for {symbol}.", "bids": [], "asks": []}
    try:
        with _lock:
            rows = mt5.market_book_get(symbol)
        if rows is None:
            return {"available": False, "symbol": symbol, "reason": f"No market depth returned for {symbol}.", "bids": [], "asks": []}
        bids, asks = [], []
        for row in rows:
            item = {"price": float(row.price), "volume": float(row.volume), "volume_dbl": float(getattr(row, "volume_dbl", row.volume))}
            (asks if row.type in {getattr(mt5, "BOOK_TYPE_SELL", -1), getattr(mt5, "BOOK_TYPE_SELL_MARKET", -2)} else bids).append(item)
        return {"available": bool(bids or asks), "symbol": symbol, "reason": None if bids or asks else "Broker returned an empty order book.", "bids": bids, "asks": asks}
    finally:
        try:
            mt5.market_book_release(symbol)
        except Exception:
            pass


async def get_market_book(pair: str, settings: dict) -> dict:
    if _remote_enabled():
        return await _remote_request("market-book", {"pair": pair, "settings": settings})
    return await asyncio.to_thread(_market_book, pair, settings)


def _deal_history(days: int = 90) -> list[dict]:
    mt5 = _ensure()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=max(1, min(days, 365)))
    with _lock:
        rows = mt5.history_deals_get(start, end)
    if rows is None:
        return []
    return [{"ticket": int(d.ticket), "order": int(d.order), "position_id": int(d.position_id), "symbol": str(d.symbol), "type": int(d.type), "entry": int(d.entry), "volume": float(d.volume), "price": float(d.price), "profit": float(d.profit), "commission": float(d.commission), "swap": float(d.swap), "time": int(d.time), "magic": int(d.magic), "comment": str(d.comment)} for d in rows]


async def get_deal_history(days: int = 90) -> list[dict]:
    if _remote_enabled():
        return await _remote_request("deal-history", {"days": days})
    return await asyncio.to_thread(_deal_history, days)


def _order_calc_profit(side: str, symbol: str, volume: float, entry: float, close: float) -> float:
    mt5 = _ensure()
    action = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    with _lock:
        result = mt5.order_calc_profit(action, symbol, volume, entry, close)
    if result is None:
        raise RuntimeError(f"MT5 could not calculate trade profit: {mt5.last_error()}")
    return float(result)


async def calc_profit(side: str, pair: str, volume: float, entry: float, close: float, settings: dict) -> float:
    if _remote_enabled():
        return float(await _remote_request("calc-profit", {"side": side, "pair": pair, "volume": volume, "entry": entry, "close": close, "settings": settings}))
    symbol = await asyncio.to_thread(_symbol, pair, settings)
    return await asyncio.to_thread(_order_calc_profit, side, symbol, volume, entry, close)


def _place_order(pair: str, side: str, volume: float, sl: float, tp: float, mode: str, settings: dict) -> dict:
    mt5 = _ensure()
    with _lock:
        symbol = _symbol(pair, settings)
        quote = mt5.symbol_info_tick(symbol)
        info = mt5.symbol_info(symbol)
    if quote is None or info is None:
        raise RuntimeError(f"Could not read current quote/specification for {symbol}.")
    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    price = float(quote.ask if side == "BUY" else quote.bid)
    step = float(info.volume_step)
    normalized_volume = round(int(volume / step) * step, 8) if step > 0 else volume
    if normalized_volume < float(info.volume_min) or normalized_volume > float(info.volume_max):
        raise ValueError(f"Volume {normalized_volume} is outside broker limits ({info.volume_min}–{info.volume_max}).")
    with _lock:
        account = mt5.account_info()
        terminal = mt5.terminal_info()
    if mode == "REAL" and account.trade_mode != 2:
        raise RuntimeError("Real mode requires a live MT5 account. The connected account is Demo or Contest.")
    if not terminal.trade_allowed or not account.trade_allowed:
        raise RuntimeError("MT5 algorithmic trading is disabled in the terminal or account.")
    stop_gap = float(info.trade_stops_level) * float(info.point)
    if stop_gap and (abs(price - sl) < stop_gap or abs(price - tp) < stop_gap):
        raise ValueError(f"Stop or target is inside the broker's minimum stop distance ({stop_gap}).")
    if info.filling_mode & getattr(mt5, "SYMBOL_FILLING_IOC", 2):
        filling = mt5.ORDER_FILLING_IOC
    elif info.filling_mode & getattr(mt5, "SYMBOL_FILLING_FOK", 1):
        filling = mt5.ORDER_FILLING_FOK
    else:
        filling = mt5.ORDER_FILLING_RETURN
    request = {"action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": normalized_volume, "type": order_type, "price": price, "sl": round(sl, info.digits), "tp": round(tp, info.digits), "deviation": 20, "magic": 744368, "comment": f"HamzzyFX-{mode[:4]}", "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling}
    with _lock:
        checked = mt5.order_check(request)
    if checked is None or checked.retcode not in (0, mt5.TRADE_RETCODE_DONE):
        raise RuntimeError(f"MT5 order check rejected the request: {checked.comment if checked else mt5.last_error()}")
    with _lock:
        result = mt5.order_send(request)
    if result is None or result.retcode not in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
        raise RuntimeError(f"MT5 rejected the order: {result.comment if result else mt5.last_error()}")
    return {"ticket": int(result.order or result.deal), "symbol": symbol, "side": side, "volume": normalized_volume, "entry": price, "sl": request["sl"], "tp": request["tp"], "retcode": int(result.retcode)}


async def place_order(pair: str, side: str, volume: float, sl: float, tp: float, mode: str, settings: dict) -> dict:
    if _remote_enabled():
        return await _remote_request("place-order", {"pair": pair, "side": side, "volume": volume, "sl": sl, "tp": tp, "mode": mode, "settings": settings})
    return await asyncio.to_thread(_place_order, pair, side, volume, sl, tp, mode, settings)


def _modify_position(ticket: int, sl: float, tp: float) -> dict:
    mt5 = _ensure()
    with _lock:
        positions = mt5.positions_get(ticket=ticket)
    if not positions:
        raise ValueError("Open MT5 position not found.")
    p = positions[0]
    req = {"action": mt5.TRADE_ACTION_SLTP, "position": ticket, "symbol": p.symbol, "sl": sl, "tp": tp, "magic": 744368}
    with _lock:
        result = mt5.order_send(req)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        raise RuntimeError(f"MT5 could not modify the position: {result.comment if result else mt5.last_error()}")
    return {"ticket": ticket, "sl": sl, "tp": tp}


async def modify_position(ticket: int, sl: float, tp: float) -> dict:
    if _remote_enabled():
        return await _remote_request("modify-position", {"ticket": ticket, "sl": sl, "tp": tp})
    return await asyncio.to_thread(_modify_position, ticket, sl, tp)


def _close_position(ticket: int, volume: float | None = None) -> dict:
    mt5 = _ensure()
    with _lock:
        found = mt5.positions_get(ticket=ticket)
    if not found:
        raise ValueError("Open MT5 position not found.")
    p = found[0]
    info = mt5.symbol_info(p.symbol)
    if info is None:
        raise RuntimeError(f"MT5 symbol details unavailable for {p.symbol}.")
    requested = float(p.volume) if volume is None else min(float(volume), float(p.volume))
    step = float(info.volume_step)
    close_volume = round(int(requested / step + 1e-10) * step, 8) if step > 0 else requested
    if close_volume < float(info.volume_min) or close_volume > float(p.volume):
        raise ValueError(f"Close size {close_volume} is outside the broker minimum/position size.")
    with _lock:
        tick = mt5.symbol_info_tick(p.symbol)
    closing_type = mt5.ORDER_TYPE_SELL if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
    price = float(tick.bid if p.type == mt5.POSITION_TYPE_BUY else tick.ask)
    if info.filling_mode & getattr(mt5, "SYMBOL_FILLING_IOC", 2):
        filling = mt5.ORDER_FILLING_IOC
    elif info.filling_mode & getattr(mt5, "SYMBOL_FILLING_FOK", 1):
        filling = mt5.ORDER_FILLING_FOK
    else:
        filling = mt5.ORDER_FILLING_RETURN
    req = {"action": mt5.TRADE_ACTION_DEAL, "position": ticket, "symbol": p.symbol, "volume": close_volume, "type": closing_type, "price": price, "deviation": 20, "magic": 744368, "comment": "HamzzyFX-close", "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling}
    with _lock:
        result = mt5.order_send(req)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        raise RuntimeError(f"MT5 close request failed: {result.comment if result else mt5.last_error()}")
    return {"ticket": ticket, "volume": close_volume, "price": price, "retcode": int(result.retcode)}


async def close_position(ticket: int, volume: float | None = None) -> dict:
    if _remote_enabled():
        return await _remote_request("close-position", {"ticket": ticket, "volume": volume})
    return await asyncio.to_thread(_close_position, ticket, volume)


def _shutdown() -> None:
    global _initialized
    if _mt5 and _initialized:
        with _lock:
            _mt5.shutdown()
        _initialized = False


async def shutdown() -> None:
    if _remote_enabled():
        return
    await asyncio.to_thread(_shutdown)

