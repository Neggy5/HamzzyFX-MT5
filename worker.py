from __future__ import annotations

import asyncio
import os
import socket
import sys
import time
import uuid
from pathlib import Path

from dotenv import load_dotenv
import httpx


async def run() -> None:
    load_dotenv(Path(__file__).resolve().parent / "worker" / ".env")
    api_url = os.getenv("WORKER_API_URL", "").strip().rstrip("/")
    api_key = os.getenv("WORKER_API_KEY", "").strip()
    if not api_url.startswith("https://") or not api_key:
        raise RuntimeError("Set WORKER_API_URL to the Railway HTTPS URL and WORKER_API_KEY to the same private key configured on Railway.")
    os.environ.setdefault("TRADING_MODE", "railway_plus_vps")
    os.environ.setdefault("TRADING_ROLE", "bridge")
    from backend.worker_executor import execute
    worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    headers = {"Authorization": f"Bearer {api_key}"}
    print(f"HAMZZYFX Windows MT5 Worker started: {worker_id}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15)) as client:
        while True:
            try:
                response = await client.post(f"{api_url}/api/worker/jobs/claim", json={"worker_id": worker_id}, headers=headers)
                response.raise_for_status()
                job = response.json().get("job")
                if not job:
                    await asyncio.sleep(1)
                    continue
                try:
                    result = await execute(job["operation"], job.get("payload", {}), job["credentials"])
                    completion = {"ok": True, "result": result}
                except Exception as exc:
                    completion = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
                done = await client.post(f"{api_url}/api/worker/jobs/{job['job_id']}/complete", json=completion, headers=headers)
                done.raise_for_status()
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                print(f"Worker connection/request error: {type(exc).__name__}")
                await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit(0)
