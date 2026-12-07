from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

import pytest

from backend import db, payment_engine, security


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    path = tmp_path / "workspaces.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".secret.key")
    return path


def test_paid_workspace_and_mt5_credentials_are_isolated_and_encrypted(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(101, "one", "User One")
        await db.upsert_user(202, "two", "User Two")
        await db.activate_workspace(101)
        await db.activate_workspace(202)
        first = {"login": "111111", "server": "Broker-Demo", "password": "secret-one"}
        second = {"login": "222222", "server": "Broker-Demo", "password": "secret-two"}
        await db.save_user_broker_account(101, first, {"currency": "USD", "balance": 5000, "equity": 4990})
        await db.save_user_broker_account(202, second, {"currency": "EUR", "balance": 12000, "equity": 12020})
        assert (await db.get_user_broker_credentials(101))["login"] == "111111"
        assert (await db.get_user_broker_credentials(202))["login"] == "222222"
        assert (await db.get_user_broker_summary(101))["balance"] == 5000
        assert (await db.get_user_broker_summary(202))["balance"] == 12000
        import aiosqlite
        async with aiosqlite.connect(isolated_store) as conn:
            async with conn.execute("SELECT password_enc FROM user_broker_accounts WHERE user_id=101") as cur:
                stored = (await cur.fetchone())[0]
        assert stored != "secret-one"
        with pytest.raises(ValueError, match="already linked"):
            await db.save_user_broker_account(303, first, {"currency": "USD", "balance": 1, "equity": 1})
    asyncio.run(run())


def test_admin_trading_modes_persist_percent_baselines_and_guard_delete(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(77, None, "Trader")
        modes = await db.list_trading_modes()
        safe = next(row for row in modes if row["name"] == "SAFE")
        assert safe["rules"]["daily_loss_baseline"] == "day_start_equity_21_utc"
        assert safe["rules"]["max_loss_baseline"] == "initial_balance"
        assert safe["rules"]["target_baseline"] == "initial_balance"
        custom_id = await db.save_trading_mode("CUSTOM SAFE", {"risk_pct": 0.25, "daily_loss_pct": 2, "max_loss_pct": 5, "profit_target_pct": 4, "max_trades_per_day": 1}, actor=99)
        await db.set_user_mode(77, "CUSTOM SAFE")
        selected = await db.selected_trading_mode(77)
        assert selected["name"] == "CUSTOM SAFE"
        assert selected["rules"]["max_loss_baseline"] == "initial_balance"
        with pytest.raises(ValueError, match="selected by 1"):
            await db.delete_trading_mode(custom_id)
        await db.save_trading_mode("CUSTOM SAFE RENAMED", {"risk_pct": 0.25, "daily_loss_pct": 2, "max_loss_pct": 5, "profit_target_pct": 4, "max_trades_per_day": 1}, mode_id=custom_id, actor=99)
        assert (await db.selected_trading_mode(77))["name"] == "CUSTOM SAFE RENAMED"
        with pytest.raises(ValueError, match="selected by 1"):
            await db.save_trading_mode("CUSTOM SAFE RENAMED", {"risk_pct": 0.25, "daily_loss_pct": 2, "max_loss_pct": 5, "profit_target_pct": 4, "max_trades_per_day": 1, "active": False}, mode_id=custom_id, actor=99)
        await db.set_user_mode(77, "SAFE")
        await db.delete_trading_mode(custom_id)
        with pytest.raises(ValueError, match="active Admin-configured"):
            await db.set_user_mode(77, "CUSTOM SAFE RENAMED")
    asyncio.run(run())


def test_account_scoped_worker_job_uses_encrypted_users_credentials(isolated_store, monkeypatch):
    from backend import mt5_engine

    async def run():
        await db.init_db()
        await db.upsert_user(4001, None, "One")
        await db.activate_workspace(4001)
        credentials = {"login": "4001001", "server": "Broker-A", "password": "pw-one"}
        await db.save_user_broker_account(4001, credentials, {"currency": "USD", "balance": 5000, "equity": 5000})
        monkeypatch.setattr(mt5_engine, "WORKER_QUEUE_ENABLED", True)
        captured = {}

        async def fake_create(operation, payload, saved_credentials, user_id):
            captured.update(operation=operation, payload=payload, credentials=saved_credentials, user_id=user_id)
            return "job-1"

        async def fake_status(_job_id):
            return {"status": "DONE", "result": {"connected": True}, "error": None}

        monkeypatch.setattr(db, "create_worker_job", fake_create)
        monkeypatch.setattr(db, "worker_job_status", fake_status)
        async with mt5_engine.account_session(4001):
            result = await mt5_engine._remote_request("account-info")
        assert result == {"connected": True}
        assert captured["user_id"] == 4001
        assert captured["credentials"] == credentials
        assert captured["operation"] == "account-info"

    asyncio.run(run())


def test_private_account_switching_refuses_single_terminal_mode(monkeypatch):
    from backend import mt5_engine

    async def run():
        monkeypatch.setattr(mt5_engine, "WORKER_QUEUE_ENABLED", False)
        monkeypatch.setattr(mt5_engine, "TRADING_MODE", "railway_only")
        monkeypatch.setattr(mt5_engine, "TRADING_ROLE", "all")
        with pytest.raises(RuntimeError, match="cannot safely switch user accounts"):
            async with mt5_engine.account_session(9876):
                pass
    asyncio.run(run())


def test_stripe_webhook_signature_validation(isolated_store):
    async def run():
        await db.init_db()
        await payment_engine.save_provider_keys({"stripe_secret": "sk_test_example", "stripe_webhook_secret": "whsec_example"})
        payload = {"type": "checkout.session.completed", "data": {"object": {"id": "cs_test_123", "payment_status": "paid", "client_reference_id": "42", "amount_total": 9900, "currency": "usd", "metadata": {"payment_id": "42"}}}}
        body = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        digest = hmac.new(b"whsec_example", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        event = await payment_engine.verify_stripe_webhook(body, f"t={timestamp},v1={digest}")
        assert event["paid"] is True
        assert event["payment_id"] == 42
        assert event["amount"] == 99
        assert await payment_engine.verify_stripe_webhook(body, f"t={timestamp},v1=wrong") is None
    asyncio.run(run())


def test_verified_subscription_approval_creates_private_workspace(isolated_store):
    from backend import subscriptions
    import aiosqlite

    async def run():
        await db.init_db()
        await db.upsert_user(909, "paid_user", "Paid User")
        async with aiosqlite.connect(isolated_store) as conn:
            cur = await conn.execute("INSERT INTO subscriptions(user_id,plan,status,payment_method,amount,currency) VALUES(909,'Pro','PENDING','stripe',99,'USD')")
            payment_id = cur.lastrowid
            await conn.commit()
        result = await subscriptions.approve_payment(payment_id, 0, "cs_test_paid")
        workspace = await db.get_workspace(909)
        assert result["plan"] == "Pro"
        assert workspace and workspace["status"] == "active"
        user = await db.get_user(909)
        assert user["plan"] == "Pro"

    asyncio.run(run())
