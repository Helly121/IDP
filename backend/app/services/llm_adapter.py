"""
OpenAI-Compatible LLM Provider Adapter (Groq, Ollama, OpenRouter, xAI).

Normalizes OpenAI-style Chat Completions tool calling into Keystone IDP's
existing Gemini-compatible chat session contract so `run_agent_stream`,
CEGIS verification, and all unit-test mocks operate identically across providers.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from google.generativeai import protos

from app.core.config import settings

logger = logging.getLogger(__name__)

GROQ_DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
OLLAMA_DEFAULT_BASE_URL = "http://host.docker.internal:11434/v1"


class ProviderRateLimitError(Exception):
    """Raised when an OpenAI-compatible LLM endpoint returns HTTP 429."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 429,
        retry_after: float | None = None,
        is_daily_quota: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.is_daily_quota = is_daily_quota


def _to_plain_json(value: Any) -> Any:
    """Recursively convert proto-plus MapComposite/RepeatedComposite into plain JSON types."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _to_plain_json(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [_to_plain_json(item) for item in value]
    return str(value)


def _parse_retry_after_header_or_body(
    headers: Mapping[str, str] | None,
    body_text: str,
) -> float | None:
    """Extract retry delay in seconds from HTTP Retry-After or provider error body."""
    if headers:
        raw_header = headers.get("retry-after") or headers.get("Retry-After")
        if raw_header:
            try:
                return max(0.0, float(raw_header))
            except (TypeError, ValueError):
                pass

    duration_match = re.search(
        r"(?:try again|retry)\s*(?:in|after)[:\s]+(?:(\d+)h)?(?:(\d+)m)?([0-9.]+)s",
        body_text,
        re.IGNORECASE,
    )
    if duration_match:
        hours = float(duration_match.group(1) or 0)
        minutes = float(duration_match.group(2) or 0)
        seconds = float(duration_match.group(3) or 0)
        return hours * 3600.0 + minutes * 60.0 + seconds
    return None


@dataclass(frozen=True)
class OpenAIProviderConfig:
    """Resolved connection parameters for an OpenAI-compatible provider."""

    provider: str
    base_url: str
    api_key: str
    model_name: str
    require_api_key: bool = True


def resolve_openai_provider_config(provider_override: str | None = None) -> OpenAIProviderConfig | None:
    """Resolve provider settings for `groq`, `ollama`, or `openai_compatible`."""
    provider = (provider_override or settings.LLM_PROVIDER or "gemini").strip().lower()
    if provider == "gemini":
        return None

    if provider == "groq":
        base_url = (settings.LLM_BASE_URL or GROQ_DEFAULT_BASE_URL).rstrip("/")
        api_key = (settings.GROQ_API_KEY or settings.LLM_API_KEY).strip()
        model_name = (settings.LLM_MODEL or settings.GROQ_MODEL or "openai/gpt-oss-120b").strip()
        return OpenAIProviderConfig(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            require_api_key=True,
        )

    if provider == "ollama":
        base_url = (settings.LLM_BASE_URL or OLLAMA_DEFAULT_BASE_URL).rstrip("/")
        api_key = (settings.LLM_API_KEY or "ollama").strip()
        model_name = (settings.LLM_MODEL or "qwen3:8b").strip()
        return OpenAIProviderConfig(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model_name=model_name,
            require_api_key=False,
        )

    # Generic OpenAI-compatible provider (e.g. OpenRouter, vLLM, xAI)
    base_url = settings.LLM_BASE_URL.strip().rstrip("/")
    api_key = (settings.LLM_API_KEY or settings.GROQ_API_KEY).strip()
    model_name = (settings.LLM_MODEL or settings.GROQ_MODEL).strip()
    if not base_url:
        return None
    return OpenAIProviderConfig(
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        model_name=model_name,
        require_api_key=True,
    )


class OpenAICompatibleChat:
    """Multi-turn chat session wrapping an OpenAI-compatible `/chat/completions` endpoint."""

    def __init__(
        self,
        *,
        config: OpenAIProviderConfig,
        tools: list[dict[str, Any]],
        system_instruction: str,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._config = config
        self._tools = tools
        self._timeout = timeout_seconds
        self._messages: list[dict[str, Any]] = []
        if system_instruction:
            self._messages.append({"role": "system", "content": system_instruction})
        self._pending_tool_call_ids: dict[str, list[str]] = {}

    def _compact_older_tool_messages(self) -> None:
        """
        Replace older `tool` role outputs and older `assistant` tool_call payloads
        with compact stubs before appending the latest turn's tool responses,
        keeping TPM usage low (Groq 8K TPM) while keeping the previous turn intact.
        """
        last_assistant_idx = max(
            (i for i, m in enumerate(self._messages) if m.get("role") == "assistant"),
            default=-1,
        )
        for idx, msg in enumerate(self._messages):
            role = msg.get("role")
            if role == "tool":
                content = str(msg.get("content") or "")
                if content.startswith("[") and "(older turn output compacted)]" in content:
                    continue
                if len(content) <= 220:
                    continue
                tool_name = msg.get("name") or "tool"
                snippet = content[:200].replace("\n", " ").replace('"', "'")
                msg["content"] = f"[{tool_name}: {snippet}... (older turn output compacted)]"
            elif role == "assistant" and idx < last_assistant_idx:
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function")
                    if not isinstance(fn, dict):
                        continue
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str) and len(raw_args) > 350:
                        fn["arguments"] = '{"_compacted":true}'

    def _append_outgoing_content(self, content: Any) -> None:
        """Append either the initial user prompt string or tool response parts."""
        if isinstance(content, str):
            self._messages.append({"role": "user", "content": content})
            return

        if isinstance(content, Sequence):
            self._compact_older_tool_messages()
            for idx, part in enumerate(content):
                fc_resp = getattr(part, "function_response", None)
                if not fc_resp or not getattr(fc_resp, "name", None):
                    continue
                tool_name = str(fc_resp.name)
                queue = self._pending_tool_call_ids.get(tool_name)
                call_id = queue.pop(0) if queue else f"call_{tool_name}_{idx}"
                payload = _to_plain_json(getattr(fc_resp, "response", {}))
                self._messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": json.dumps(payload, default=str),
                    }
                )
            return

        self._messages.append({"role": "user", "content": str(content)})

    async def send_message_async(self, content: Any) -> protos.GenerateContentResponse:
        """Send a turn to the OpenAI-compatible API and normalize into `GenerateContentResponse`."""
        snapshot_messages = copy.deepcopy(self._messages)
        snapshot_pending = {k: list(v) for k, v in self._pending_tool_call_ids.items()}

        def _rollback_outgoing() -> None:
            self._messages = snapshot_messages
            self._pending_tool_call_ids = snapshot_pending

        self._append_outgoing_content(content)

        headers = {"Content-Type": "application/json"}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"

        payload: dict[str, Any] = {
            "model": self._config.model_name,
            "messages": self._messages,
            "temperature": 0.2,
        }
        if self._tools:
            payload["tools"] = self._tools
            payload["tool_choice"] = "auto"

        url = f"{self._config.base_url}/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                for attempt in range(2):
                    try:
                        resp = await client.post(url, headers=headers, json=payload)
                        break
                    except (httpx.TimeoutException, httpx.TransportError):
                        if attempt == 1:
                            raise

            if resp.status_code == 429:
                body_text = resp.text or "429 Too Many Requests"
                retry_after = _parse_retry_after_header_or_body(resp.headers, body_text)
                if retry_after is not None and retry_after <= 60.0:
                    # Add a small buffer so the next call does not hit the exact boundary reset.
                    retry_after = retry_after + 1.0
                is_daily = "per day" in body_text.lower() or "rpd" in body_text.lower() or "tokens per day" in body_text.lower()
                raise ProviderRateLimitError(
                    f"{self._config.provider} rate limit (429): {body_text}",
                    status_code=429,
                    retry_after=retry_after,
                    is_daily_quota=is_daily,
                )

            if resp.status_code >= 400:
                raise RuntimeError(
                    f"{self._config.provider} API error ({resp.status_code}): {resp.text[:500]}"
                )

            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"{self._config.provider} API returned no choices")
        except Exception:
            _rollback_outgoing()
            raise

        message = choices[0].get("message") or {}
        text_content = message.get("content") or ""
        raw_tool_calls = message.get("tool_calls") or []

        # Persist assistant message verbatim so tool_call_id references remain valid
        assistant_entry: dict[str, Any] = {
            "role": "assistant",
            "content": text_content,
        }
        if raw_tool_calls:
            assistant_entry["tool_calls"] = raw_tool_calls
        self._messages.append(assistant_entry)

        parts: list[protos.Part] = []
        if isinstance(text_content, str) and text_content.strip():
            parts.append(protos.Part(text=text_content))

        self._pending_tool_call_ids.clear()
        for idx, tc in enumerate(raw_tool_calls):
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "").strip()
            if not fn_name:
                continue
            call_id = str(tc.get("id") or f"call_{fn_name}_{idx}")
            self._pending_tool_call_ids.setdefault(fn_name, []).append(call_id)

            raw_args = fn.get("arguments")
            parsed_args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                except json.JSONDecodeError:
                    logger.warning("Invalid JSON arguments from %s for %s: %s", self._config.provider, fn_name, raw_args[:200])

            parts.append(
                protos.Part(
                    function_call=protos.FunctionCall(
                        name=fn_name,
                        args=parsed_args,
                    )
                )
            )

        if not parts:
            parts.append(protos.Part(text=""))

        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))

        return protos.GenerateContentResponse(
            candidates=[protos.Candidate(content=protos.Content(parts=parts))],
            usage_metadata=protos.GenerateContentResponse.UsageMetadata(
                prompt_token_count=prompt_tokens,
                candidates_token_count=completion_tokens,
                total_token_count=total_tokens,
            ),
        )


class OpenAICompatibleModel:
    """Cached model handle matching `genai.GenerativeModel.start_chat()`."""

    def __init__(
        self,
        *,
        config: OpenAIProviderConfig,
        tools: list[dict[str, Any]],
        system_instruction: str,
    ) -> None:
        self.config = config
        self._tools = tools
        self._system_instruction = system_instruction

    def start_chat(self, history: list[Any] | None = None) -> OpenAICompatibleChat:
        del history
        return OpenAICompatibleChat(
            config=self.config,
            tools=self._tools,
            system_instruction=self._system_instruction,
        )
