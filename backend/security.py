from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl

from cryptography.fernet import Fernet, InvalidToken

from .config import ADMIN_IDS, BOT_TOKEN, DATA_DIR

_KEY_PATH = DATA_DIR / ".local-secret.key"


def _fernet() -> Fernet:
    if not _KEY_PATH.exists():
        _KEY_PATH.write_bytes(Fernet.generate_key())
        try:
            _KEY_PATH.chmod(0o600)
        except OSError:
            pass
    return Fernet(_KEY_PATH.read_bytes())


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("ascii")


def decrypt_secret(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError):
        return ""


def verify_telegram_init_data(init_data: str, max_age_seconds: int = 86400) -> dict | None:
    if not BOT_TOKEN or not init_data:
        return None
    # Telegram's newer webviews reject headers containing raw newlines; the mini app
    # encodes them as the ||NL|| sentinel before sending — decode back here.
    if "||NL||" in init_data and "\n" not in init_data:
        init_data = init_data.replace("||NL||", "\n")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        received_hash = data.pop("hash", "")
        # 2025+ Telegram clients sign the data-check-string INCLUDING the Ed25519 `signature` field
        auth_date = int(data.get("auth_date", "0"))
        if not received_hash:
            logging.getLogger("uvicorn.error").warning("initData REJECT: no hash; fields=%s", sorted(data))
            return None
        if abs(time.time() - auth_date) > max_age_seconds:
            logging.getLogger("uvicorn.error").warning("initData REJECT: stale auth_date=%s now=%s", auth_date, int(time.time()))
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        # backward compatibility: older Telegram clients excluded `signature` from the check string
        if not hmac.compare_digest(calculated, received_hash):
            legacy = {k: v for k, v in data.items() if k != "signature"}
            legacy_cs = "\n".join(f"{key}={value}" for key, value in sorted(legacy.items()))
            calculated = hmac.new(secret_key, legacy_cs.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            logging.getLogger("uvicorn.error").warning(
                "initData REJECT: hash mismatch fields=%s recv=%s calc=%s bot_token_len=%s",
                sorted(data), received_hash[:8], calculated[:8], len(BOT_TOKEN),
            )
            return None
        user = json.loads(data.get("user", "null"))
        return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def safe_error(message: str, secrets_to_hide: list[str] | None = None) -> str:
    result = str(message)
    for secret in secrets_to_hide or []:
        if secret:
            result = result.replace(secret, "[redacted]")
    return result[:400]
