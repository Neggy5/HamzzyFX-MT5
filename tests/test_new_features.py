from __future__ import annotations

import asyncio

from backend import copy_trader


def test_copy_trader_follow_roundtrip(monkeypatch):
    store: dict = {"copy_trading": {"enabled": False, "followers": []}}

    async def get_setting(key, default=None):
        return store.get(key, default)

    async def set_setting(key, value):
        store[key] = value

    monkeypatch.setattr(copy_trader.db, "get_setting", get_setting)
    monkeypatch.setattr(copy_trader.db, "set_setting", set_setting)

    async def run():
        on = await copy_trader.follow(111, True)
        off = await copy_trader.follow(111, False)
        return on, off

    on, off = asyncio.run(run())
    assert on["following"] is True and on["follower_count"] == 1
    assert off["following"] is False and off["follower_count"] == 0


def test_copy_trader_mirror_skipped_when_disabled(monkeypatch):
    async def get_setting(key, default=None):
        return {"enabled": False, "followers": [1]} if key == "copy_trading" else default

    async def fake_get_settings():
        return {"pairs": ["EURUSD"]}

    monkeypatch.setattr(copy_trader.db, "get_setting", get_setting)
    monkeypatch.setattr(copy_trader.db, "get_settings", fake_get_settings)
    result = asyncio.run(copy_trader.mirror_trade({"pair": "EURUSD", "side": "BUY", "volume": 0.01}))
    assert result == {"skipped": "copy trading is off"}
