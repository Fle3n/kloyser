"""Клиент языковой модели (OpenAI-совместимый API, по умолчанию RouterAI) с цепочкой резервных моделей."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

log = logging.getLogger("closer.llm")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMReply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    raw_message: dict = field(default_factory=dict)


class LLM(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None = None,
                   temperature: float = 0.2) -> LLMReply: ...


def _parse_args(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"_invalid_json": raw}
    return data if isinstance(data, dict) else {"_value": data}


class OpenAICompatLLM:
    """Пробует модели по очереди: если первая недоступна или ответила ошибкой — берёт следующую."""

    def __init__(self, api_key: str, base_url: str, models: list[str], timeout: float = 45.0):
        from openai import AsyncOpenAI

        if not api_key:
            raise ValueError("LLM_API_KEY не задан")
        self.models = models
        self._client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=1)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None,
                   temperature: float = 0.2) -> LLMReply:
        errors = []
        for model in self.models:
            started = time.perf_counter()
            try:
                kwargs: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
                if tools:
                    kwargs["tools"] = tools
                resp = await self._client.chat.completions.create(**kwargs)
                msg = resp.choices[0].message
                calls = [ToolCall(tc.id, tc.function.name, _parse_args(tc.function.arguments))
                         for tc in (msg.tool_calls or [])]
                log.info("llm %s %.1fs calls=%s", model, time.perf_counter() - started, [c.name for c in calls])
                raw = {"role": "assistant", "content": msg.content or ""}
                if msg.tool_calls:
                    raw["tool_calls"] = [
                        {"id": tc.id, "type": "function",
                         "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"}}
                        for tc in msg.tool_calls
                    ]
                return LLMReply(msg.content or "", calls, model, raw)
            except Exception as e:  # сеть, лимиты, модель недоступна
                log.warning("llm %s failed: %s", model, e)
                errors.append(f"{model}: {type(e).__name__}")
        raise RuntimeError("Все модели недоступны: " + "; ".join(errors))
