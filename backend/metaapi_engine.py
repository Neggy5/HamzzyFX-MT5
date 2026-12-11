"""MetaApi cloud (metaapi.cloud) MT5 execution engine.

Replaces the Windows-VPS bridge path. Every operation mirrors the payload and
response shape of the corresponding vps/bridge.py contract so
mt5_engine._remote_request can route to it transparently.

Transport: plain httpx REST against the official MetaApi endpoints
(mt-provisioning-api-v1 / mt-client-api-v1.<region>.agiliumtrade.ai). No SDK,
no websocket. Symbol mapping replicates bridge/mt5_engine logic
(settings["symbol_map"], falling back to the pair name).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .config import METAAPI_ACCOUNT_ID, METAAPI_REGION, METAAPI_TOKEN

_PROVISIONING_HOSTS = (
    "https://mt-provisioning-api-v1.agiliumtrade.agiliumtrade.ai/users/current",
    "https://mt-provisioning-api-v1.{region}.agiliumtrade.ai/users/current",
)
_CLIENT_HOSTS = (
    "https://mt-client-api-v1.{region}.agiliumtrade.ai/users/current/accounts/{account_id}",
    "https://mt-client-api-v1.{region}.agiliumtrade.agiliumtrade.ai/users/current/accounts/{account_id}",
)

TIMEFRAME_MAP = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "1h", "4h": "4h", "1d": "1d"}
ENTRY_CODES = {"DEAL_ENTRY_IN": 0, "DEAL_ENTRY_OUT": 1, "DEAL_ENTRY_INOUT": 2, "DEAL_ENTRY_OUT_BY": 3}
TYPE_CODES = {"DEAL_TYPE_BUY": 0, "DEAL_TYPE_SELL": 1}
MAGIC = 744368

_last_error: str | None = None
_last_status: dict[str, Any] = {}
_transport: httpx.AsyncBaseTransport | None = None  # overridable for unit tests
_spec_cache: dict[str, tuple[float, dict]] = {}
_spec_cache_ttl = 300.0
_status_cache: tuple[float, dict] | None = None
_deploy_block_until: float | None = None


class MetaApiError(RuntimeError):
    """A MetaApi request failed (network, HTTP error, broker rejection)."""


class MetaApiNotConfigured(RuntimeError):
    """METAAPI_TOKEN / METAAPI_ACCOUNT_ID are missing; caller should fall back."""


def is_configured() -> bool:
    return bool(METAAPI_TOKEN and METAAPI_ACCOUNT_ID)


def _require_config() -> None:
    if not is_configured():
        raise MetaApiNotConfigured("metaapi-not-configured: METAAPI_TOKEN or METAAPI_ACCOUNT_ID is missing.")


def set_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    global _transport
    _transport = transport


def _set_error(message: str) -> None:
    global _last_error
    _last_error = message[:300]


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=30,
        transport=_transport,
        headers={"auth-token": METAAPI_TOKEN, "Accept": "application/json"},
    )


def _provisioning_url(path: str = "") -> str:
    return _PROVISIONING_HOSTS[0] + path


def _client_url(path: str = "") -> str:
    return _CLIENT_HOSTS[0].format(region=METAAPI_REGION, account_id=METAAPI_ACCOUNT_ID) + path


def _market_data_url(path: str = "") -> str:
    # historical market data lives on its own regional host
    return _CLIENT_HOSTS[0].replace("mt-client-api-v1", "mt-market-data-client-api-v1").format(
        region=METAAPI_REGION, account_id=METAAPI_ACCOUNT_ID) + path


def _url_candidates(url: str) -> list[str]:
    """Alternate hosts for the same API path — MetaApi regional edges occasionally
    serve a stale Kubernetes fake certificate; retrying the alternate domain works."""
    candidates = [url]
    if "/users/current/accounts" in url and "mt-client-api-v1" in url:
        for template in _CLIENT_HOSTS[1:]:
            alt = template.format(region=METAAPI_REGION, account_id=METAAPI_ACCOUNT_ID)
            suffix = url.split("/accounts/" + METAAPI_ACCOUNT_ID, 1)
            if len(suffix) == 2:
                candidates.append(alt + suffix[1])
    elif "mt-provisioning-api-v1" in url and "/users/current" in url:
        suffix = url.split("/users/current", 1)
        if len(suffix) == 2:
            for template in _PROVISIONING_HOSTS[1:]:
                candidates.append(template.format(region=METAAPI_REGION) + suffix[1])
    return list(dict.fromkeys(candidates))


async def _request(method: str, url: str, json_body: Any = None, timeout: float = 30) -> Any:
    last_exc: Exception | None = None
    for candidate in _url_candidates(url):
        try:
            async with _client() as client:
                response = await client.request(method, candidate, json=json_body, timeout=timeout)
        except httpx.HTTPError as exc:
            last_exc = exc
            _set_error(f"MetaApi connection failed: {type(exc).__name__}")
            continue
        break
    else:
        raise MetaApiError(_last_error or f"MetaApi unreachable: {last_exc}") from last_exc
    text = response.text[:300]
    if response.status_code in {401, 403}:
        _set_error(f"MetaApi authorization failed ({response.status_code}).")
        raise MetaApiError(_last_error)
    if response.status_code == 404 and "/symbols/" in url:
        symbol = url.rstrip("/").split("/")[-2]
        _set_error(f"MetaApi broker does not offer {symbol}; configure its exact symbol in Admin Settings.")
        raise MetaApiError(_last_error)
    if response.is_error:
        _set_error(f"MetaApi request failed ({response.status_code}): {text}")
        raise MetaApiError(_last_error)
    if not response.content:
        return {}
    return response.json()


def _iso_to_epoch(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value)
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        try:
            return int(datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            return 0


async def get_account_status() -> dict:
    """Read deployment state from the MetaApi provisioning account resource."""
    global _status_cache
    if _status_cache and time.monotonic() - _status_cache[0] < 5:
        return _status_cache[1]
    data = await _request(
        "GET",
        _provisioning_url(f"/accounts/{METAAPI_ACCOUNT_ID}"),
        timeout=10,
    )
    if not isinstance(data, dict):
        raise MetaApiError("MetaApi returned an invalid account resource.")
    state = str(data.get("state") or "").upper()
    data["deployed"] = bool(
        data.get("deployed") or data.get("accountDeployed") or state == "DEPLOYED"
    )
    # A deployed cloud replica is not proof of a connected/synchronized terminal.
    _status_cache = (time.monotonic(), data)
    return data


async def ensure_deployed(max_wait: float = 60.0) -> dict:
    """Return account status, deploying the account first when necessary."""
    global _status_cache
    status = await get_account_status()
    if not status.get("deployed"):
        global _deploy_block_until
        if _deploy_block_until and time.monotonic() < _deploy_block_until:
            raise MetaApiError(_last_error or "MetaApi deployment temporarily blocked (previous failure).")
        try:
            await _request("POST", _provisioning_url(f"/accounts/{METAAPI_ACCOUNT_ID}/deploy"), json_body={})
        except MetaApiError as exc:
            # A 403 here means MetaApi refused deployment (e.g. "please top up your
            # account" — billing), not a token problem. Stop hammering the endpoint
            # (their rate limit is 125 requests / 10 min) and surface the real reason.
            _deploy_block_until = time.monotonic() + 600
            if "top up" in str(exc).lower():
                _set_error("MetaApi cannot deploy the trading terminal: your MetaApi account needs a top-up at app.metaapi.cloud.")
            raise
        # The cached account record predates the deploy request; force the next poll
        # to read the updated provisioning state.
        _status_cache = None
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            status = await get_account_status()
            if status.get("deployed"):
                break
        if not status.get("deployed"):
            _set_error("MetaApi account deployment did not complete in time.")
            raise MetaApiError(_last_error)
    return status


def map_symbol(pair: str, settings: dict) -> str:
    mapped = (settings or {}).get("symbol_map", {}).get(pair)
    return str(mapped or pair).strip()


async def _specification(symbol: str) -> dict:
    cached = _spec_cache.get(symbol)
    if cached and time.monotonic() - cached[0] < _spec_cache_ttl:
        return cached[1]
    spec = await _request("GET", _client_url(f"/symbols/{symbol}/specification"))
    if not isinstance(spec, dict):
        raise MetaApiError(f"MetaApi returned no specification for {symbol}.")
    _spec_cache[symbol] = (time.monotonic(), spec)
    return spec


def _normalize_spec(spec: dict) -> dict:
    return {
        "symbol": spec.get("symbol"),
        "digits": int(spec.get("digits", 5)),
        "point": float(spec.get("point", 0.00001)),
        "volume_min": float(spec.get("minVolume", 0.01)),
        "volume_max": float(spec.get("maxVolume", 100)),
        "volume_step": float(spec.get("volumeStep", 0.01)),
        "trade_stops_level": int(spec.get("stopsLevel", 0)),
        "trade_tick_value": float(spec.get("tickValue", 1.0)),
        "trade_tick_size": float(spec.get("tickSize", 0.00001)),
    }


# ---------------------------------------------------------------------------
# Bridge operations (one per POST /bridge/{operation} route in vps/bridge.py)
# ---------------------------------------------------------------------------

async def op_reconnect(payload: dict) -> dict:
    await ensure_deployed()
    info = await _request("GET", _client_url("/account-information"))
    return {"connected": True, "login": int(info.get("login") or 0), "server": str(info.get("broker") or info.get("server") or ""), "currency": str(info.get("currency") or info.get("accountCurrency") or ""), "trade_mode": await _trade_mode()}


async def op_candles(payload: dict) -> list[dict]:
    await ensure_deployed()
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    timeframe = TIMEFRAME_MAP.get(str(payload["timeframe"]))
    if timeframe is None:
        raise ValueError(f"Unsupported MT5 timeframe: {payload['timeframe']}")
    count = min(max(int(payload["count"]), 50), 1000)

    def _as_candles(rows: Any) -> list[dict]:
        rows = rows if isinstance(rows, list) else rows.get("candles", []) if isinstance(rows, dict) else []
        return [
            {"time": _iso_to_epoch(row.get("time")), "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"]), "volume": float(row.get("tickVolume", row.get("volume", 0)))}
            for row in rows[:count]
        ]

    # current-candles comes from the live streaming terminal (fresh); historical-market-data
    # can lag behind by days when the market-data subscription is stale.
    try:
        live = _as_candles(await _request("GET", _client_url(f"/symbols/{symbol}/current-candles/{timeframe}?limit={min(count, 500)}"), timeout=30))
        if live:
            return live
    except (MetaApiError, ValueError, TypeError, KeyError):
        pass
    start = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rows = await _request("GET", _market_data_url(f"/historical-market-data/symbols/{symbol}/timeframes/{timeframe}/candles"), timeout=60) or {}
    return _as_candles(rows)


async def op_quote(payload: dict) -> dict:
    await ensure_deployed()
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    price = await _request("GET", _client_url(f"/symbols/{symbol}/current-price"))
    if not isinstance(price, dict) or not price.get("bid") or not price.get("ask"):
        raise MetaApiError(f"MetaApi quote unavailable for {symbol}.")
    spec = await _specification(symbol)
    digits = int(spec.get("digits", 5))
    point = float(spec.get("point", 10 ** -digits))
    return {"symbol": symbol, "bid": float(price["bid"]), "ask": float(price["ask"]), "time": _iso_to_epoch(price.get("time")), "digits": digits, "point": point, "spread_points": float((float(price["ask"]) - float(price["bid"])) / point)}


async def op_spec(payload: dict) -> dict:
    await ensure_deployed()
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    spec = await _specification(symbol)
    result = _normalize_spec(spec)
    result["symbol"] = symbol
    return result


async def op_account_info(payload: dict) -> dict:
    await ensure_deployed()
    info = await _request("GET", _client_url("/account-information"))
    balance = float(info.get("balance", 0.0))
    equity = float(info.get("equity", balance))
    return {
        "login": int(info.get("login") or 0),
        "server": str(info.get("broker") or info.get("server") or ""),
        "currency": str(info.get("currency") or info.get("accountCurrency") or ""),
        "balance": balance,
        "equity": equity,
        "margin": float(info.get("margin", 0.0)),
        "free_margin": float(info.get("freeMargin", 0.0)),
        "profit": float(info.get("profit", equity - balance)),
        "trade_mode": await _trade_mode(),
        "leverage": int(float(info.get("leverage", 1))),
    }


async def op_positions(payload: dict) -> list[dict]:
    await ensure_deployed()
    rows = await _request("GET", _client_url("/positions"))
    return [_normalize_position(row) for row in (rows if isinstance(rows, list) else [])]


def _normalize_position(row: dict) -> dict:
    ticket = int(row.get("id") or 0)
    return {
        "ticket": ticket,
        "identifier": ticket,
        "symbol": str(row.get("symbol") or ""),
        "type": "BUY" if str(row.get("type", "")).endswith("BUY") else "SELL",
        "volume": float(row.get("volume", 0.0)),
        "price_open": float(row.get("openPrice", 0.0)),
        "price_current": float(row.get("currentPrice", 0.0)),
        "sl": float(row.get("stopLoss") or 0.0),
        "tp": float(row.get("takeProfit") or 0.0),
        "profit": float(row.get("profit", 0.0)),
        "swap": float(row.get("swap", 0.0)),
        "magic": int(row.get("magic") or 0),
        "comment": str(row.get("comment") or ""),
        "time": _iso_to_epoch(row.get("time")),
    }


async def op_market_book(payload: dict) -> dict:
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    return {"available": False, "symbol": symbol, "reason": "MetaApi cloud does not expose order book depth over REST.", "bids": [], "asks": []}


async def op_deal_history(payload: dict) -> list[dict]:
    await ensure_deployed()
    days = max(1, min(int(payload.get("days", 90)), 365))
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    url = _client_url(f"/history-deals/time/{start.isoformat(timespec='milliseconds').replace('+00:00', 'Z')}/{end.isoformat(timespec='milliseconds').replace('+00:00', 'Z')}")
    rows = await _request("GET", url, timeout=60)
    return [
        {
            "ticket": int(row.get("id") or 0),
            "order": int(row.get("orderId") or 0),
            "position_id": int(row.get("positionId") or 0),
            "symbol": str(row.get("symbol") or ""),
            "type": TYPE_CODES.get(str(row.get("type", "")), int(row.get("type") if isinstance(row.get("type"), int) else -1)),
            "entry": ENTRY_CODES.get(str(row.get("entryType", "")), int(row.get("entryType") if isinstance(row.get("entryType"), int) else -1)),
            "volume": float(row.get("volume", 0.0)),
            "price": float(row.get("price", 0.0)),
            "profit": float(row.get("profit", 0.0)),
            "commission": float(row.get("commission", 0.0)),
            "swap": float(row.get("swap", 0.0)),
            "time": _iso_to_epoch(row.get("time")),
            "magic": int(row.get("magic") or 0),
            "comment": str(row.get("comment") or ""),
        }
        for row in (rows if isinstance(rows, list) else [])
    ]


async def op_calc_profit(payload: dict) -> float:
    side = str(payload["side"]).upper()
    volume = float(payload["volume"])
    entry = float(payload["entry"])
    close = float(payload["close"])
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    spec = await _specification(symbol)
    tick_size = float(spec.get("tickSize") or 10 ** -int(spec.get("digits", 5)))
    tick_value = float(spec.get("tickValue") or 1.0)
    if tick_size <= 0:
        raise MetaApiError(f"MetaApi specification for {symbol} has an invalid tick size.")
    diff = (close - entry) if side == "BUY" else (entry - close)
    return diff / tick_size * tick_value * volume


async def op_place_order(payload: dict) -> dict:
    await ensure_deployed()
    mode = str(payload["mode"]).upper()
    side = str(payload["side"]).upper()
    if side not in {"BUY", "SELL"}:
        raise ValueError("Order side must be BUY or SELL.")
    if mode == "REAL" and await _trade_mode() != 2:
        raise RuntimeError("Real mode requires a live MT5 account. The connected account is Demo or Contest.")
    symbol = map_symbol(str(payload["pair"]), payload.get("settings") or {})
    spec = await _specification(symbol)
    step = float(spec.get("volumeStep", 0.01))
    volume = float(payload["volume"])
    normalized = round(int(volume / step) * step, 8) if step > 0 else volume
    if normalized < float(spec.get("minVolume", 0.01)) or normalized > float(spec.get("maxVolume", 100)):
        raise ValueError(f"Volume {normalized} is outside broker limits ({spec.get('minVolume')}–{spec.get('maxVolume')}).")
    price = await _request("GET", _client_url(f"/symbols/{symbol}/current-price"))
    entry = float(price["ask"] if side == "BUY" else price["bid"])
    digits = int(spec.get("digits", 5))
    sl = round(float(payload["sl"]), digits) if payload.get("sl") else None
    tp = round(float(payload["tp"]), digits) if payload.get("tp") else None
    stop_gap = int(spec.get("stopsLevel", 0)) * float(spec.get("point") or 10 ** -digits)
    if stop_gap and sl and abs(entry - sl) < stop_gap:
        raise ValueError(f"Stop is inside the broker's minimum stop distance ({stop_gap}).")
    if stop_gap and tp and abs(entry - tp) < stop_gap:
        raise ValueError(f"Target is inside the broker's minimum stop distance ({stop_gap}).")
    result = await _request("POST", _client_url("/trade"), json_body={
        "actionType": "ORDER_TYPE_BUY" if side == "BUY" else "ORDER_TYPE_SELL",
        "symbol": symbol,
        "volume": normalized,
        "stopLoss": sl,
        "takeProfit": tp,
        "magic": MAGIC,
        "comment": f"HamzzyFX-{mode[:4]}",
    })
    if result.get("numericCode") not in (0, None) and not (result.get("positionId") or result.get("orderId")):
        raise MetaApiError(f"MetaApi rejected the order: {result.get('message', 'unknown error')}"[:300])
    return {
        "ticket": int(result.get("positionId") or result.get("orderId") or 0),
        "symbol": symbol,
        "side": side,
        "volume": normalized,
        "entry": entry,
        "sl": sl or 0.0,
        "tp": tp or 0.0,
        "retcode": int(result.get("numericCode") or 0),
    }


async def op_modify_position(payload: dict) -> dict:
    await ensure_deployed()
    ticket = str(payload["ticket"])
    result = await _request("POST", _client_url("/trade"), json_body={
        "actionType": "POSITION_MODIFY",
        "positionId": ticket,
        "stopLoss": float(payload["sl"]),
        "takeProfit": float(payload["tp"]),
        "magic": MAGIC,
    })
    if result.get("numericCode") not in (0, None):
        raise MetaApiError(f"MetaApi could not modify the position: {result.get('message', 'unknown error')}"[:300])
    return {"ticket": int(ticket), "sl": float(payload["sl"]), "tp": float(payload["tp"])}


async def op_close_position(payload: dict) -> dict:
    await ensure_deployed()
    ticket = str(payload["ticket"])
    rows = await _request("GET", _client_url(f"/positions/{ticket}"))
    position = rows if isinstance(rows, dict) else {}
    symbol = str(position.get("symbol") or "")
    pos_type = str(position.get("type") or "").upper()
    partial = payload.get("volume") is not None
    # MetaApi's /trade expects a market order against the position, not POSITION_CLOSE
    # MetaApi netting accounts close by opposite market order on the symbol (positionId is rejected)
    if partial:
        # POSITION_PARTIAL closes part of the position by its id
        result = await _request("POST", _client_url("/trade"), json_body={
            "actionType": "POSITION_PARTIAL",
            "positionId": str(ticket),
            "volume": float(payload["volume"]),
        })
    else:
        # POSITION_CLOSE_ID closes the whole position by its id (hedging & netting accounts)
        result = await _request("POST", _client_url("/trade"), json_body={
            "actionType": "POSITION_CLOSE_ID",
            "positionId": str(ticket),
        })
    if result.get("numericCode") not in (0, None) and not result.get("positionId") and "completed" not in str(result.get("message", "")).lower():
        raise MetaApiError(f"MetaApi close request failed: {result.get('message', 'unknown error')}"[:300])
    # MetaApi executes close orders asynchronously — the position can linger for up to
    # a couple of minutes after "Request completed". Poll briefly, then report "closing"
    # instead of failing; the deal-sync marks the journal row CLOSED once it fills.
    still_open = False
    if result.get("numericCode") not in (0, None):
        for _ in range(10):
            await asyncio.sleep(1)
            try:
                rows = await _request("GET", _client_url(f"/positions/{ticket}"))
            except MetaApiError:
                rows = {}
            if not rows:
                break
        else:
            try:
                still = await _request("GET", _client_url("/positions"))
            except MetaApiError:
                still = []
            still_open = any(str(p.get("id")) == str(ticket) for p in (still if isinstance(still, list) else []))
    return {"ticket": int(ticket), "volume": float(payload["volume"]) if payload.get("volume") is not None else float(position.get("volume") or 0.0), "price": float(position.get("currentPrice") or 0.0), "retcode": int(result.get("numericCode") or 0), "closing": still_open}


async def _provisioning_account() -> dict:
    data = await _request("GET", _provisioning_url(f"/accounts/{METAAPI_ACCOUNT_ID}"), timeout=10)
    return data if isinstance(data, dict) else {}


async def _trade_mode() -> int:
    """0 = demo, 2 = real (matches MetaTrader account_info().trade_mode)."""
    account = await _provisioning_account()
    return 2 if str(account.get("type", "")).lower() == "real" else 0


def invalidate_caches() -> None:
    global _status_cache, _spec_cache
    _status_cache = None
    _spec_cache = {}


OPERATIONS = {
    "reconnect": op_reconnect,
    "candles": op_candles,
    "quote": op_quote,
    "spec": op_spec,
    "account-info": op_account_info,
    "positions": op_positions,
    "market-book": op_market_book,
    "deal-history": op_deal_history,
    "calc-profit": op_calc_profit,
    "place-order": op_place_order,
    "modify-position": op_modify_position,
    "close-position": op_close_position,
}


async def route(operation: str, payload: dict | None = None) -> Any:
    """Run one bridge operation through MetaApi, matching vps/bridge.py contracts."""
    _require_config()
    handler = OPERATIONS.get(operation)
    if handler is None:
        raise MetaApiError(f"MetaApi engine has no implementation for operation {operation}.")
    try:
        return await handler(payload or {})
    except (MetaApiError, MetaApiNotConfigured) as exc:
        _set_error(str(exc))
        raise
    except (KeyError, TypeError, ValueError) as exc:
        _set_error(f"Invalid MetaApi request payload for {operation}: {exc}")
        raise ValueError(str(exc)) from exc


async def status() -> dict:
    """Health snapshot based on deployment plus a successful terminal data read."""
    global _last_error
    result = {
        "configured": is_configured(),
        "accountId": METAAPI_ACCOUNT_ID or None,
        "state": "not-configured",
        "connected": False,
        "synchronized": False,
        "lastError": _last_error,
    }
    if not is_configured():
        return result
    try:
        account = await get_account_status()
        state = str(account.get("state") or ("DEPLOYED" if account.get("deployed") else "UNDEPLOYED")).upper()
        result["state"] = state
        # Do not infer a terminal connection from DEPLOYED alone. MetaApi's
        # account-information RPC is only available once the terminal is ready.
        if account.get("deployed"):
            info = await _request("GET", _client_url("/account-information"), timeout=10)
            if not isinstance(info, dict) or not {"balance", "equity"}.issubset(info):
                raise MetaApiError("MetaApi terminal is deployed but account information is not synchronized yet.")
            result["connected"] = True
            result["synchronized"] = True
            result["lastError"] = None
            _last_error = None
        else:
            result["lastError"] = str(account.get("message") or "MetaApi account is not deployed.")
    except Exception as exc:  # health endpoints must remain available during provider outages
        result["lastError"] = str(exc)[:300]
        _set_error(str(exc))
    return result
