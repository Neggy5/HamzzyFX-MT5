from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import urljoin

import httpx

from . import db
from .config import AI_DEFAULTS
from .security import decrypt_secret, encrypt_secret, safe_error


async def settings_for_ai() -> dict:
    settings = await db.get_settings()
    ai = settings.get("ai", {})
    providers = await db.get_setting("ai_providers", {"active_id": None, "items": []})
    active = next((item for item in providers.get("items", []) if item.get("id") == providers.get("active_id") and item.get("enabled", True)), None)
    if active:
        encrypted_provider = await db.get_setting("ai_provider_key:" + active["id"], "")
        provider_key = decrypt_secret(encrypted_provider) if encrypted_provider else ""
        return {"base_url": active["base_url"], "model": active["model"], "enabled": bool(settings.get("features", {}).get("ai_scoring", True) and ai.get("enabled", True) and active.get("enabled", True)), "api_key": provider_key, "key_source": "admin provider: " + active["name"], "provider_id": active["id"], "provider_name": active["name"]}
    encrypted = await db.get_setting("ai_api_key_encrypted", "")
    admin_key = decrypt_secret(encrypted) if encrypted else ""
    return {
        "base_url": ai.get("base_url") or AI_DEFAULTS["base_url"],
        "model": ai.get("model") or AI_DEFAULTS["model"],
        "enabled": bool(settings.get("features", {}).get("ai_scoring", True) and ai.get("enabled", True)),
        "api_key": admin_key or AI_DEFAULTS["api_key"],
        "key_source": "admin" if admin_key else "env" if AI_DEFAULTS["api_key"] else "none",
    }


async def list_providers() -> dict:
    data = await db.get_setting("ai_providers", {"active_id": None, "items": []})
    rows = []
    for item in data.get("items", []):
        encrypted = await db.get_setting("ai_provider_key:" + item["id"], "")
        rows.append({"id": item["id"], "name": item["name"], "base_url": item["base_url"], "model": item["model"], "enabled": bool(item.get("enabled", True)), "key_set": bool(encrypted), "active": item["id"] == data.get("active_id")})
    return {"active_id": data.get("active_id"), "providers": rows}


async def save_provider(payload: dict) -> dict:
    name = str(payload.get("name", "")).strip()[:80]
    base_url = str(payload.get("base_url", "")).strip().rstrip("/")
    model = str(payload.get("model", "")).strip()[:160]
    if not name or not model or not base_url.startswith("https://"):
        raise ValueError("Enter a provider name, model, and HTTPS base URL.")
    data = await db.get_setting("ai_providers", {"active_id": None, "items": []})
    provider_id = str(payload.get("id") or uuid.uuid4())
    item = next((row for row in data["items"] if row["id"] == provider_id), None)
    if item is None:
        item = {"id": provider_id}
        data["items"].append(item)
    key = str(payload.get("api_key") or "").strip()
    encrypted = await db.get_setting("ai_provider_key:" + provider_id, "")
    if not encrypted and not key:
        raise ValueError("Enter this provider's API key in Admin Settings.")
    item.update({"name": name, "base_url": base_url, "model": model, "enabled": bool(payload.get("enabled", True))})
    if key:
        await db.set_setting("ai_provider_key:" + provider_id, encrypt_secret(key))
    if payload.get("activate", True):
        data["active_id"] = provider_id
    await db.set_setting("ai_providers", data)
    return await list_providers()


async def activate_provider(provider_id: str) -> dict:
    data = await db.get_setting("ai_providers", {"active_id": None, "items": []})
    item = next((row for row in data["items"] if row["id"] == provider_id), None)
    if not item or not await db.get_setting("ai_provider_key:" + provider_id, ""):
        raise ValueError("Provider not found or API key is not set.")
    item["enabled"] = True
    data["active_id"] = provider_id
    await db.set_setting("ai_providers", data)
    return await list_providers()


async def set_admin_ai(base_url: str, model: str, api_key: str | None, enabled: bool, clear_key: bool = False) -> dict:
    settings = await db.get_settings()
    base_url = base_url.strip().rstrip("/")
    if not base_url.startswith("https://"):
        raise ValueError("AI Base URL must use HTTPS.")
    if not model.strip():
        raise ValueError("AI Model ID is required.")
    if len(base_url) > 300 or len(model) > 160:
        raise ValueError("AI URL or Model ID is too long.")
    settings["ai"] = {"base_url": base_url, "model": model.strip(), "enabled": bool(enabled)}
    await db.save_settings(settings)
    if clear_key:
        await db.set_setting("ai_api_key_encrypted", "")
    elif api_key and api_key.strip():
        await db.set_setting("ai_api_key_encrypted", encrypt_secret(api_key.strip()))
    cfg = await settings_for_ai()
    return {"base_url": cfg["base_url"], "model": cfg["model"], "enabled": cfg["enabled"], "key_set": bool(cfg["api_key"]), "key_source": cfg["key_source"]}


async def _request(prompt: str, system: str = "Answer in short, clear professional English. Be honest and do not promise trading profits.", max_tokens: int = 400) -> str:
    cfg = await settings_for_ai()
    if not cfg["enabled"]:
        raise RuntimeError("AI is turned off in Admin Settings.")
    if not cfg["api_key"]:
        raise RuntimeError("AI is not configured. Add an API key in Admin Settings.")
    url = urljoin(cfg["base_url"].rstrip("/") + "/", "chat/completions")
    payload = {"model": cfg["model"], "temperature": 0.2, "max_tokens": max_tokens, "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as client:
            response = await client.post(url, headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}, json=payload)
        if response.is_error:
            body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
            raise RuntimeError(safe_error(body.get("error", {}).get("message", f"AI provider returned HTTP {response.status_code}"), [cfg["api_key"]]))
        data = response.json()
        text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("AI provider returned an empty answer.")
        return text.strip()
    except httpx.HTTPError as exc:
        raise RuntimeError("Could not reach the AI provider. Core MT5 analysis remains available.") from exc


async def test_connection() -> dict:
    text = await _request("Reply with only the word OK.", system="Reply with only the word OK.", max_tokens=8)
    if not text:
        raise RuntimeError("AI returned no test response.")
    await db.set_setting("ai_last_test", {"status": "connected", "at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()})
    return {"connected": True, "reply": text[:30]}


async def score_signal(pair: str, side: str, core: dict, candles_by_tf: dict) -> dict:
    cfg = await settings_for_ai()
    if not cfg["enabled"] or not cfg["api_key"]:
        return {"enabled": False, "score": 0, "side": "WAIT", "reason": "AI OFF (80% Score)"}
    prompt = json.dumps({"pair": pair, "core_side": side, "core_score_out_of_80": core["core_score"], "core_context": {"reasons": core["reasons"], "components": core["components"], "patterns": {tf: {k: row.get(k) for k in ("trend", "bos_choch", "liquidity_sweep", "fvg", "pin_bar", "rsi", "atr")} for tf, row in core["timeframes"].items()}, "last_candles": {tf: rows[-8:] for tf, rows in candles_by_tf.items()}}, "instruction": "Do not invent data. Never change the core direction. Give BUY, SELL or WAIT, confidence 0-100, and one short plain-English reason."}, ensure_ascii=False, default=str)
    try:
        raw = await _request(prompt, system='Return a single JSON object only: {"decision":"BUY|SELL|WAIT","confidence":0-100,"reason":"short plain-English explanation"}. You are an additional signal confirmer, not a trade executor.', max_tokens=160)
        match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
        result = json.loads(match.group(0) if match else raw)
        answer_side = result.get("decision", "WAIT")
        if answer_side not in {"BUY", "SELL", "WAIT"}:
            answer_side = "WAIT"
        confidence = max(0.0, min(100.0, float(result.get("confidence", 0))))
        agrees = answer_side == side
        ai_score = round(20 * confidence / 100, 1) if agrees else 0.0
        return {"enabled": True, "side": answer_side, "confidence": confidence, "score": ai_score, "reason": str(result.get("reason", ""))[:220]}
    except (RuntimeError, ValueError, TypeError, json.JSONDecodeError) as exc:
        return {"enabled": False, "score": 0, "side": "WAIT", "reason": "AI OFF (80% Score)", "error": safe_error(exc)}


async def ask_teacher(question: str, language: str = "english") -> str:
    return await _request(f"Explain this trading question in clean, simple English in 3 short sentences, with one practical example. Do not use Pidgin or another language. Question: {question[:1500]}", system="You are a careful trading educator. Use clear professional English, explain risk, and never promise profits.", max_tokens=260)

