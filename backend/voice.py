from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from io import BytesIO

from gtts import gTTS
from telegram import InputFile

from . import db

log = logging.getLogger("hamzzyfx.voice")
_connections: dict[int, set] = {}
_connection_lock = asyncio.Lock()
_tts_limit = asyncio.Semaphore(3)


@lru_cache(maxsize=128)
def _synthesize_cached(text: str) -> bytes:
    output = BytesIO()
    gTTS(text=text[:900], lang="en", tld="com.ng", slow=False).write_to_fp(output)
    return output.getvalue()


async def synthesize_mp3(text: str) -> bytes:
    clean = " ".join(str(text).split())[:900]
    if not clean:
        raise ValueError("Voice text cannot be empty.")
    async with _tts_limit:
        return await asyncio.to_thread(_synthesize_cached, clean)


async def voice_is_enabled(user_id: int) -> bool:
    settings = await db.get_settings()
    return bool(settings.get("features", {}).get("voice", True) and await db.get_user_voice_enabled(user_id))


async def connect(websocket, user_id: int) -> None:
    await websocket.accept()
    async with _connection_lock:
        _connections.setdefault(int(user_id), set()).add(websocket)


async def disconnect(websocket, user_id: int) -> None:
    async with _connection_lock:
        sockets = _connections.get(int(user_id))
        if sockets:
            sockets.discard(websocket)
            if not sockets:
                _connections.pop(int(user_id), None)


async def publish_notification(user_id: int, text: str, category: str = "notification") -> None:
    if not await voice_is_enabled(user_id):
        return
    async with _connection_lock:
        sockets = list(_connections.get(int(user_id), ()))
    message = {"type": "voice_notification", "category": str(category)[:40], "text": " ".join(str(text).split())[:900]}
    failed = []
    for websocket in sockets:
        try:
            await websocket.send_json(message)
        except Exception:
            failed.append(websocket)
    for websocket in failed:
        await disconnect(websocket, user_id)


async def send_voice_note(bot, user_id: int, text: str, *, force: bool = False) -> bool:
    if not force and not await voice_is_enabled(user_id):
        return False
    try:
        audio = await synthesize_mp3(text)
        stream = BytesIO(audio)
        stream.name = "hamzzyfx-voice.mp3"
        await bot.send_voice(chat_id=int(user_id), voice=InputFile(stream, filename=stream.name))
        return True
    except Exception as exc:
        log.warning("Voice delivery failed for Telegram user %s: %s", user_id, str(exc)[:180])
        return False


async def notify_user(bot, user_id: int, text: str, *, category: str = "notification", force_voice: bool = False, reply_markup=None) -> None:
    """Deliver text first, then optional Telegram audio and Mini App live update."""
    await bot.send_message(chat_id=int(user_id), text=str(text)[:4000], reply_markup=reply_markup)
    enabled = force_voice or await voice_is_enabled(user_id)
    if enabled:
        await send_voice_note(bot, user_id, text, force=True)
        await publish_notification(user_id, text, category)


def clear_voice_cache() -> None:
    _synthesize_cached.cache_clear()
