from __future__ import annotations

import aiosqlite

from . import ai_engine
from .config import DB_PATH

FIRMS = ["FTMO", "FundingPips", "E8", "The5ers", "FundedNext", "Blue Guardian", "TopTier", "Alpha Capital"]


async def list_firms() -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM firm_status ORDER BY firm")
        saved = {row["firm"]: dict(row) async for row in cur}
    return [saved.get(name, {"firm": name, "status": "UNVERIFIED", "summary": "No verified update configured. Check the firm's official rules and recent notices before buying a challenge.", "source_url": None}) for name in FIRMS]


async def set_firm_status(admin_id: int, firm: str, status: str, verified_notes: str, source_url: str = "") -> None:
    if firm not in FIRMS:
        raise ValueError("Firm name is not in the supported list.")
    normalized = status.upper()
    if normalized not in {"HEALTHY", "WARNING", "RISKY", "UNVERIFIED"}:
        raise ValueError("Use Healthy, Warning, Risky, or Unverified.")
    if source_url and not source_url.startswith("https://"):
        raise ValueError("Evidence source URL must use HTTPS.")
    if normalized != "UNVERIFIED" and not source_url:
        raise ValueError("Add an HTTPS evidence URL before assigning a verified firm status.")
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("INSERT INTO firm_status(firm,status,summary,source_url,updated_by,updated_at) VALUES(?,?,?,?,?,CURRENT_TIMESTAMP) ON CONFLICT(firm) DO UPDATE SET status=excluded.status,summary=excluded.summary,source_url=excluded.source_url,updated_by=excluded.updated_by,updated_at=CURRENT_TIMESTAMP", (firm, normalized, verified_notes[:1500], source_url[:500], admin_id))
        await conn.commit()


async def assess_firm(firm: str) -> dict:
    row = next((item for item in await list_firms() if item["firm"].lower() == firm.lower()), None)
    if not row:
        raise ValueError("Firm is not supported by the current Admin list.")
    summary = row["summary"]
    if row["status"] == "UNVERIFIED":
        return {**row, "advice": "Status is unverified. Check the firm's official current rules and independent evidence before paying.", "source_checked": False, "evidence_url_provided": bool(row.get("source_url"))}
    try:
        advice = await ai_engine._request(f"Using only these verified notes, give short cautious English guidance about whether to buy or wait. Do not invent complaints or guarantee safety. Firm: {row['firm']}; status: {row['status']}; evidence notes: {summary}; source: {row.get('source_url')}", system="Use only the provided evidence. Write in professional English. Do not guarantee a firm's safety.", max_tokens=160)
    except RuntimeError:
        advice = f"Admin status: {row['status']}. Review the source and current official rules before paying. AI summary unavailable."
    return {**row, "advice": advice, "source_checked": False, "evidence_url_provided": bool(row.get("source_url"))}

