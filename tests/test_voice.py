from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from backend import db, voice


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    from backend import security
    path = tmp_path / "voice.sqlite3"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setattr(security, "_KEY_PATH", tmp_path / ".voice.key")
    return path


def test_voice_preference_defaults_off_and_persists(isolated_store):
    async def run():
        await db.init_db()
        await db.upsert_user(1201, "voice_user", "Voice User")
        assert await db.get_user_voice_enabled(1201) is False
        assert await db.set_user_voice_enabled(1201, True) is True
        assert await db.get_user_voice_enabled(1201) is True
        await db.set_user_voice_enabled(1201, False)
        assert await db.get_user_voice_enabled(1201) is False
    asyncio.run(run())


def test_notification_sends_text_always_and_voice_only_when_enabled(isolated_store, monkeypatch):
    class FakeBot:
        def __init__(self):
            self.texts = []
            self.voices = []

        async def send_message(self, **kwargs):
            self.texts.append(kwargs)

        async def send_voice(self, **kwargs):
            self.voices.append(kwargs)

    async def run():
        await db.init_db()
        await db.upsert_user(1202, "alerts", "Alerts")
        async def fake_synthesize(_text):
            return b"fake-mp3"
        monkeypatch.setattr(voice, "synthesize_mp3", fake_synthesize)
        bot = FakeBot()
        await voice.notify_user(bot, 1202, "Trade signal ready", category="trade_signal")
        assert len(bot.texts) == 1 and not bot.voices
        await db.set_user_voice_enabled(1202, True)
        await voice.notify_user(bot, 1202, "Payment received", category="payment")
        assert len(bot.texts) == 2
        assert len(bot.voices) == 1
        assert bot.texts[-1]["text"] == "Payment received"
    asyncio.run(run())


def test_voice_websocket_notification_is_user_scoped(isolated_store):
    class FakeSocket:
        def __init__(self):
            self.messages = []
        async def accept(self):
            pass
        async def send_json(self, item):
            self.messages.append(item)
    async def run():
        await db.init_db()
        await db.upsert_user(1203, "websocket", "Websocket")
        await db.upsert_user(1204, "other", "Other")
        await db.set_user_voice_enabled(1203, True)
        first, second = FakeSocket(), FakeSocket()
        await voice.connect(first, 1203)
        await voice.connect(second, 1204)
        await voice.publish_notification(1203, "Trade closed in profit", "trade")
        assert first.messages == [{"type": "voice_notification", "category": "trade", "text": "Trade closed in profit"}]
        assert second.messages == []
        await voice.disconnect(first, 1203)
        await voice.disconnect(second, 1204)
    asyncio.run(run())


def test_sample_voice_files_are_included_and_valid_mp3():
    root = Path(__file__).resolve().parents[1] / "assets" / "voice_samples"
    for filename in ("welcome.mp3", "payment_received.mp3"):
        payload = (root / filename).read_bytes()
        assert len(payload) > 1000
        assert payload.startswith(b"ID3") or payload[:1] == b"\xff"
