"""Шлюз к MCP-серверу ЮKassa.

- Подключение по Streamable HTTP с токеном в заголовке Authorization (токен не попадает в промпты).
- Обнаружение возможностей: агент читает tools/list и включает только доступные функции.
- Журнал каждого вызова (инструмент, длительность, результат) — для разбора решений агента.
- Повторы только для операций чтения. Создающие операции не повторяются вслепую:
  перед повтором ищем уже созданный платёж по номеру заказа, чтобы не выставить счёт дважды.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from mcp import Client

log = logging.getLogger("closer.mcp")

READ_ONLY = {"get_payment", "get_payments", "get_invoice", "get_refund", "get_refunds", "get_receipts",
             "get_payments_list", "get_refunds_list"}
SECRET_KEYS = {"customer"}
# Хакатонный сервер называет списки get_payments / get_refunds, публичная документация — *_list.
# Код пишет одно имя, шлюз сам подставляет то, что реально есть в tools/list.
ALIASES = {
    "get_payments": "get_payments_list", "get_payments_list": "get_payments",
    "get_refunds": "get_refunds_list", "get_refunds_list": "get_refunds",
}


class McpError(RuntimeError):
    """Ошибка вызова инструмента MCP (её текст можно показать владельцу)."""


AuditFn = Callable[[str, dict], Awaitable[None] | None]


def _redact(args: dict) -> dict:
    """Не пишем в журнал персональные данные покупателя."""
    out = {}
    for k, v in args.items():
        if k == "receipt" and isinstance(v, dict):
            out[k] = {**v, "customer": "***"}
        elif k in SECRET_KEYS:
            out[k] = "***"
        else:
            out[k] = v
    return out


def _parse_result(result: Any) -> dict:
    if getattr(result, "is_error", None) or getattr(result, "isError", None):
        texts = [getattr(c, "text", "") for c in getattr(result, "content", []) or []]
        raise McpError(" ".join(t for t in texts if t) or "MCP вернул ошибку")
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        # MCPServer оборачивает не-dict ответы в {"result": ...}
        if set(structured) == {"result"} and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    for c in getattr(result, "content", []) or []:
        text = getattr(c, "text", None)
        if text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
            return data if isinstance(data, dict) else {"result": data}
    return {}


class YooKassaMCP:
    def __init__(self, url: str = "", token: str = "", *, server: Any = None, audit: AuditFn | None = None,
                 timeout: float = 30.0):
        if not server and not token:
            raise ValueError("Нужен токен MCP или локальный сервер")
        self.url = url
        self._token = token
        self._server = server  # локальный MCPServer (мок) — для тестов и офлайн-демо
        self._audit = audit
        self._timeout = timeout
        self.tools: dict[str, dict] = {}

    @property
    def is_mock(self) -> bool:
        return self._server is not None

    @asynccontextmanager
    async def _client(self):
        async with AsyncExitStack() as stack:
            if self._server is not None:
                target: Any = self._server
            else:
                from mcp.client.streamable_http import streamable_http_client
                from mcp.shared._httpx_utils import create_mcp_http_client

                http = await stack.enter_async_context(
                    create_mcp_http_client(headers={"Authorization": f"Bearer {self._token}"})
                )
                target = streamable_http_client(self.url, http_client=http)
            client = await stack.enter_async_context(Client(target, read_timeout_seconds=self._timeout))
            yield client

    async def discover(self) -> dict[str, dict]:
        """tools/list: какие инструменты реально доступны этому магазину."""
        started = time.perf_counter()
        async with self._client() as c:
            listed = await c.list_tools()
        self.tools = {
            t.name: {"description": t.description or "", "schema": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)}
            for t in listed.tools
        }
        await self._log("tools/list", {}, {"tools": sorted(self.tools)}, started, ok=True)
        return self.tools

    def resolve(self, tool: str) -> str:
        if not self.tools or tool in self.tools:
            return tool
        alias = ALIASES.get(tool)
        return alias if alias in self.tools else tool

    def has(self, tool: str) -> bool:
        return self.resolve(tool) in self.tools

    def _params(self, tool: str) -> set[str]:
        schema = (self.tools.get(tool) or {}).get("schema") or {}
        return set((schema.get("properties") or {}).keys())

    async def call(self, tool: str, args: dict | None = None, *, retries: int | None = None) -> dict:
        args = {k: v for k, v in (args or {}).items() if v is not None}
        tool = self.resolve(tool)
        if self.tools and tool not in self.tools:
            raise McpError(f"Инструмент {tool} недоступен на этом MCP-сервере")
        attempts = (retries if retries is not None else (3 if tool in READ_ONLY else 1))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                async with self._client() as c:
                    raw = await c.call_tool(tool, args)
                data = _parse_result(raw)
                await self._log(tool, args, data, started, ok=True)
                return data
            except McpError as e:
                await self._log(tool, args, {"error": str(e)}, started, ok=False)
                raise
            except Exception as e:  # сеть, таймаут, протокол
                last_exc = e
                await self._log(tool, args, {"error": f"{type(e).__name__}: {e}", "attempt": attempt}, started, ok=False)
                if attempt < attempts:
                    await asyncio.sleep(0.5 * 2 ** (attempt - 1))
        raise McpError(f"MCP ЮKassa недоступен ({tool}): {last_exc}")

    async def _log(self, tool: str, args: dict, result: dict, started: float, ok: bool) -> None:
        ms = int((time.perf_counter() - started) * 1000)
        entry = {"tool": tool, "args": _redact(args), "ok": ok, "ms": ms,
                 "result": {k: result.get(k) for k in ("id", "status", "error", "tools") if k in result}}
        log.info("mcp %s ok=%s %dms", tool, ok, ms)
        if self._audit:
            res = self._audit("mcp_call", entry)
            if asyncio.iscoroutine(res):
                await res

    # --- удобные обёртки ---------------------------------------------------------------

    async def list_all(self, tool: str, **filters) -> list[dict]:
        """Постраничный обход get_payments / get_refunds / get_receipts."""
        items: list[dict] = []
        tool = self.resolve(tool)
        cursor_key = "next_cursor" if "next_cursor" in self._params(tool) else "cursor"
        cursor = None
        for _ in range(20):
            page = await self.call(tool, {**filters, "limit": 100, cursor_key: cursor})
            items.extend(page.get("items", []))
            cursor = page.get("next_cursor")
            if not cursor:
                break
        return items
