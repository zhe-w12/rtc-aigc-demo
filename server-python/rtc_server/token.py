from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time


PRIV_PUBLISH_STREAM = 0
PRIV_PUBLISH_AUDIO = 1
PRIV_PUBLISH_VIDEO = 2
PRIV_PUBLISH_DATA = 3
PRIV_SUBSCRIBE_STREAM = 4


def _pack_string(value: str) -> bytes:
    encoded = value.encode("utf-8")
    if len(encoded) > 0xFFFF:
        raise ValueError("RTC token string exceeds its binary length limit")
    return struct.pack("<H", len(encoded)) + encoded


def create_rtc_token(app_id: str, app_key: str, room_id: str, user_id: str,
                     *, lifetime_seconds: int = 24 * 60 * 60) -> str:
    now = int(time.time())
    nonce = secrets.randbits(32)
    expires_at = now + lifetime_seconds
    privileges = {
        PRIV_PUBLISH_STREAM: 0,
        PRIV_PUBLISH_AUDIO: 0,
        PRIV_PUBLISH_VIDEO: 0,
        PRIV_PUBLISH_DATA: 0,
        PRIV_SUBSCRIBE_STREAM: 0,
    }
    message = bytearray()
    message.extend(struct.pack("<III", nonce, now, expires_at))
    message.extend(_pack_string(room_id))
    message.extend(_pack_string(user_id))
    message.extend(struct.pack("<H", len(privileges)))
    for privilege, expiration in privileges.items():
        message.extend(struct.pack("<HI", privilege, expiration))

    signature = hmac.new(app_key.encode("utf-8"), message, hashlib.sha256).digest()
    content = struct.pack("<H", len(message)) + message
    content += struct.pack("<H", len(signature)) + signature
    return f"001{app_id}{base64.b64encode(content).decode('ascii')}"
