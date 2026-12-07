from __future__ import annotations

import asyncio
import hashlib
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import aiosqlite
import httpx

from . import ai_engine, db
from .config import DB_PATH, FINNHUB_API_KEY
from .security import decrypt_secret, encrypt_secret

_finnhub_lock = asyncio.Lock()
_last_finnhub_fetch = 0.0
_last_finnhub_error = ""
_consecutive_finnhub_failures = 0
_active_provider = "finnhub"
_finnhub_configured = bool(FINNHUB_API_KEY)
_latest_calendar_ok = False
FINNHUB_NEWS_URLS = ("https://finnhub.io/api/v1/news?category=general", "https://finnhub.io/api/v1/news?category=forex")
FAIRECONOMY_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.xml"


async def _news_config() -> dict:
    saved = await db.get_setting("news_api_settings", {})
    primary = decrypt_secret(saved.get("finnhub_key", "")) or FINNHUB_API_KEY
    backup = decrypt_secret(saved.get("backup_key", ""))
    return {"primary": primary, "backup": backup, "backup_source": saved.get("backup_source", "faireconomy"), "refresh_minutes": max(1, min(int(saved.get("refresh_minutes", 2)), 60)), "last_test": await db.get_setting("news_api_last_test", None)}


async def admin_news_settings() -> dict:
    cfg = await _news_config()
    primary = cfg["primary"]
    backup = cfg["backup"]
    return {"primary_set": bool(primary), "primary_masked": "****" + primary[-4:] if primary else "", "backup_set": bool(backup), "backup_masked": "****" + backup[-4:] if backup else "", "backup_source": cfg["backup_source"], "refresh_minutes": cfg["refresh_minutes"], "fail_mode": "FAIL OPEN", "provider": _active_provider, "consecutive_failures": _consecutive_finnhub_failures, "last_error": _last_finnhub_error, "last_test": cfg["last_test"]}


async def save_admin_news_settings(payload: dict) -> dict:
    old = await db.get_setting("news_api_settings", {})
    primary = str(payload.get("finnhub_key", "")).strip() or decrypt_secret(old.get("finnhub_key", ""))
    backup = str(payload.get("backup_key", "")).strip() or decrypt_secret(old.get("backup_key", ""))
    if payload.get("clear_primary"):
        primary = ""
    if payload.get("clear_backup"):
        backup = ""
    source = str(payload.get("backup_source", old.get("backup_source", "faireconomy"))).lower()
    if source not in {"finnhub", "faireconomy"}:
        raise ValueError("Supported backup sources are Finnhub and Faireconomy RSS.")
    interval = int(payload.get("refresh_minutes", old.get("refresh_minutes", 2)))
    if interval < 1 or interval > 60:
        raise ValueError("News refresh interval must be from 1 to 60 minutes.")
    saved = {"finnhub_key": encrypt_secret(primary) if primary else "", "backup_key": encrypt_secret(backup) if backup else "", "backup_source": source, "refresh_minutes": interval}
    await db.set_setting("news_api_settings", saved)
    await db.audit(int(payload.get("actor_id", 0)), "news_api_settings_saved", {"primary_set": bool(primary), "backup_set": bool(backup), "backup_source": source, "refresh_minutes": interval})
    return await admin_news_settings()


async def test_news_connection() -> dict:
    cfg = await _news_config()
    key = cfg["primary"]
    if not key:
        result = {"ok": False, "message": "Finnhub key missing, news block will not work."}
    else:
        try:
            async with httpx.AsyncClient(timeout=12, headers={"X-Finnhub-Token": key}) as client:
                response = await client.get(FINNHUB_NEWS_URLS[0])
                response.raise_for_status()
                if not isinstance(response.json(), list):
                    raise ValueError("Unexpected Finnhub response.")
            result = {"ok": True, "message": "Connected - Finnhub free headlines"}
        except (httpx.HTTPError, ValueError):
            result = {"ok": False, "message": "Invalid key or Finnhub unavailable. Check the key on finnhub.io."}
    state = {**result, "at": datetime.now(timezone.utc).isoformat()}
    await db.set_setting("news_api_last_test", state)
    return state


def _country_currency(country: str) -> str:
    return {"US":"USD", "UNITED STATES":"USD", "UNITED STATES OF AMERICA":"USD", "EUROZONE":"EUR", "EURO ZONE":"EUR", "EU":"EUR", "UK":"GBP", "UNITED KINGDOM":"GBP", "JAPAN":"JPY", "JP":"JPY", "USD":"USD", "EUR":"EUR", "GBP":"GBP", "JPY":"JPY"}.get(country.upper().strip(), "")


def _rss_events(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    events = []
    for node in root.iter():
        fields = {child.tag.rsplit("}", 1)[-1].lower(): (child.text or "").strip() for child in node}
        title = fields.get("title") or fields.get("event")
        country = fields.get("country", "")
        impact = fields.get("impact", "").lower()
        date = fields.get("date", "")
        time_value = fields.get("time", "")
        currency = _country_currency(country)
        if not title or not currency or "high" not in impact or not date or not time_value or time_value.lower() in {"all day", "tentative", ""}:
            continue
        parsed = None
        for fmt in ("%m-%d-%Y %H:%M", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M", "%m-%d-%Y %I:%M%p", "%m-%d-%Y %I:%M %p", "%Y-%m-%d %I:%M%p", "%Y-%m-%d %I:%M %p"):
            try:
                parsed = datetime.strptime(f"{date} {time_value}", fmt).replace(tzinfo=timezone.utc)
                break
            except ValueError:
                pass
        if parsed and parsed >= datetime.now(timezone.utc) - timedelta(hours=1):
            events.append({"title": title, "currency": currency, "impact": "HIGH", "event_at": parsed.isoformat()})
    return events


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def add_event(actor_id: int, title: str, currency: str, impact: str, event_at: str, source: str = "admin", actual: str = "", forecast: str = "") -> int:
    if impact.upper() not in {"LOW", "MEDIUM", "HIGH"}:
        raise ValueError("Impact must be Low, Medium, or High.")
    when = _parse_time(event_at).astimezone(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as conn:
        if source.startswith("finnhub"):
            async with conn.execute("SELECT id FROM news_events WHERE source=? AND title=? AND currency=? AND event_at=? LIMIT 1", (source, title[:200], currency.upper()[:8], when)) as cur:
                existing = await cur.fetchone()
            if existing:
                return int(existing[0])
        cur = await conn.execute("INSERT INTO news_events(title,currency,impact,event_at,source,actual,forecast,created_by) VALUES(?,?,?,?,?,?,?,?)", (title[:200], currency.upper()[:8], impact.upper(), when, source[:100], actual[:80], forecast[:80], actor_id))
        await conn.commit()
        return int(cur.lastrowid)


async def refresh_finnhub_news(force: bool = False) -> dict:
    """Refresh free Finnhub headlines plus the free Faireconomy event calendar."""
    global _last_finnhub_fetch, _last_finnhub_error, _consecutive_finnhub_failures, _active_provider, _finnhub_configured, _latest_calendar_ok
    cfg = await _news_config()
    _finnhub_configured = bool(cfg["primary"] or cfg["backup"])
    async with _finnhub_lock:
        now_mono = asyncio.get_running_loop().time()
        interval = cfg["refresh_minutes"] * 60
        if not force and now_mono - _last_finnhub_fetch < interval - 5:
            return {"enabled": True, "added": 0, "error": _last_finnhub_error}
        _last_finnhub_fetch = now_mono
        added = 0
        errors = []
        successful_key = ""
        keys = [cfg["primary"]]
        if cfg["backup"] and cfg["backup_source"] == "finnhub" and (_consecutive_finnhub_failures >= 3 or not cfg["primary"]):
            keys = [cfg["backup"], cfg["primary"]]
        for key in filter(None, keys):
            try:
                async with httpx.AsyncClient(timeout=15, headers={"X-Finnhub-Token": key}) as client:
                    articles = []
                    for url in FINNHUB_NEWS_URLS:
                        response = await client.get(url)
                        response.raise_for_status()
                        payload = response.json()
                        if not isinstance(payload, list):
                            raise ValueError("Finnhub news response was not a list.")
                        for item in payload[:150]:
                            try:
                                headline = str(item.get("headline", "")).strip()
                                published = int(item.get("datetime", 0))
                                article_url = str(item.get("url", "")).strip()
                                if not headline or published <= 0:
                                    continue
                                article_id = str(item.get("id") or hashlib.sha256(f"{article_url}:{published}:{headline}".encode()).hexdigest())
                                articles.append({"article_id": article_id, "headline": headline, "source": item.get("source", "Finnhub"), "published_at": published, "summary": item.get("summary", ""), "url": article_url, "category": item.get("category", "general")})
                            except (ValueError, TypeError):
                                continue
                    added += await db.upsert_news_articles(articles)
                    successful_key = key
                    break
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                errors.append(type(exc).__name__)
        calendar_ok = False
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(FAIRECONOMY_URL)
                response.raise_for_status()
                events = _rss_events(response.text)
            for item in events:
                await add_event(0, item["title"], item["currency"], item["impact"], item["event_at"], "faireconomy-rss")
            calendar_ok = True
        except (httpx.HTTPError, ET.ParseError, ValueError, TypeError):
            errors.append("FaireconomyUnavailable")
        _latest_calendar_ok = calendar_ok
        if successful_key:
            _consecutive_finnhub_failures = 0
            _active_provider = "finnhub-backup" if successful_key == cfg["backup"] and successful_key != cfg["primary"] else "finnhub"
        else:
            _consecutive_finnhub_failures += 1
        if calendar_ok:
            await db.set_setting("news_calendar_last_success_at", datetime.now(timezone.utc).isoformat())
        if successful_key or calendar_ok:
            _last_finnhub_error = "" if successful_key else ("Finnhub key missing, news block will rely on the free calendar." if not cfg["primary"] else "Finnhub headlines unavailable; using the free calendar.")
            return {"enabled": bool(successful_key), "added": added, "error": _last_finnhub_error, "calendar_available": calendar_ok, "warning": _last_finnhub_error, "backup_active": _active_provider == "finnhub-backup"}
        _last_finnhub_error = "News feed unavailable, trading with caution."
        return {"enabled": False, "added": added, "error": _last_finnhub_error, "warning": _last_finnhub_error}


def finnhub_status() -> dict:
    return {"configured": _finnhub_configured, "last_error": _last_finnhub_error}


async def get_events(hours: int = 48, currencies: list[str] | None = None) -> list[dict]:
    start = datetime.now(timezone.utc).isoformat()
    end = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM news_events WHERE event_at>=? AND event_at<=? ORDER BY event_at", (start, end))
        events = [dict(row) async for row in cur]
    if currencies:
        allowed = {x.upper() for x in currencies}
        events = [e for e in events if e["currency"] in allowed]
    return events


async def import_configured_feed() -> int:
    settings = await db.get_settings()
    url = settings.get("market_data", {}).get("news_url", "").strip()
    if not url:
        return 0
    if not url.startswith("https://"):
        raise ValueError("News feed URL must use HTTPS.")
    async with httpx.AsyncClient(timeout=12) as client:
        response = await client.get(url)
        response.raise_for_status()
        data = response.json()
    events = data.get("events", data) if isinstance(data, dict) else data
    if not isinstance(events, list):
        raise ValueError("Configured news feed must return a JSON list or an {events: []} object.")
    added = 0
    for item in events[:250]:
        try:
            title, currency = str(item["title"]), str(item["currency"]).upper()
            when = _parse_time(str(item["event_at"])).astimezone(timezone.utc).isoformat()
            async with aiosqlite.connect(DB_PATH) as conn:
                async with conn.execute("SELECT 1 FROM news_events WHERE source='configured-feed' AND title=? AND currency=? AND event_at=?", (title[:200], currency[:8], when)) as cur:
                    exists = await cur.fetchone()
            if not exists:
                await add_event(0, title, currency, str(item.get("impact", "LOW")), when, "configured-feed", str(item.get("actual", "")), str(item.get("forecast", "")))
                added += 1
        except (KeyError, ValueError, TypeError):
            continue
    return added


async def news_guard(pair: str, mode: str, settings: dict) -> dict | None:
    if not settings.get("news_filter_enabled", False) or await db.get_setting("news_filter_override", False):
        return None
    currencies = [currency for currency in (pair[:3], pair[3:6]) if currency in {"USD", "EUR", "GBP", "JPY"}]
    if not currencies:
        return None
    events = await get_events(48, currencies)
    # Cached event times are useful only while the public calendar is fresh. Stale data fails open.
    last_ok = await db.get_setting("news_calendar_last_success_at", "")
    try:
        calendar_fresh = bool(last_ok) and datetime.now(timezone.utc) - _parse_time(last_ok) <= timedelta(minutes=5)
    except (ValueError, TypeError):
        calendar_fresh = False
    if not calendar_fresh or not _latest_calendar_ok:
        return None
    events = [e for e in events if e.get("source") in {"faireconomy-rss", "admin", "configured-feed"}]
    if not events:
        # Fail open if the public calendar feed is unavailable or empty. Never invent a blocking event.
        return None
    pause_minutes = int(settings.get("news_filter_after_minutes", 30))
    before_minutes = int(settings.get("news_filter_before_minutes", 30))
    now = datetime.now(timezone.utc)
    for event in events:
        if event["impact"] != "HIGH":
            continue
        time_to = (_parse_time(event["event_at"]) - now).total_seconds() / 60
        blocked = 0 <= time_to < before_minutes or -pause_minutes < time_to < 0
        if -pause_minutes < time_to < before_minutes:
            return {"blocked": blocked, "minutes": round(time_to), "event": event, "warning": "⚠️ NEWS SOON - Be Careful"}
    return None


async def english_summary(events: list[dict]) -> str:
    if not events:
        return "No upcoming high-impact news is listed. Always check your broker calendar before trading."
    if not (await db.get_settings())["features"].get("news", True):
        return "The News feature is switched off in Admin Settings."
    try:
        return await ai_engine._request(f"Summarize these scheduled economic events in concise professional English. Do not add events or claim certainty about market direction: {events[:15]}", system="You summarize only the supplied calendar data in clear English. Do not provide a guaranteed trade direction.", max_tokens=280)
    except RuntimeError:
        return "The AI summary is unavailable. Review the listed event details directly."

