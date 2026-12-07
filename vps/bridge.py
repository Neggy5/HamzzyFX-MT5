from __future__ import annotations

import hashlib
import hmac
import os
import time
import asyncio
from collections import deque

os.environ.setdefault("TRADING_MODE", "railway_plus_vps")
os.environ.setdefault("TRADING_ROLE", "bridge")

from fastapi import FastAPI, HTTPException, Request

from backend import mt5_engine
from backend.config import VPS_API_KEY

app = FastAPI(title="HamzzyFX MT5 Bridge", docs_url=None, redoc_url=None)
_used_nonces: deque[tuple[int, str]] = deque(maxlen=10000)
_nonce_set: set[str] = set()
_bridge_lock = asyncio.Lock()


def _verify(timestamp: str, nonce: str, signature: str, body: bytes) -> None:
    if not VPS_API_KEY:
        raise HTTPException(503, "VPS_API_KEY is not configured.")
    try:
        sent_at = int(timestamp)
    except ValueError as exc:
        raise HTTPException(401, "Invalid request timestamp.") from exc
    if abs(int(time.time()) - sent_at) > 60 or len(nonce) != 32:
        raise HTTPException(401, "Expired or malformed signed request.")
    expected = hmac.new(VPS_API_KEY.encode(), timestamp.encode() + b"." + nonce.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "Invalid request signature.")
    while _used_nonces and int(time.time()) - _used_nonces[0][0] > 120:
        _, old = _used_nonces.popleft()
        _nonce_set.discard(old)
    if nonce in _nonce_set:
        raise HTTPException(409, "Duplicate bridge request rejected.")
    _used_nonces.append((int(time.time()), nonce))
    _nonce_set.add(nonce)


@app.get("/health")
async def health() -> dict:
    try:
        connected = False
        if mt5_engine._initialized:
            mt5 = await __import__("asyncio").to_thread(mt5_engine._library)
            terminal = await __import__("asyncio").to_thread(mt5.terminal_info)
            connected = bool(terminal and terminal.connected)
    except Exception:
        connected = False
    return {"status": "ok", "mt5_connected": connected}


@app.post("/bridge/{operation}")
async def bridge(operation: str, request: Request) -> object:
    async with _bridge_lock:
        return await _bridge_impl(operation, request)


async def _bridge_impl(operation: str, request: Request) -> object:
    body = await request.body()
    _verify(request.headers.get("x-vps-timestamp", ""), request.headers.get("x-vps-nonce", ""), request.headers.get("x-vps-signature", ""), body)
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "Malformed JSON request.") from exc
    credentials = payload.pop("credentials", None)
    if not isinstance(credentials, dict) or not all(str(credentials.get(k, "")).strip() for k in ("login", "password", "server")):
        raise HTTPException(400, "Admin MT5 credentials are missing from the signed request.")
    if not str(credentials["login"]).isdigit() or len(str(credentials["password"])) > 256 or len(str(credentials["server"])) > 128:
        raise HTTPException(400, "MT5 credentials have an invalid format.")
    allowed = {"reconnect", "candles", "quote", "spec", "account-info", "positions", "market-book", "deal-history", "calc-profit", "place-order", "modify-position", "close-position"}
    if operation not in allowed:
        raise HTTPException(404, "Unknown MT5 bridge operation.")
    mt5_engine._credentials_override = {key: str(credentials[key]) for key in ("login", "password", "server")}
    try:
        import asyncio
        if operation == "reconnect":
            return await asyncio.to_thread(mt5_engine._reconnect)
        if operation == "candles":
            return await asyncio.to_thread(mt5_engine._candles, str(payload["pair"]), str(payload["timeframe"]), int(payload["count"]), payload["settings"])
        if operation == "quote":
            return await asyncio.to_thread(mt5_engine._quote, str(payload["pair"]), payload["settings"])
        if operation == "spec":
            return await asyncio.to_thread(mt5_engine._spec, str(payload["pair"]), payload["settings"])
        if operation == "account-info":
            return await asyncio.to_thread(mt5_engine._account_info)
        if operation == "positions":
            return await asyncio.to_thread(mt5_engine._positions)
        if operation == "market-book":
            return await asyncio.to_thread(mt5_engine._market_book, str(payload["pair"]), payload["settings"])
        if operation == "deal-history":
            return await asyncio.to_thread(mt5_engine._deal_history, int(payload.get("days", 90)))
        if operation == "calc-profit":
            symbol = await asyncio.to_thread(mt5_engine._symbol, str(payload["pair"]), payload["settings"])
            return await asyncio.to_thread(mt5_engine._order_calc_profit, str(payload["side"]), symbol, float(payload["volume"]), float(payload["entry"]), float(payload["close"]))
        if operation == "place-order":
            return await asyncio.to_thread(mt5_engine._place_order, str(payload["pair"]), str(payload["side"]), float(payload["volume"]), float(payload["sl"]), float(payload["tp"]), str(payload["mode"]), payload["settings"])
        if operation == "modify-position":
            return await asyncio.to_thread(mt5_engine._modify_position, int(payload["ticket"]), float(payload["sl"]), float(payload["tp"]))
        return await asyncio.to_thread(mt5_engine._close_position, int(payload["ticket"]), float(payload["volume"]) if payload.get("volume") is not None else None)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)[:300]) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)[:300]) from exc
    finally:
        mt5_engine._credentials_override = None
