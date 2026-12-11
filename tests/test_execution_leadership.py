from __future__ import annotations

import asyncio

import pytest

from backend import leadership


def test_single_host_fallback_acquires_local_leadership(monkeypatch):
    monkeypatch.setattr(leadership, "TRADING_MODE", "railway_plus_vps")
    monkeypatch.setattr(leadership, "TRADING_ROLE", "all")
    monkeypatch.setattr(leadership, "REDIS_URL", "")
    monkeypatch.setattr(leadership, "VPS_URL", "")
    monkeypatch.setattr(leadership, "WORKER_QUEUE_ENABLED", False)

    async def run():
        async with leadership.execution_leadership() as leader:
            assert leader is True
            async with leadership.execution_leadership() as second:
                assert second is False

    asyncio.run(run())


def test_external_worker_requires_redis_lease(monkeypatch):
    monkeypatch.setattr(leadership, "TRADING_MODE", "railway_plus_vps")
    monkeypatch.setattr(leadership, "TRADING_ROLE", "all")
    monkeypatch.setattr(leadership, "REDIS_URL", "")
    monkeypatch.setattr(leadership, "VPS_URL", "https://vps.example.invalid")
    monkeypatch.setattr(leadership, "WORKER_QUEUE_ENABLED", False)

    async def run():
        async with leadership.execution_leadership() as leader:
            assert leader is False

    asyncio.run(run())
