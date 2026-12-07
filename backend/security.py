from __future__ import annotations

import base64
import hashlib
import hmac
import json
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
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        data = dict(pairs)
        received_hash = data.pop("hash", "")
        data.pop("signature", None)
        auth_date = int(data.get("auth_date", "0"))
        if not received_hash or abs(time.time() - auth_date) > max_age_seconds:
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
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
