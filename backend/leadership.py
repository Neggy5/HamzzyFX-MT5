from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator

from .config import REDIS_URL, TRADING_MODE


@contextlib.asynccontextmanager
async def execution_leadership() -> AsyncIterator[bool]:
    """Use a renewable Redis lease when the scanner may run on multiple hosts."""
    if TRADING_MODE == "railway_only":
        yield True
        return
    if not REDIS_URL:
        yield False
        return
    try:
        from redis.asyncio import Redis
    except ImportError:
        yield False
        return
    client = Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=3, socket_timeout=3)
    key = "hamzzyfx:mt5:execution-leader"
    owner = uuid.uuid4().hex
    try:
        acquired = await client.set(key, owner, ex=120, nx=True)
    except Exception:
        await client.aclose()
        yield False
        return
    if not acquired:
        await client.aclose()
        yield False
        return

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(30)
            await client.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], 120) else return 0 end", 1, key, owner)

    task = asyncio.create_task(heartbeat())
    try:
        yield True
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        try:
            await client.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end", 1, key, owner)
        finally:
            await client.aclose()
