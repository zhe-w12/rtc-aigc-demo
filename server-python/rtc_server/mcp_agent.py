from __future__ import annotations

import json
import os
import re
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import httpx


_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CN_MOBILE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_CN_ID = re.compile(r"(?<!\d)\d{17}[0-9Xx](?!\d)")


class MCPQuotaExceeded(RuntimeError):
    """The MCP project identity exceeded an assigned quota."""


def _allows_internal_http(host: str | None) -> bool:
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    allowed_hosts = {
        item.strip().lower().rstrip(".")
        for item in os.getenv(
            "MCP_INTERNAL_HTTP_HOSTS",
            "mcp-gateway,mcp-llm,mcp-rag,mcp-memory,mcp-prompt,mcp-p01,p02,p02-rag,p02-api,p01-api,model-api,rag",
        ).split(",") if item.strip()
    }
    normalized_host = (host or "").lower().rstrip(".")
    return normalized_host in allowed_hosts or any(
        normalized_host.endswith(f".{allowed}") for allowed in allowed_hosts
    )


def _redact_personal_data(text: str) -> str:
    text = _EMAIL.sub("[邮箱已隐藏]", text)
    text = _CN_MOBILE.sub("[手机号已隐藏]", text)
    return _CN_ID.sub("[证件号已隐藏]", text)


def _knowledge_context_for_prompt(knowledge: Any) -> dict[str, Any]:
    """Keep answer evidence while withholding internal retrieval identifiers from the model prompt."""
    rows = knowledge.get("evidence") if isinstance(knowledge, dict) else None
    evidence = []
    for row in (rows if isinstance(rows, list) else []):
        if not isinstance(row, dict) or not isinstance(row.get("text"), str) or not row["text"].strip():
            continue
        item: dict[str, Any] = {"text": _redact_personal_data(row["text"])}
        score = row.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            item["score"] = score
        provenance = row.get("provenance")
        title = row.get("title")
        is_p01_source = ((isinstance(provenance, dict) and provenance.get("source_project") == "P01")
                         or (isinstance(title, str) and title.startswith("P01:")))
        if not is_p01_source and isinstance(title, str) and title.strip():
            item["title"] = title.strip()
        evidence.append(item)
    return {"evidence": evidence}

def _gateway_client() -> tuple[str, str, tuple[str, ...]]:
    endpoint = os.getenv("MCP_GATEWAY_URL", "").strip().rstrip("/")
    token = os.getenv("MCP_VOICE_AGENT_API_KEY", "").strip()
    try:
        workspace_ids = json.loads(os.getenv("MCP_VOICE_WORKSPACE_IDS", "[]"))
    except json.JSONDecodeError as error:
        raise RuntimeError("MCP_VOICE_WORKSPACE_IDS must be a JSON array") from error
    parsed_endpoint = urlsplit(endpoint)
    if (parsed_endpoint.scheme != "https" and not (
            parsed_endpoint.scheme == "http" and _allows_internal_http(parsed_endpoint.hostname))
            or not parsed_endpoint.hostname or parsed_endpoint.username or parsed_endpoint.password
            or parsed_endpoint.query or parsed_endpoint.fragment):
        raise RuntimeError("MCP_GATEWAY_URL must use HTTPS outside loopback development")
    if len(token) < 32:
        raise RuntimeError("MCP_VOICE_AGENT_API_KEY must contain at least 32 characters")
    if not isinstance(workspace_ids, list) or not workspace_ids or not all(
            isinstance(item, str) and item for item in workspace_ids):
        raise RuntimeError("MCP_VOICE_WORKSPACE_IDS must contain authorized workspace IDs")
    return endpoint, token, tuple(workspace_ids)


async def _call_gateway(client: httpx.AsyncClient, endpoint: str, token: str,
                        service: str, tool: str, arguments: dict[str, Any]) -> Any:
    response = await client.post(
        f"{endpoint}/v1/tools/call",
        headers={"Authorization": f"Bearer {token}"},
        json={"service": service, "tool": tool, "arguments": arguments},
    )
    if response.status_code == 429:
        raise MCPQuotaExceeded("Shared MCP project quota was exceeded")
    response.raise_for_status()
    payload = response.json()
    content = payload.get("result", [])
    if not isinstance(content, list):
        raise ValueError("MCP gateway returned an invalid tool result")
    for item in content:
        text = item.get("text") if isinstance(item, dict) else None
        if isinstance(text, str):
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return text
    return None


async def _get_prompt(client: httpx.AsyncClient, endpoint: str, token: str,
                      prompt: str, arguments: dict[str, str]) -> str:
    response = await client.post(
        f"{endpoint}/v1/prompts/get",
        headers={"Authorization": f"Bearer {token}"},
        json={"service": "prompt", "prompt": prompt, "arguments": arguments},
    )
    if response.status_code == 429:
        raise MCPQuotaExceeded("Shared MCP project quota was exceeded")
    response.raise_for_status()
    payload = response.json()
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        raise ValueError("MCP gateway returned an invalid prompt")
    texts = []
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
            texts.append(content["text"])
        elif isinstance(content, str):
            texts.append(content)
    if not texts:
        raise ValueError("MCP prompt returned no text")
    return "\n\n".join(texts)


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item.get("text", "") for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


async def stream_voice_reply(request_data: dict[str, Any]) -> AsyncIterator[dict[str, Any] | str]:
    endpoint, token, workspace_ids = _gateway_client()
    messages = request_data.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages are required")
    conversation = [
        (item.get("role"), _redact_personal_data(_message_text(item.get("content"))))
        for item in messages
        if isinstance(item, dict) and item.get("role") in {"user", "assistant"}
    ]
    latest_user = next((content for role, content in reversed(conversation) if role == "user"), "")
    if not latest_user.strip():
        raise ValueError("The latest user message is empty")

    timeout = httpx.Timeout(8.2, connect=1.5)
    async with httpx.AsyncClient(timeout=timeout) as client:
        knowledge = await _call_gateway(
            client, endpoint, token, "shared", "search_shared_knowledge",
            {"query": latest_user[:1000], "workspace_ids": list(workspace_ids)},
        )
        conversation_text = "\n".join(f"{role}: {content}" for role, content in conversation[-8:])
        system_prompt = await _get_prompt(
            client, endpoint, token, "customer_service_reply", {
                "product_context": json.dumps(_knowledge_context_for_prompt(knowledge), ensure_ascii=False),
                "recent_history": conversation_text,
                "question": latest_user[:1000],
            },
        )
        upstream_payload = {
            "model": request_data.get("model", "lite"),
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": latest_user[:1000]},
            ],
            "stream": True,
            "max_tokens": request_data.get("max_tokens", 256),
            "temperature": request_data.get("temperature", 0.1),
            "top_p": request_data.get("top_p", 0.3),
        }
        async with client.stream(
            "POST", f"{endpoint}/v1/models/chat/completions",
            headers={"Authorization": f"Bearer {token}"}, json=upstream_payload,
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    yield data
                    return
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield event
