from __future__ import annotations

import json

import httpx
import pytest

from backend import config, metaapi_engine, mt5_engine


class MetaApiMock:
    """Route-based fake for the MetaApi REST surface (no real network)."""

    def __init__(self):
        self.calls: list[tuple[str, str, object]] = []
        self.account_status = {"deployed": True, "connected": True, "synchronized": True, "state": "DEPLOYED"}
        self.account = {"login": 1234567, "type": "cloud", "server": "Demo-Server", "state": "DEPLOYED"}
        self.info = {"login": 1234567, "broker": "Demo-Server", "currency": "USD", "balance": 10000.0, "equity": 10150.0, "margin": 100.0, "freeMargin": 9900.0, "leverage": 100}
        self.spec = {"symbol": "XAUUSD", "digits": 2, "point": 0.01, "minVolume": 0.01, "maxVolume": 50, "volumeStep": 0.01, "stopsLevel": 20, "tickValue": 1.0, "tickSize": 0.01}
        self.price = {"symbol": "XAUUSD", "time": "2026-12-10T09:30:00.000Z", "bid": 2100.50, "ask": 2100.90}
        self.positions = []
        self.trade_result = {"stringCode": "TRADE_RETCODE_DONE", "numericCode": 0, "orderId": "900", "positionId": "901"}
        self.candles = [{"time": "2026-12-10T09:00:00.000Z", "open": 2099.0, "high": 2101.0, "low": 2098.5, "close": 2100.5, "tickVolume": 1234}]
        self.deals = [{"id": "77", "orderId": "901", "positionId": "901", "symbol": "XAUUSD", "type": "DEAL_TYPE_BUY", "entryType": "DEAL_ENTRY_IN", "volume": 0.1, "price": 2100.9, "profit": 0.0, "commission": -0.2, "swap": 0.0, "time": "2026-12-10T09:30:00.000Z", "magic": 744368, "comment": "HamzzyFX-PROP"}]

    def transport(self) -> httpx.MockTransport:
        outer = self

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content) if request.content else None
            outer.calls.append((request.method, request.url.path, body))
            path = request.url.path
            json_response = {}
            if path.endswith(f"/accounts/{config.METAAPI_ACCOUNT_ID}") and request.method == "GET":
                json_response = outer.account
            elif path.endswith("/status"):
                return httpx.Response(404, json={"message": "Not Found"})
            elif path.endswith("/deploy"):
                outer.account_status["deployed"] = True
                outer.account["state"] = "DEPLOYED"
                json_response = outer.account_status
            elif path.endswith("/account-information"):
                json_response = outer.info
            elif "/specification" in path:
                json_response = outer.spec
            elif "/current-price" in path:
                json_response = outer.price
            elif "/candles" in path:
                json_response = outer.candles
            elif "/history-deals/" in path:
                json_response = outer.deals
            elif path.endswith("/positions"):
                json_response = outer.positions
            elif "/positions/" in path:
                json_response = outer.positions[0] if outer.positions else {}
            elif path.endswith("/trade"):
                json_response = outer.trade_result
            return httpx.Response(200, json=json_response)

        return httpx.MockTransport(handler)


@pytest.fixture()
def mock_metaapi(monkeypatch):
    mock = MetaApiMock()
    monkeypatch.setattr(config, "METAAPI_TOKEN", "test-jwt-token")
    monkeypatch.setattr(config, "METAAPI_ACCOUNT_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(config, "METAAPI_REGION", "new-york")
    monkeypatch.setattr(metaapi_engine, "METAAPI_TOKEN", "test-jwt-token")
    monkeypatch.setattr(metaapi_engine, "METAAPI_ACCOUNT_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(metaapi_engine, "METAAPI_REGION", "new-york")
    monkeypatch.setattr(metaapi_engine, "_status_cache", None)
    monkeypatch.setattr(metaapi_engine, "_spec_cache", {})
    metaapi_engine.set_transport(mock.transport())
    try:
        yield mock
    finally:
        metaapi_engine.set_transport(None)
        metaapi_engine.invalidate_caches()


def test_candles_operation_maps_candle_fields(mock_metaapi):
    candles = metaapi_engine.route("candles", {"pair": "XAUUSD", "timeframe": "1h", "count": 100, "settings": {}})
    result = _run(candles)
    assert result[0]["time"] == int(__import__("datetime").datetime.fromisoformat("2026-12-10T09:00:00+00:00").timestamp())
    assert result[0]["open"] == 2099.0 and result[0]["volume"] == 1234.0
    assert any(path.endswith("/candles") and "timeframes/1h" in path for _, path, _ in mock_metaapi.calls)


def test_candles_symbol_map_is_applied(mock_metaapi):
    _run(metaapi_engine.route("candles", {"pair": "USOIL", "timeframe": "5m", "count": 100, "settings": {"symbol_map": {"USOIL": "WTIUSD"}}}))
    assert any("symbols/WTIUSD" in path for _, path, _ in mock_metaapi.calls)


def test_place_order_builds_rpc_trade_request(mock_metaapi):
    result = _run(metaapi_engine.route("place-order", {"pair": "XAUUSD", "side": "BUY", "volume": 0.2, "sl": 2095.0, "tp": 2120.0, "mode": "PROP", "settings": {}}))
    assert result["ticket"] == 901 and result["entry"] == 2100.90 and result["volume"] == 0.2
    method, path, body = [call for call in mock_metaapi.calls if call[1].endswith("/trade")][0]
    assert method == "POST" and body["actionType"] == "ORDER_TYPE_BUY" and body["symbol"] == "XAUUSD"
    assert body["volume"] == 0.2 and body["stopLoss"] == 2095.0 and body["takeProfit"] == 2120.0


def test_place_order_rejects_real_mode_on_demo_account(mock_metaapi):
    with pytest.raises(RuntimeError, match="live MT5 account"):
        _run(metaapi_engine.route("place-order", {"pair": "XAUUSD", "side": "BUY", "volume": 0.1, "sl": 0.0, "tp": 0.0, "mode": "REAL", "settings": {}}))


def test_positions_operation_normalizes_metaapi_positions(mock_metaapi):
    mock_metaapi.positions = [{"id": "46648037", "type": "POSITION_TYPE_BUY", "symbol": "AUDNZD", "time": "2020-04-17T04:30:03.223Z", "openPrice": 1.05782, "currentPrice": 1.05307, "stopLoss": 0.99876, "volume": 0.1, "swap": -0.5, "profit": -28.47, "magic": 1000}]
    result = _run(metaapi_engine.route("positions", {}))
    assert result[0]["ticket"] == 46648037 and result[0]["identifier"] == 46648037
    assert result[0]["type"] == "BUY" and result[0]["price_open"] == 1.05782 and result[0]["sl"] == 0.99876


def test_routing_positions_via_mt5_engine_remote_request(mock_metaapi, monkeypatch):
    monkeypatch.setattr(mt5_engine, "WORKER_QUEUE_ENABLED", False)
    result = _run(mt5_engine._remote_request("positions"))
    assert isinstance(result, list)
    assert any(path.endswith("/positions") for _, path, _ in mock_metaapi.calls)


def test_unconfigured_engine_falls_back_to_vps_bridge(monkeypatch):
    monkeypatch.setattr(metaapi_engine, "METAAPI_TOKEN", "")
    monkeypatch.setattr(metaapi_engine, "METAAPI_ACCOUNT_ID", "")
    monkeypatch.setattr(mt5_engine, "WORKER_QUEUE_ENABLED", False)
    monkeypatch.setattr(mt5_engine, "VPS_URL", "")
    with pytest.raises(RuntimeError, match="VPS_URL or VPS_API_KEY is missing"):
        _run(mt5_engine._remote_request("positions"))


def test_calc_profit_computed_locally_from_spec(mock_metaapi):
    result = _run(metaapi_engine.route("calc-profit", {"side": "BUY", "pair": "XAUUSD", "volume": 0.5, "entry": 2100.0, "close": 2102.0, "settings": {}}))
    assert result == pytest.approx(100.0)  # 2.0 / 0.01 tickSize * 1.0 tickValue * 0.5 lots


def test_close_position_uses_full_close_action(mock_metaapi):
    mock_metaapi.positions = [{"id": "901", "symbol": "XAUUSD", "volume": 0.2, "currentPrice": 2101.0}]
    result = _run(metaapi_engine.route("close-position", {"ticket": 901}))
    _, _, body = [call for call in mock_metaapi.calls if call[1].endswith("/trade")][0]
    assert body["actionType"] == "POSITION_CLOSE_ID" and body["positionId"] == "901"
    assert result["volume"] == 0.2


def test_status_reports_state_and_error(mock_metaapi):
    result = _run(metaapi_engine.status())
    assert result["configured"] is True
    assert result["accountId"] == config.METAAPI_ACCOUNT_ID
    assert result["connected"] is True and result["synchronized"] is True
    assert result["state"] == "DEPLOYED"
    paths = [path for _, path, _ in mock_metaapi.calls]
    assert any(path.endswith(f"/accounts/{config.METAAPI_ACCOUNT_ID}") for path in paths)
    assert any(path.endswith("/account-information") for path in paths)
    assert not any(path.endswith("/status") for path in paths)


def test_status_reports_not_configured(monkeypatch):
    monkeypatch.setattr(metaapi_engine, "METAAPI_TOKEN", "")
    monkeypatch.setattr(metaapi_engine, "METAAPI_ACCOUNT_ID", "")
    result = _run(metaapi_engine.status())
    assert result["configured"] is False and result["state"] == "not-configured"


def test_deploy_is_requested_when_account_undeployed(mock_metaapi):
    mock_metaapi.account_status = {"deployed": False, "connected": False, "synchronized": False}
    mock_metaapi.account["state"] = "UNDEPLOYED"
    _run(metaapi_engine.route("positions", {}))
    assert any(path.endswith("/deploy") and method == "POST" for method, path, _ in mock_metaapi.calls)


def _run(awaitable):
    import asyncio
    return asyncio.run(awaitable)
