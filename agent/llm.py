"""Minimal LLM interface with a stdlib Gemini REST adapter."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]
    call_id: str | None = None


@dataclass(frozen=True)
class LLMResponse:
    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    raw_model_parts: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Message:
    role: str  # "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_name: str | None = None
    tool_response: Mapping[str, Any] | None = None
    raw_model_parts: tuple[dict[str, Any], ...] = ()


class LLMClient(Protocol):
    """Single small LLM interface consumed by the agent loop."""

    def generate(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, Any]],
        allowed_tools: Sequence[str] | None = None,
    ) -> LLMResponse: ...


def _to_gemini_contents(messages: Sequence[Message]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            contents.append({"role": "user", "parts": [{"text": msg.content}]})
        elif msg.role == "assistant":
            if msg.raw_model_parts:
                parts = [dict(p) for p in msg.raw_model_parts]
            else:
                parts = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
            if parts:
                contents.append({"role": "model", "parts": parts})
        elif msg.role == "tool":
            resp_obj = dict(msg.tool_response) if msg.tool_response is not None else {"result": msg.content}
            fr_part = {
                "functionResponse": {
                    "name": msg.tool_name or "tool",
                    "response": resp_obj,
                }
            }
            if contents and contents[-1]["role"] == "user" and any(
                "functionResponse" in p for p in contents[-1]["parts"]
            ):
                contents[-1]["parts"].append(fr_part)
            else:
                contents.append({"role": "user", "parts": [fr_part]})
    return contents


def _parse_gemini_response(payload: Mapping[str, Any]) -> LLMResponse:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {payload}")
    content = candidates[0].get("content") or {}
    parts = content.get("parts") or []
    text_chunks: list[str] = []
    tool_calls: list[ToolCall] = []
    raw_parts: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        raw_parts.append(part)
        if "text" in part and isinstance(part["text"], str):
            text_chunks.append(part["text"])
        if "functionCall" in part and isinstance(part["functionCall"], dict):
            fc = part["functionCall"]
            args = fc.get("args")
            tool_calls.append(
                ToolCall(
                    name=str(fc.get("name", "")),
                    arguments=dict(args) if isinstance(args, dict) else {},
                    call_id=fc.get("id"),
                )
            )
    return LLMResponse(
        text="\n".join(text_chunks).strip(),
        tool_calls=tuple(tool_calls),
        raw_model_parts=tuple(raw_parts),
    )


class GeminiClient:
    """Zero-dependency REST client for Google Gemini `generateContent`."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        timeout_s: float = 45.0,
        temperature: float = 0.0,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        self.model = model or os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
        self.timeout_s = timeout_s
        self.temperature = temperature

    def generate(
        self,
        *,
        system_prompt: str,
        messages: Sequence[Message],
        tools: Sequence[Mapping[str, Any]],
        allowed_tools: Sequence[str] | None = None,
    ) -> LLMResponse:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not set.")

        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": _to_gemini_contents(messages),
            "generationConfig": {"temperature": self.temperature},
        }
        if tools:
            body["tools"] = [{"functionDeclarations": list(tools)}]
            if allowed_tools is not None:
                body["toolConfig"] = {
                    "functionCallingConfig": {
                        "mode": "ANY",
                        "allowedFunctionNames": list(allowed_tools),
                    }
                }
            else:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}

        url = f"{GEMINI_API_BASE}/models/{self.model}:generateContent"
        req = urllib.request.Request(
            url=url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Gemini HTTP {exc.code}: {err_body[:400]}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Gemini connection error: {exc.reason}") from exc

        return _parse_gemini_response(data)
