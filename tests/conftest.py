import itertools
from decimal import Decimal
from pathlib import Path

import pytest

from closer.app import Closer
from closer.config import Settings
from closer.llm import LLMReply, ToolCall
from closer.mock_yookassa import MockYooKassa
from closer.shop import load_shop
from closer.store import Store

ROOT = Path(__file__).resolve().parent.parent
_ids = itertools.count(1)


def call(tool: str, /, **args) -> LLMReply:
    """Ответ модели с вызовом инструмента."""
    tc = ToolCall(f"call_{next(_ids)}", tool, args)
    return LLMReply("", [tc], "scripted", {"role": "assistant", "content": "", "tool_calls": [
        {"id": tc.id, "type": "function", "function": {"name": tool, "arguments": "{}"}}]})


def say(text: str) -> LLMReply:
    return LLMReply(text, [], "scripted", {"role": "assistant", "content": text})


class ScriptedLLM:
    """Детерминированная «модель» для тестов: отдаёт заранее заданные ответы по очереди."""

    def __init__(self, *replies: LLMReply):
        self.replies = list(replies)
        self.seen: list[list[dict]] = []

    def push(self, *replies: LLMReply) -> None:
        self.replies.extend(replies)

    async def chat(self, messages, tools=None, temperature=0.2) -> LLMReply:
        self.seen.append(messages)
        if not self.replies:
            raise RuntimeError("ScriptedLLM: ответы закончились")
        return self.replies.pop(0)


class MemoryOutbox:
    def __init__(self):
        self.customer: list[tuple[str, str]] = []
        self.owner: list[tuple[str, list | None]] = []

    async def to_customer(self, chat, text):
        self.customer.append((chat.chat_key, text))

    async def to_owner(self, text, buttons=None):
        self.owner.append((text, buttons))


@pytest.fixture
def shop():
    return load_shop(ROOT / "shops" / "demo")


@pytest.fixture
async def make_app(shop):
    async def factory(*replies: LLMReply, autopilot_limit: str = "15000") -> Closer:
        settings = Settings(llm_api_key="test", autopilot_limit=Decimal(autopilot_limit), reminder_after=[60, 3600])
        shop.autopilot_limit = Decimal(autopilot_limit)
        app = Closer(settings, shop=shop, store=Store(":memory:"), llm=ScriptedLLM(*replies), mock=MockYooKassa())
        app.outbox = MemoryOutbox()
        await app.start()
        return app

    return factory
