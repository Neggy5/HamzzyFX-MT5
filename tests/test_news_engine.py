from datetime import datetime, timedelta, timezone
import asyncio

from backend import news_engine


def test_faireconomy_parser_maps_high_impact_events():
    tomorrow_date = datetime.now(timezone.utc) + timedelta(days=1)
    tomorrow = f"{tomorrow_date.month}-{tomorrow_date.day}-{tomorrow_date.year}"
    xml = f"""<weeklyevents><event><title>Rate decision</title><country>US</country><date>{tomorrow}</date><time>10:00am</time><impact>High</impact></event></weeklyevents>"""
    events = news_engine._rss_events(xml)
    assert len(events) == 1
    assert events[0]["currency"] == "USD"
    assert events[0]["impact"] == "HIGH"
    assert events[0]["title"] == "Rate decision"


def test_news_guard_fails_open_when_calendar_is_stale(monkeypatch):
    async def fake_setting(key, default=None):
        return ""

    async def fake_events(hours, currencies):
        return [{"title": "Stale event", "currency": "USD", "impact": "HIGH", "event_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(), "source": "faireconomy-rss"}]

    monkeypatch.setattr(news_engine.db, "get_setting", fake_setting)
    monkeypatch.setattr(news_engine, "get_events", fake_events)
    monkeypatch.setattr(news_engine, "_latest_calendar_ok", True)
    import asyncio

    result = asyncio.run(news_engine.news_guard("EURUSD", "REAL", {"news_filter_enabled": True}))
    assert result is None


def test_news_guard_can_block_fresh_high_impact_calendar_event(monkeypatch):
    fresh = datetime.now(timezone.utc).isoformat()
    event_time = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

    async def fake_setting(key, default=None):
        if key == "news_filter_override":
            return False
        if key == "news_calendar_last_success_at":
            return fresh
        return default

    async def fake_events(hours, currencies):
        return [{"title": "Rate decision", "currency": "USD", "impact": "HIGH", "event_at": event_time, "source": "faireconomy-rss"}]

    monkeypatch.setattr(news_engine.db, "get_setting", fake_setting)
    monkeypatch.setattr(news_engine, "get_events", fake_events)
    monkeypatch.setattr(news_engine, "_latest_calendar_ok", True)
    import asyncio

    result = asyncio.run(news_engine.news_guard("EURUSD", "PROP", {"news_filter_enabled": True}))
    assert result and result["blocked"] is True
    assert result["event"]["title"] == "Rate decision"


def test_admin_news_keys_are_encrypted_and_only_masked(tmp_path, monkeypatch):
    from backend import db, security

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "news.sqlite3")
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".secret.key")

    async def run():
        await db.init_db()
        result = await news_engine.save_admin_news_settings({"actor_id": 123, "finnhub_key": "primary-secret-1234", "backup_key": "backup-secret-5678", "backup_source": "finnhub", "refresh_minutes": 2})
        stored = await db.get_setting("news_api_settings")
        assert stored["finnhub_key"] != "primary-secret-1234"
        assert stored["backup_key"] != "backup-secret-5678"
        assert result["primary_masked"] == "****1234"
        assert result["backup_masked"] == "****5678"
        assert result["fail_mode"] == "FAIL OPEN"

    asyncio.run(run())


def test_prop_rule_profiles_are_account_scoped_and_use_firm_template(tmp_path, monkeypatch):
    from backend import db, risk_manager

    db_path = tmp_path / "profiles.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.setattr(risk_manager, "DB_PATH", db_path)
    login = {"value": 10001}

    async def fake_account():
        return {"login": login["value"], "equity": 10000.0, "balance": 10000.0}

    monkeypatch.setattr(risk_manager.mt5_engine, "get_account_info", fake_account)

    async def run():
        await db.init_db()
        first = await risk_manager.set_prop_rules(501, 10000, 1, 1, "NYS", "Phase 1", "Two Step")
        assert first["daily_limit"] == 500
        assert first["phase_target_pct"] == 8
        assert first["max_floor"] == 9000
        login["value"] = 10002
        second = await risk_manager.set_prop_rules(501, 25000, 2, 3, "Custom", "Phase 1", "Custom")
        assert second["daily_limit"] == 200
        assert second["max_floor"] == 24250
        login["value"] = 10001
        again = await risk_manager.get_prop_status(501)
        assert again["initial_balance"] == 10000
        assert again["daily_limit"] == 500

    asyncio.run(run())


def test_timezone_and_safe_normal_risk_profiles(tmp_path, monkeypatch):
    from backend import db, risk_manager

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "user-controls.sqlite3")
    settings = {"risk_per_trade_pct": 1.0, "max_trades_per_day": 5, "score_threshold": 75, "daily_profit_lock_pct": 2}

    async def run():
        await db.init_db()
        await db.upsert_user(701, "tester", "Tester")
        user = await db.get_user(701)
        safe = risk_manager.user_risk_limits(user, settings)
        assert safe == {"profile": "SAFE", "risk_pct": 0.5, "max_trades_per_day": 2, "min_score": 80, "daily_profit_lock_pct": 2}
        user = await db.update_user_controls(701, timezone_name="America/New_York", risk_profile="NORMAL")
        normal = risk_manager.user_risk_limits(user, settings)
        assert user["timezone"] == "America/New_York"
        assert normal == {"profile": "NORMAL", "risk_pct": 1.0, "max_trades_per_day": 5, "min_score": 75, "daily_profit_lock_pct": 0.0}
        try:
            await db.update_user_controls(701, timezone_name="Mars/Olympus")
            assert False, "invalid IANA timezone should be rejected"
        except ValueError:
            pass

    asyncio.run(run())
