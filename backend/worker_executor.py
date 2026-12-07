from __future__ import annotations

import asyncio

from . import mt5_engine

_lock = asyncio.Lock()
_ALLOWED = {"reconnect", "candles", "quote", "spec", "account-info", "positions", "market-book", "deal-history", "calc-profit", "place-order", "modify-position", "close-position"}


async def execute(operation: str, payload: dict, credentials: dict[str, str]) -> object:
    if operation not in _ALLOWED:
        raise ValueError("Worker operation is not allowed.")
    if not all(str(credentials.get(k, "")).strip() for k in ("login", "password", "server")):
        raise ValueError("Worker account credentials are incomplete.")
    async with _lock:
        mt5_engine._credentials_override = {key: str(credentials[key]) for key in ("login", "password", "server")}
        try:
            if operation == "reconnect":
                result = await asyncio.to_thread(mt5_engine._reconnect)
            elif operation == "candles":
                result = await asyncio.to_thread(mt5_engine._candles, str(payload["pair"]), str(payload["timeframe"]), int(payload["count"]), payload["settings"])
            elif operation == "quote":
                result = await asyncio.to_thread(mt5_engine._quote, str(payload["pair"]), payload["settings"])
            elif operation == "spec":
                result = await asyncio.to_thread(mt5_engine._spec, str(payload["pair"]), payload["settings"])
            elif operation == "account-info":
                result = await asyncio.to_thread(mt5_engine._account_info)
            elif operation == "positions":
                result = await asyncio.to_thread(mt5_engine._positions)
            elif operation == "market-book":
                result = await asyncio.to_thread(mt5_engine._market_book, str(payload["pair"]), payload["settings"])
            elif operation == "deal-history":
                result = await asyncio.to_thread(mt5_engine._deal_history, int(payload.get("days", 90)))
            elif operation == "calc-profit":
                symbol = await asyncio.to_thread(mt5_engine._symbol, str(payload["pair"]), payload["settings"])
                result = await asyncio.to_thread(mt5_engine._order_calc_profit, str(payload["side"]), symbol, float(payload["volume"]), float(payload["entry"]), float(payload["close"]))
            elif operation == "place-order":
                result = await asyncio.to_thread(mt5_engine._place_order, str(payload["pair"]), str(payload["side"]), float(payload["volume"]), float(payload["sl"]), float(payload["tp"]), str(payload["mode"]), payload["settings"])
            elif operation == "modify-position":
                result = await asyncio.to_thread(mt5_engine._modify_position, int(payload["ticket"]), float(payload["sl"]), float(payload["tp"]))
            else:
                result = await asyncio.to_thread(mt5_engine._close_position, int(payload["ticket"]), float(payload["volume"]) if payload.get("volume") is not None else None)
            account = await asyncio.to_thread(mt5_engine._account_info)
            if str(account.get("login")) != str(credentials["login"]) or str(account.get("server")) != str(credentials["server"]):
                raise RuntimeError("Worker account identity changed during request; result withheld and trading must be checked manually.")
            return result
        finally:
            mt5_engine._credentials_override = None
