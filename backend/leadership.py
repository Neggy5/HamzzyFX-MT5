from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator

from .config import REDIS_URL, TRADING_MODE, TRADING_ROLE, VPS_URL, WORKER_QUEUE_ENABLED


_local_leader_lock = asyncio.Lock()


@contextlib.asynccontextmanager
async def execution_leadership() -> AsyncIterator[bool]:
    """Use Redis across hosts; use a process lock only for a single-host setup."""
    if TRADING_MODE == "railway_only":
        yield True
        return
    if not REDIS_URL:
        # Safe fallback only when no external VPS bridge or worker is configured.
        # Provision Redis before running multiple Railway replicas or a separate VPS scanner.
        if TRADING_ROLE == "all" and not VPS_URL and not WORKER_QUEUE_ENABLED:
            if _local_leader_lock.locked():
                yield False
                return
            await _local_leader_lock.acquire()
            try:
                yield True
            finally:
                _local_leader_lock.release()
            return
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
