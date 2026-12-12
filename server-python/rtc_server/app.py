from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.parse import parse_qs

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
import httpx

from rtc_server.mcp_agent import MCPQuotaExceeded, stream_voice_reply
from rtc_server.openapi import VoiceChatOpenAPIError, invoke_voice_chat
from rtc_server.token import create_rtc_token


logger = logging.getLogger("rtc-aigc-demo")
ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env.local")
SCENE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
ALLOWED_ACTIONS = {"StartVoiceChat", "StopVoiceChat"}


@dataclass(frozen=True)
class RuntimeConfig:
    app_id: str
    app_key: str
    access_key_id: str
    secret_access_key: str
    business_id: str | None
    host: str
    port: int
    cors_origins: tuple[str, ...]


@dataclass
class RuntimeScene:
    scene_id: str
    scene: dict[str, Any]
    rtc: dict[str, Any]
    voice_chat: dict[str, Any]
    room_id: str
    user_id: str
    task_id: str
    active: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class RuntimeSession:
    session_id: str
    scenes: dict[str, RuntimeScene]
    active_scene_id: str | None = None
    last_access_at: float = field(default_factory=time.monotonic)


def load_runtime_config() -> RuntimeConfig:
    app_id = os.getenv("RTC_APP_ID", "").strip()
    app_key = os.getenv("RTC_APP_KEY", "").strip()
    access_key_id = os.getenv("VOLCENGINE_ACCESS_KEY_ID", "").strip()
    secret_access_key = os.getenv("VOLCENGINE_SECRET_ACCESS_KEY", "").strip()
    if not app_id or not app_key:
        raise RuntimeError("RTC_APP_ID and RTC_APP_KEY are required")
    if not access_key_id or not secret_access_key:
        raise RuntimeError("Volcengine access key ID and secret are required")
    try:
        port = int(os.getenv("PORT", "3001"))
    except ValueError as error:
        raise RuntimeError("PORT must be a positive integer") from error
    if not 1 <= port <= 65535:
        raise RuntimeError("PORT must be a positive integer")
    origins = tuple(
        item.strip() for item in os.getenv("CORS_ORIGINS", "*").split(",") if item.strip()
    )
    return RuntimeConfig(
        app_id=app_id,
        app_key=app_key,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        business_id=os.getenv("RTC_BUSINESS_ID", "").strip() or None,
        host=os.getenv("HOST", "127.0.0.1").strip(),
        port=port,
        cors_origins=origins,
    )


def _expand_env_references(value: Any) -> Any:
    if isinstance(value, list):
        return [_expand_env_references(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env_references(item) for key, item in value.items()}
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        resolved = os.getenv(match.group(1))
        if resolved is None:
            raise ValueError(f"Missing environment variable {match.group(1)}")
        return resolved

    return re.sub(r"\$\{([A-Z_][A-Z0-9_]*)\}", replace, value)


def _read_scene_definitions(scene_dir: Path) -> dict[str, dict[str, Any]]:
    definitions: dict[str, dict[str, Any]] = {}
    for path in sorted(scene_dir.glob("*.json")):
        if not SCENE_ID_PATTERN.fullmatch(path.stem):
            raise ValueError(f"Invalid scene file name: {path.name}")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"{path.name}: scene must be an object")
        scene_config = value.get("SceneConfig")
        voice_chat = value.get("VoiceChat")
        agent_config = voice_chat.get("AgentConfig") if isinstance(voice_chat, dict) else None
        voice_config = voice_chat.get("Config") if isinstance(voice_chat, dict) else None
        agent_user_id = agent_config.get("UserId") if isinstance(agent_config, dict) else None
        if not isinstance(scene_config, dict) or not isinstance(voice_config, dict):
            raise ValueError(f"{path.name}: SceneConfig and VoiceChat.Config are required")
        if not isinstance(agent_user_id, str) or not agent_user_id.strip():
            raise ValueError(f"{path.name}: VoiceChat.AgentConfig.UserId is required")
        definitions[path.stem] = value
    if not definitions:
        raise RuntimeError(f"No scene JSON files found in {scene_dir}")
    return definitions


def _new_session(definitions: dict[str, dict[str, Any]], config: RuntimeConfig) -> RuntimeSession:
    session_id = str(uuid.uuid4())
    scenes: dict[str, RuntimeScene] = {}
    for scene_id, definition in definitions.items():
        voice_chat = json.loads(json.dumps(definition["VoiceChat"]))
        room_id = str(uuid.uuid4())
        user_id = str(uuid.uuid4())
        task_id = str(uuid.uuid4())
        scene_metadata = json.loads(json.dumps(definition["SceneConfig"]))
        scene = {
            "id": scene_id,
            **scene_metadata,
            "botName": voice_chat["AgentConfig"]["UserId"],
            "isAvatarScene": bool(voice_chat["Config"].get("AvatarConfig", {}).get("Enabled")),
            "avatarBgUrl": voice_chat["Config"].get("AvatarConfig", {}).get("BackgroundUrl"),
            "isInterruptMode": voice_chat["Config"].get("InterruptMode") == 0,
            "isVision": bool(voice_chat["Config"].get("LLMConfig", {}).get("VisionConfig", {}).get("Enable")),
            "isScreenMode": (
                voice_chat["Config"].get("LLMConfig", {}).get("VisionConfig", {})
                .get("SnapshotConfig", {}).get("StreamType") == 1
            ),
        }
        rtc: dict[str, Any] = {
            "AppId": config.app_id,
            "RoomId": room_id,
            "UserId": user_id,
            "Token": create_rtc_token(config.app_id, config.app_key, room_id, user_id),
        }
        if config.business_id:
            rtc["BusinessId"] = config.business_id
        scenes[scene_id] = RuntimeScene(
            scene_id=scene_id,
            scene=scene,
            rtc=rtc,
            voice_chat=voice_chat,
            room_id=room_id,
            user_id=user_id,
            task_id=task_id,
        )
    return RuntimeSession(session_id, scenes)


def _build_start_request(runtime: RuntimeScene, config: RuntimeConfig) -> dict[str, Any]:
    voice_chat = _expand_env_references(json.loads(json.dumps(runtime.voice_chat)))
    llm_config = voice_chat.get("Config", {}).get("LLMConfig", {})
    if llm_config.get("Mode") == "CustomLLM":
        endpoint = llm_config.get("Url", "")
        parsed_endpoint = urlsplit(endpoint)
        if (parsed_endpoint.scheme != "https" or not parsed_endpoint.hostname
                or parsed_endpoint.username or parsed_endpoint.password or parsed_endpoint.fragment):
            raise ValueError("RTC CustomLLM Url must be a public HTTPS endpoint")
    request = {
        **voice_chat,
        "AppId": config.app_id,
        "RoomId": runtime.room_id,
        "TaskId": runtime.task_id,
        "AgentConfig": {
            **voice_chat["AgentConfig"],
            "TargetUserId": [runtime.user_id],
            "EnableConversationStateCallback": True,
        },
    }
    if config.business_id:
        request["BusinessId"] = config.business_id
    return request


def _local_success(action: str) -> dict[str, Any]:
    return {"ResponseMetadata": {"Action": action, "RequestId": f"local-{uuid.uuid4()}"},
            "Result": "ok"}


def _succeeded(response: dict[str, Any]) -> bool:
    return not response.get("ResponseMetadata", {}).get("Error")


def create_app(*, config: RuntimeConfig | None = None,
               scene_definitions: dict[str, dict[str, Any]] | None = None,
               scene_dir: Path | None = None,
               invoke=None) -> FastAPI:
    scene_definitions = scene_definitions or _read_scene_definitions(
        scene_dir or ROOT_DIR / "server-python" / "scenes"
    )
    sessions: dict[str, RuntimeSession] = {}
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        active_config = app.state.runtime_config
        if active_config is None:
            return
        active = [(session, runtime) for session in sessions.values()
                  for runtime in session.scenes.values() if runtime.active]
        await asyncio.gather(*(
            _stop_session_scene(session, runtime, active_config, invoke_action)
            for session, runtime in active
        ), return_exceptions=True)

    app = FastAPI(title="RTC AIGC Demo Python Server", version="0.1.0", lifespan=lifespan)
    app.state.sessions = sessions
    app.state.runtime_config = config
    app.state.max_sessions = max(1, int(os.getenv("RTC_MAX_SESSIONS", "1000")))
    app.state.session_ttl_seconds = max(60, int(os.getenv("RTC_SESSION_TTL_SECONDS", "1800")))
    app.state.voice_chat_invoke = invoke
    cors_origins = (list(config.cors_origins) if config is not None else [
        item.strip() for item in os.getenv("CORS_ORIGINS", "*").split(",") if item.strip()
    ])

    def runtime_config() -> RuntimeConfig:
        if app.state.runtime_config is None:
            app.state.runtime_config = load_runtime_config()
        return app.state.runtime_config

    async def invoke_action(action: str, body: dict[str, Any]):
        configured_invoke = app.state.voice_chat_invoke
        if configured_invoke is not None:
            return await configured_invoke(action, body)
        active_config = runtime_config()
        return await invoke_voice_chat(
            action, body, active_config.access_key_id, active_config.secret_access_key,
        )

    def prune_sessions(now: float | None = None) -> None:
        current = now if now is not None else time.monotonic()
        ttl = app.state.session_ttl_seconds
        inactive = [session for session in sessions.values()
                    if session.active_scene_id is None
                    and current - session.last_access_at >= ttl]
        for session in inactive:
            sessions.pop(session.session_id, None)
        overflow = len(sessions) - app.state.max_sessions + 1
        if overflow > 0:
            evictable = sorted(
                (session for session in sessions.values() if session.active_scene_id is None),
                key=lambda session: session.last_access_at,
            )
            for session in evictable[:overflow]:
                sessions.pop(session.session_id, None)
            if len(sessions) >= app.state.max_sessions:
                raise HTTPException(status_code=503, detail="RTC session capacity is full")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.post("/getScenes")
    async def get_scenes():
        prune_sessions()
        session = _new_session(scene_definitions, runtime_config())
        sessions[session.session_id] = session
        return {
            "ResponseMetadata": {"Action": "getScenes"},
            "Result": {
                "SessionID": session.session_id,
                "scenes": [{"scene": runtime.scene, "rtc": runtime.rtc}
                           for runtime in session.scenes.values()],
            },
        }

    @app.post("/proxy")
    async def proxy(request: Request):
        action = request.query_params.get("Action", "")
        if action not in ALLOWED_ACTIONS:
            return {"ResponseMetadata": {
                "Action": "proxy", "Error": {"Code": "-1", "Message": "Action 仅支持 StartVoiceChat 或 StopVoiceChat"}
            }}
        try:
            body = await _read_proxy_body(request)
        except (ValueError, UnicodeDecodeError):
            return {"ResponseMetadata": {
                "Action": action, "Error": {"Code": "-1", "Message": "请求参数无效"}
            }}
        session_id = body.get("SessionID")
        scene_id = body.get("SceneID")
        if not isinstance(session_id, str) or not session_id or not isinstance(scene_id, str) or not scene_id:
            return {"ResponseMetadata": {
                "Action": action, "Error": {"Code": "-1", "Message": "SessionID 和 SceneID 不能为空"}
            }}
        session = sessions.get(session_id)
        if session is None:
            return {"ResponseMetadata": {
                "Action": action, "Error": {"Code": "-1", "Message": "SessionID 不存在或已失效"}
            }}
        runtime = session.scenes.get(scene_id)
        if runtime is None:
            return {"ResponseMetadata": {
                "Action": action, "Error": {"Code": "-1", "Message": "SceneID 不存在"}
            }}
        if action == "StartVoiceChat":
            session.last_access_at = time.monotonic()
            return await _start_session_scene(session, runtime, runtime_config(), invoke_action)
        session.last_access_at = time.monotonic()
        return await _stop_session_scene(session, runtime, runtime_config(), invoke_action)

    @app.post("/voice-chat/completions")
    async def voice_chat_completions(request: Request):
        expected = os.getenv("RTC_CUSTOM_LLM_TOKEN", "")
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if len(expected) < 32 or scheme.lower() != "bearer" or not hmac.compare_digest(presented, expected):
            return JSONResponse({"Error": {
                "Code": "AuthenticationError", "Message": "Invalid custom LLM credentials"
            }}, status_code=401)
        try:
            request_data = await request.json()
            if not isinstance(request_data, dict) or request_data.get("stream") is not True:
                raise ValueError("RTC custom LLM requests must enable streaming")
            stream = stream_voice_reply(request_data)
            async with asyncio.timeout(8.5):
                first_event = await anext(stream)
        except StopAsyncIteration:
            return JSONResponse({"Error": {
                "Code": "EmptyResponse", "Message": "Voice agent returned no response"
            }}, status_code=502)
        except MCPQuotaExceeded:
            return JSONResponse({"Error": {
                "Code": "QuotaExceeded", "Message": "客服服务繁忙，请稍后再试。"
            }}, status_code=429)
        except (ValueError, RuntimeError, json.JSONDecodeError) as error:
            logger.warning("RTC custom LLM request rejected (%s)", type(error).__name__)
            return JSONResponse({"Error": {
                "Code": "InvalidRequest", "Message": "Voice request could not be completed"
            }}, status_code=422)
        except (httpx.TimeoutException, TimeoutError):
            return JSONResponse({"Error": {
                "Code": "UpstreamTimeout", "Message": "Voice agent exceeded its response deadline"
            }}, status_code=504)
        except httpx.HTTPError as error:
            logger.warning("RTC MCP upstream failed (%s)", type(error).__name__)
            return JSONResponse({"Error": {
                "Code": "UpstreamUnavailable", "Message": "Voice agent services are unavailable"
            }}, status_code=503)

        async def stream_response():
            async for event in _stream_first_and_rest(first_event, stream):
                if event == "[DONE]":
                    yield "data: [DONE]\n\n"
                    return
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

        return StreamingResponse(stream_response(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app


async def _start_session_scene(session: RuntimeSession, runtime: RuntimeScene,
                               config: RuntimeConfig, invoke) -> dict[str, Any]:
    async with runtime.lock:
        if session.active_scene_id and session.active_scene_id != runtime.scene_id:
            return {"ResponseMetadata": {
                "Action": "StartVoiceChat",
                "Error": {"Code": "-1", "Message": "同一 session 只允许一个 scene 进行通话"},
            }}
        if runtime.active:
            return _local_success("StartVoiceChat")
        session.active_scene_id = runtime.scene_id
        try:
            response = await invoke("StartVoiceChat", _build_start_request(runtime, config))
            if _succeeded(response):
                runtime.active = True
                return response
            session.active_scene_id = None
            return response
        except Exception as error:
            session.active_scene_id = None
            logger.warning("RTC StartVoiceChat failed (%s)", type(error).__name__)
            if isinstance(error, VoiceChatOpenAPIError):
                return {"ResponseMetadata": {"Action": "StartVoiceChat", "Error": {
                    "Code": error.code, "Message": error.message,
                }}}
            return {"ResponseMetadata": {
                "Action": "StartVoiceChat", "Error": {"Code": "-1", "Message": "RTC 呼叫启动失败"}
            }}


async def _stop_session_scene(session: RuntimeSession, runtime: RuntimeScene,
                              config: RuntimeConfig, invoke) -> dict[str, Any]:
    async with runtime.lock:
        if not runtime.active:
            return _local_success("StopVoiceChat")
        body: dict[str, Any] = {"AppId": config.app_id, "RoomId": runtime.room_id,
                                "TaskId": runtime.task_id}
        try:
            response = await invoke("StopVoiceChat", body)
            if _succeeded(response):
                runtime.active = False
                if session.active_scene_id == runtime.scene_id:
                    session.active_scene_id = None
            return response
        except Exception as error:
            logger.warning("RTC StopVoiceChat failed (%s)", type(error).__name__)
            if isinstance(error, VoiceChatOpenAPIError):
                return {"ResponseMetadata": {"Action": "StopVoiceChat", "Error": {
                    "Code": error.code, "Message": error.message,
                }}}
            return {"ResponseMetadata": {
                "Action": "StopVoiceChat", "Error": {"Code": "-1", "Message": "RTC 呼叫停止失败"}
            }}


async def _read_proxy_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        value = json.loads(raw)
    elif content_type == "application/x-www-form-urlencoded" or not content_type:
        fields = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        value = {key: entries[-1] for key, entries in fields.items() if entries}
    else:
        raise ValueError("Unsupported proxy request content type")
    if not isinstance(value, dict):
        raise ValueError("Proxy request body must be an object")
    return value


async def _stream_first_and_rest(first: Any, remaining):
    yield first
    async for event in remaining:
        yield event


app = create_app()


if __name__ == "__main__":
    import uvicorn

    runtime_config = load_runtime_config()
    uvicorn.run(app, host=runtime_config.host, port=runtime_config.port)
