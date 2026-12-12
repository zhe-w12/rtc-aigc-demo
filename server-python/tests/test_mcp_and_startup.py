import asyncio
import httpx
import pytest
from fastapi.testclient import TestClient

from rtc_server.app import RuntimeConfig, create_app
from rtc_server.mcp_agent import MCPQuotaExceeded, _call_gateway, _gateway_client
from rtc_server.openapi import VoiceChatOpenAPIError, invoke_voice_chat


def test_app_import_and_health_do_not_require_cloud_credentials():
    app = create_app(scene_definitions={})
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200


def test_rtc_session_registry_obeys_configured_capacity(monkeypatch):
    monkeypatch.setenv("RTC_MAX_SESSIONS", "1")
    config = RuntimeConfig("app", "key", "ak", "sk", None, "127.0.0.1", 3001, ("*",))
    scenes = {"default": {
        "SceneConfig": {"name": "Default"},
        "VoiceChat": {"AgentConfig": {"UserId": "assistant"}, "Config": {}},
    }}
    app = create_app(config=config, scene_definitions=scenes, invoke=lambda *_args: None)
    with TestClient(app) as client:
        first = client.post("/getScenes").json()["Result"]["SessionID"]
        second = client.post("/getScenes").json()["Result"]["SessionID"]
    assert first != second
    assert len(app.state.sessions) == 1


def test_mcp_gateway_allows_configured_compose_hostname(monkeypatch):
    monkeypatch.setenv("MCP_GATEWAY_URL", "http://mcp-gateway:8090")
    monkeypatch.setenv("MCP_VOICE_AGENT_API_KEY", "v" * 40)
    monkeypatch.setenv("MCP_VOICE_WORKSPACE_IDS", '["voice-workspace"]')
    endpoint, _token, workspaces = _gateway_client()
    assert endpoint == "http://mcp-gateway:8090"
    assert workspaces == ("voice-workspace",)


def test_mcp_quota_status_is_not_mapped_to_generic_voice_failure(monkeypatch):
    class FakeResponse:
        status_code = 429

        def raise_for_status(self):
            raise httpx.HTTPStatusError("limited", request=None, response=None)

    class FakeClient:
        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    with pytest.raises(MCPQuotaExceeded):
        asyncio.run(_call_gateway(FakeClient(), "http://mcp-gateway", "v" * 40,
                                  "shared", "search_shared_knowledge", {}))


def test_openapi_preserves_volcengine_error_code(monkeypatch):
    class FakeResponse:
        status_code = 429

        def json(self):
            return {"ResponseMetadata": {"Error": {"Code": "QuotaLimit", "Message": "capacity exceeded"}}}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr("rtc_server.openapi.httpx.AsyncClient", FakeClient)
    with pytest.raises(VoiceChatOpenAPIError) as error:
        asyncio.run(invoke_voice_chat("StartVoiceChat", {}, "ak", "sk"))
    assert error.value.code == "QuotaLimit"


def test_openapi_rejects_unparseable_success_body(monkeypatch):
    class FakeResponse:
        status_code = 200

        def json(self):
            raise ValueError("not JSON")

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr("rtc_server.openapi.httpx.AsyncClient", FakeClient)
    with pytest.raises(VoiceChatOpenAPIError) as error:
        asyncio.run(invoke_voice_chat("StartVoiceChat", {}, "ak", "sk"))
    assert error.value.code == "InvalidResponse"
