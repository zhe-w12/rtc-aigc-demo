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
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("RTC OpenAPI returned a non-object response")
    return payload
