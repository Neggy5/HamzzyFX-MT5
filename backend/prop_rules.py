from __future__ import annotations

import json
from datetime import datetime, timezone

import aiosqlite

from . import db


def _rule(target=None, daily=None, maximum=None, max_type="static", consistency=None, news_before=0, news_after=0, news_action="block", risk_cap=None, payout_gap=0, payout_profitable_days=0, payout_min=0, payout_auto_hours=None, reset_hour=0, reset_tz="UTC", notes=""):
    return {"target_pct": target, "daily_loss_pct": daily, "max_loss_pct": maximum, "max_loss_type": max_type, "consistency_pct": consistency, "news_before_minutes": news_before, "news_after_minutes": news_after, "news_action": news_action, "trade_idea_risk_pct": risk_cap, "payout_gap_days": payout_gap, "payout_profitable_days": payout_profitable_days, "payout_minimum": payout_min, "payout_auto_hours": payout_auto_hours, "activation_fee": None, "daily_reset_hour": reset_hour, "daily_reset_timezone": reset_tz, "hedging_allowed": False, "notes": notes}


SEED_RULES = [
    ("NYS", "Two Step", "Phase 1", _rule(8, 5, 10, notes="User-supplied NYS rule set; recheck the firm's current terms."), ""),
    ("NYS", "Two Step", "Phase 2", _rule(5, 5, 10, notes="User-supplied NYS rule set; daily loss resets at 21:00 UTC."), ""),
    ("NYS", "Two Step", "Funded", _rule(None, 5, 10, news_before=30, news_after=30, notes="User-supplied NYS funded rules."), ""),
    ("NYS", "One Rule One Step", "Phase 1", _rule(8, None, 4, "trailing", notes="User-supplied NYS rule set."), ""),
    ("NYS", "One Rule One Step", "Funded", _rule(None, None, 4, "static", news_before=15, news_action="close_before", notes="User-supplied NYS funded rules."), ""),
    ("NYS", "One Rule Two Step", "Phase 1", _rule(6, None, 4, "trailing", notes="User-supplied NYS rule set."), ""),
    ("NYS", "One Rule Two Step", "Phase 2", _rule(4, None, 4, "trailing", notes="User-supplied NYS rule set."), ""),
    ("NYS", "One Rule Two Step", "Funded", _rule(None, None, 4, "trailing", news_before=30, news_after=30, notes="User-supplied NYS funded rules."), ""),
    ("NYS", "One Trade", "Phase 1", _rule(10, 3, 6, notes="User-supplied NYS rule set."), ""),
    ("NYS", "One Trade", "Funded", _rule(None, 3, 6, consistency=30, risk_cap=2, payout_gap=7, notes="Last day and last trade must both be profitable."), ""),
    ("NYS", "Flash", "Phase 1", _rule(6, 4, None, "eod_trailing", notes="User-supplied NYS rule set."), ""),
    ("NYS", "Flash", "Funded", _rule(None, 4, None, "eod_trailing", consistency=30, news_before=10, news_after=10, risk_cap=2, notes="User-supplied NYS funded rules."), ""),
    ("NYS", "Instant", "Funded", _rule(None, 3, 5, "trailing", consistency=15, payout_profitable_days=7, notes="First payout needs 7 profitable days in 30; following requests need 5."), ""),
    ("FTMO", "2-Step", "Phase 1", _rule(10, 5, 10, reset_hour=0, reset_tz="Europe/Prague", notes="Official 2-Step objectives."), "https://ftmo.com/en/2-step-challenge/"),
    ("FTMO", "2-Step", "Phase 2", _rule(5, 5, 10, reset_hour=0, reset_tz="Europe/Prague", notes="Official 2-Step objectives."), "https://ftmo.com/en/trading-objectives/"),
    ("FTMO", "2-Step", "Funded", _rule(None, 5, 10, news_before=2, news_after=2, reset_hour=0, reset_tz="Europe/Prague", notes="News restriction depends on FTMO Account type; verify Standard/Swing terms."), "https://ftmo.com/en/trading-objectives/"),
    ("FundingPips", "2-Step Standard", "Phase 1", _rule(8, 5, 10, reset_hour=0, reset_tz="Europe/Prague", notes="Official 2-Step Standard. Daily loss setting may be 3% or 5% per purchased configuration."), "https://help.fundingpips.com/hc/en-us/articles/34501809112081-2-Step-Standard"),
    ("FundingPips", "2-Step Standard", "Phase 2", _rule(5, 5, 10, reset_hour=0, reset_tz="Europe/Prague", notes="Official 2-Step Standard. Daily loss setting may be 3% or 5% per purchased configuration."), "https://help.fundingpips.com/hc/en-us/articles/34501809112081-2-Step-Standard"),
    ("The5ers", "High Stakes", "Phase 1", _rule(10, 5, 10, consistency=None, notes="Official High Stakes overview; verify size-specific option in firm dashboard."), "https://the5ers.com/high-stakes/"),
    ("The5ers", "High Stakes", "Phase 2", _rule(5, 5, 10, notes="Official High Stakes overview; verify size-specific option in firm dashboard."), "https://the5ers.com/high-stakes/"),
    ("The5ers", "High Stakes", "Funded", _rule(None, 5, 10, news_before=2, news_after=2, payout_gap=14, notes="Official news window and biweekly payout cadence; account-specific payout limits apply."), "https://www.the5ers.com/faqs/what-are-the-general-rules-for-the-high-stakes-program/"),
    ("E8 Markets", "E8 One", "Phase 1", _rule(6, 4, 4, "trailing", notes="Official E8 One preset; daily drawdown customizable and max drawdown dynamic."), "https://help.e8markets.com/en/articles/11775980-e8-one"),
    ("E8 Markets", "E8 One", "Funded", _rule(None, 4, 4, "trailing", consistency=40, news_before=30, news_after=30, notes="40% best-day and news restrictions vary by market/account stage; configure to match the user's purchased account."), "https://help.e8markets.com/en/articles/13106558-all-product-overviews-e8-one-vs-e8-zero-vs-e8-pro-vs-e8-signature-vs-e8-classic"),
]

for _index, (_firm, _plan, _phase, _rules, _source) in enumerate(SEED_RULES):
    if _firm == "NYS":
        extra = {"daily_reset_hour": 21, "daily_reset_timezone": "UTC"}
        if _phase == "Funded":
            extra.update({"activation_fee": 129, "payout_minimum": 50, "payout_auto_hours": 24})
        SEED_RULES[_index] = (_firm, _plan, _phase, {**_rules, **extra}, _source)


async def ensure_seed_rules() -> None:
    async with aiosqlite.connect(db.DB_PATH) as conn:
        for firm, plan, phase, rules, source in SEED_RULES:
            await conn.execute("INSERT OR IGNORE INTO prop_rule_templates(firm,plan,phase,rules,source_url,verified,updated_at) VALUES(?,?,?,?,?,?,?)", (firm, plan, phase, json.dumps(rules), source, int(bool(source)), datetime.now(timezone.utc).isoformat()))
        await conn.commit()


async def list_rules() -> list[dict]:
    async with aiosqlite.connect(db.DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute("SELECT firm,plan,phase,rules,source_url,verified,updated_at FROM prop_rule_templates ORDER BY firm,plan,phase") as cur:
            return [{**dict(row), "rules": json.loads(row["rules"])} async for row in cur]


async def get_rule(firm: str, plan: str, phase: str) -> dict | None:
    async with aiosqlite.connect(db.DB_PATH) as conn:
        async with conn.execute("SELECT rules,source_url,verified FROM prop_rule_templates WHERE firm=? AND plan=? AND phase=?", (firm, plan, phase)) as cur:
            row = await cur.fetchone()
    if not row:
        return None
    return {**json.loads(row[0]), "source_url": row[1], "verified": bool(row[2]), "firm": firm, "plan": plan, "phase": phase}


async def save_rule(admin_id: int, firm: str, plan: str, phase: str, rules: dict, source_url: str = "", verified: bool = False) -> None:
    if not firm.strip() or not plan.strip() or phase not in {"Phase 1", "Phase 2", "Funded"}:
        raise ValueError("Choose a firm, plan, and supported phase.")
    if source_url and not source_url.startswith("https://"):
        raise ValueError("Rule evidence URL must use HTTPS.")
    for key in ("daily_loss_pct", "max_loss_pct", "target_pct", "consistency_pct", "trade_idea_risk_pct"):
        value = rules.get(key)
        if value is not None and (not isinstance(value, (int, float)) or not 0 <= float(value) <= 100):
            raise ValueError(f"{key} must be a percentage from 0 to 100 or null.")
    if rules.get("max_loss_type") not in {"static", "fixed", "trailing", "eod_trailing"}:
        raise ValueError("max_loss_type must be static, fixed, trailing, or eod_trailing.")
    rules = {**_rule(), **rules, "hedging_allowed": False}
    async with aiosqlite.connect(db.DB_PATH) as conn:
        await conn.execute("INSERT INTO prop_rule_templates(firm,plan,phase,rules,source_url,verified,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(firm,plan,phase) DO UPDATE SET rules=excluded.rules,source_url=excluded.source_url,verified=excluded.verified,updated_at=excluded.updated_at", (firm.strip()[:80], plan.strip()[:80], phase, json.dumps(rules), source_url[:500], int(verified), datetime.now(timezone.utc).isoformat()))
        await conn.commit()
    await db.audit(admin_id, "prop_rule_template_saved", {"firm": firm[:80], "plan": plan[:80], "phase": phase, "verified": bool(verified), "source_url": source_url[:500]})
