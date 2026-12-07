from __future__ import annotations

import hashlib
import hmac
import json

import httpx

from . import db
from .security import decrypt_secret, encrypt_secret


async def provider_keys() -> dict[str, str]:
    saved = await db.get_setting("payment_provider_keys", {})
    return {name: decrypt_secret(saved.get(name, "")) for name in ("stripe_secret", "stripe_webhook_secret")}


async def save_provider_keys(payload: dict) -> dict:
    saved = await db.get_setting("payment_provider_keys", {})
    saved = {name: value for name, value in saved.items() if name in {"stripe_secret", "stripe_webhook_secret"}}
    for name in ("stripe_secret", "stripe_webhook_secret"):
        value = str(payload.get(name, "")).strip()
        if value:
            saved[name] = encrypt_secret(value)
        elif payload.get(f"clear_{name}"):
            saved.pop(name, None)
    await db.set_setting("payment_provider_keys", saved)
    return {name: bool(saved.get(name)) for name in ("stripe_secret", "stripe_webhook_secret")}


async def public_provider_status() -> dict:
    saved = await db.get_setting("payment_provider_keys", {})
    return {name: bool(saved.get(name)) for name in ("stripe_secret", "stripe_webhook_secret")}


async def create_stripe_checkout(payment_id: int, amount: float, currency: str, plan: str, success_url: str, cancel_url: str) -> dict:
    key = (await provider_keys()).get("stripe_secret", "")
    if not key:
        raise ValueError("Admin must configure Stripe Secret Key.")
    if not success_url.startswith("https://") or not cancel_url.startswith("https://"):
        raise ValueError("Stripe checkout requires HTTPS success and cancel URLs.")
    minor_units = int(round(float(amount) * 100))
    if minor_units <= 0 or len(currency) != 3:
        raise ValueError("Plan price or currency is invalid for Stripe.")
    data = {"mode": "payment", "success_url": success_url + ("&" if "?" in success_url else "?") + "stripe_session={CHECKOUT_SESSION_ID}", "cancel_url": cancel_url, "client_reference_id": str(payment_id), "metadata[payment_id]": str(payment_id), "line_items[0][quantity]": "1", "line_items[0][price_data][currency]": currency.lower(), "line_items[0][price_data][unit_amount]": str(minor_units), "line_items[0][price_data][product_data][name]": f"HAMZZYFX {plan} Workspace"}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post("https://api.stripe.com/v1/checkout/sessions", data=data, auth=(key, ""))
        response.raise_for_status()
        result = response.json()
    return {"checkout_url": str(result.get("url", "")), "session_id": str(result.get("id", "")), "payment_id": payment_id}


async def verify_stripe_webhook(body: bytes, signature: str) -> dict | None:
    secret = (await provider_keys()).get("stripe_webhook_secret", "")
    if not secret or not signature:
        return None
    parts = {}
    for item in signature.split(","):
        if "=" in item:
            key, value = item.split("=", 1)
            parts.setdefault(key, []).append(value)
    try:
        timestamp = parts.get("t", [""])[0]
        if abs(int(__import__("time").time()) - int(timestamp)) > 300:
            return None
    except (ValueError, TypeError):
        return None
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(digest, candidate) for candidate in parts.get("v1", [])):
        return None
    try:
        event = json.loads(body)
        obj = event.get("data", {}).get("object", {})
        payment_id = int((obj.get("metadata") or {}).get("payment_id") or obj.get("client_reference_id") or 0)
        return {"event": event.get("type"), "payment_id": payment_id, "session_id": str(obj.get("id", "")), "paid": event.get("type") == "checkout.session.completed" and obj.get("payment_status") == "paid", "amount": float(obj.get("amount_total", 0)) / 100, "currency": str(obj.get("currency", "")).upper()}
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


async def verify_stripe_session(session_id: str) -> dict:
    key = (await provider_keys()).get("stripe_secret", "")
    if not key:
        raise ValueError("Stripe Secret Key is not configured.")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(f"https://api.stripe.com/v1/checkout/sessions/{session_id}", auth=(key, ""))
        response.raise_for_status()
        result = response.json()
    return {"id": str(result.get("id", "")), "payment_status": str(result.get("payment_status", "")), "payment_id": int((result.get("metadata") or {}).get("payment_id") or result.get("client_reference_id") or 0), "amount": float(result.get("amount_total", 0)) / 100, "currency": str(result.get("currency", "")).upper()}
