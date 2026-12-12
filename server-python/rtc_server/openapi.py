from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx


RTC_ENDPOINT = "https://rtc.volcengineapi.com"
RTC_REGION = "cn-north-1"
RTC_SERVICE = "rtc"
RTC_API_VERSION = "2025-06-01"


class VoiceChatOpenAPIError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code[:128]
        self.message = message[:500]


def _hmac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


def sign_openapi_request(action: str, body: bytes, access_key_id: str,
                         secret_access_key: str,
                         *, now: datetime | None = None) -> dict[str, str]:
    request_time = now or datetime.now(timezone.utc)
    request_time = request_time.astimezone(timezone.utc)
    amz_date = request_time.strftime("%Y%m%dT%H%M%SZ")
    short_date = request_time.strftime("%Y%m%d")
    query = urlencode({"Action": action, "Version": RTC_API_VERSION},
                      quote_via=quote, safe="-_.~")
    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_headers = (
        f"host:{httpx.URL(RTC_ENDPOINT).host}\n"
        f"x-content-sha256:{payload_hash}\n"
        f"x-date:{amz_date}\n"
    )
    signed_headers = "host;x-content-sha256;x-date"
    canonical_request = "\n".join(("POST", "/", query, canonical_headers,
                                    signed_headers, payload_hash))
    scope = f"{short_date}/{RTC_REGION}/{RTC_SERVICE}/request"
    string_to_sign = "\n".join(("HMAC-SHA256", amz_date, scope,
                                hashlib.sha256(canonical_request.encode()).hexdigest()))
    signing_key = _hmac(
        _hmac(_hmac(_hmac(secret_access_key.encode(), short_date), RTC_REGION), RTC_SERVICE),
        "request",
    )
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (
        f"HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return {
        "Authorization": authorization,
        "Content-Type": "application/json",
        "Host": httpx.URL(RTC_ENDPOINT).host,
        "X-Content-Sha256": payload_hash,
        "X-Date": amz_date,
    }


async def invoke_voice_chat(action: str, body: dict,
                            access_key_id: str, secret_access_key: str,
                            *, timeout: float = 30) -> dict:
    import json

    encoded_body = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = sign_openapi_request(action, encoded_body, access_key_id, secret_access_key)
    params = {"Action": action, "Version": RTC_API_VERSION}
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=min(timeout, 10))) as client:
        response = await client.post(RTC_ENDPOINT, params=params, content=encoded_body, headers=headers)
        try:
            payload = response.json()
        except ValueError:
            if response.status_code >= 400:
                payload = {}
            else:
                raise VoiceChatOpenAPIError(502, "InvalidResponse", "Volcengine returned invalid JSON")
        if response.status_code >= 400:
            metadata = payload.get("ResponseMetadata") if isinstance(payload, dict) else None
            error = metadata.get("Error") if isinstance(metadata, dict) else None
            error = error or (payload.get("Error") if isinstance(payload, dict) else None)
            code = str(error.get("Code") or f"HTTP_{response.status_code}") if isinstance(error, dict) else f"HTTP_{response.status_code}"
            message = str(error.get("Message") or "Volcengine VoiceChat request failed") if isinstance(error, dict) else "Volcengine VoiceChat request failed"
            raise VoiceChatOpenAPIError(response.status_code, code, message)
    if not isinstance(payload, dict):
        raise VoiceChatOpenAPIError(502, "InvalidResponse", "Volcengine returned a non-object response")
    return payload
