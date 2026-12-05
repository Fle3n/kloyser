"""Консольный режим: диалог с агентом без Telegram (для демо, отладки и проверки нового магазина)."""

from __future__ import annotations

import asyncio
import json
import logging
import sys

from .app import Buttons, Closer
from .config import load_settings
from .store import Chat

HELP = """Пишите как покупатель. Команды:
  /pay            — имитировать оплату последнего заказа (только локальный MCP)
  /tick           — запустить проверку неоплаченных заказов (дожим) сейчас
  /owner <вопрос> — спросить агента-финдиректора («сколько заработали сегодня?»)
  /yes N, /no N   — решение владельца по согласованию N
  /log            — последние решения агента и вызовы MCP
  /quit           — выход"""


class ConsoleOutbox:
    async def to_customer(self, chat: Chat, text: str) -> None:
        print(f"\n🤖 → покупателю: {text}\n")

    async def to_owner(self, text: str, buttons: Buttons | None = None) -> None:
        hint = "  [" + " | ".join(f"{b[0]} = /{'yes' if b[1].endswith('yes') else 'no'} {b[1].split(':')[1]}" for b in buttons) + "]" if buttons else ""
        print(f"\n👤 → владельцу: {text}{hint}\n")


async def chat_loop() -> None:
    settings = load_settings()
    app = Closer(settings)
    app.outbox = ConsoleOutbox()
    tools = await app.start()
    mode = "локальный MCP (мок)" if app.mcp.is_mock else app.mcp.url
    print(f"«{app.shop.name}» · MCP: {mode} · инструменты: {', '.join(tools)}\n{HELP}\n")
    chat = app.store.chat("cli", 1, customer_name="Покупатель")
    loop = asyncio.get_running_loop()
    while True:
        try:
            text = (await loop.run_in_executor(None, input, "вы> ")).strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            continue
        if text in {"/quit", "/exit"}:
            break
        try:
            if text == "/pay":
                if not app.mock:
                    print("Оплатите по ссылке тестовой картой ЮKassa, затем /tick")
                    continue
                orders = [o for o in app.store.orders(chat_key=chat.chat_key) if o.yk_id and o.status == "awaiting_payment"]
                if not orders:
                    print("Нет заказов, ожидающих оплаты")
                    continue
                app.mock.pay(orders[0].yk_id)
                print(f"(оплачен заказ №{orders[0].id} в мок-ЮKassa)")
            elif text == "/tick":
                actions = await app.run_followup_once()
                print(f"(дожим: {len(actions)} действий)")
            elif text.startswith("/owner"):
                print(f"\n📊 финдиректор: {await app.on_owner_message(text[6:].strip() or 'Как дела сегодня?')}\n")
            elif text.startswith(("/yes", "/no")):
                cmd, _, num = text.partition(" ")
                print(f"(владелец) {await app.decide(int(num), cmd == '/yes')}")
            elif text == "/log":
                for e in reversed(app.store.audit_tail(12)):
                    print(f"  {e['ts'][11:19]} {e['kind']:<18} {json.dumps(e['payload'], ensure_ascii=False)[:160]}")
            else:
                chat = app.store.get_chat(chat.chat_key)
                result = await app.on_customer_message(chat, text)
                print(f"\n🤖 [{result.model}] {result.text}\n")
        except Exception as e:  # консоль не должна падать от одной ошибки
            logging.exception("error")
            print(f"Ошибка: {e}")


async def doctor() -> int:
    """Проверка подключений: модель, MCP ЮKassa, Telegram."""
    from .llm import OpenAICompatLLM
    from .mcp_gateway import YooKassaMCP

    s = load_settings()
    ok = True
    try:
        llm = OpenAICompatLLM(s.llm_api_key, s.llm_base_url, s.llm_models, 30)
        r = await llm.chat([{"role": "user", "content": "Ответь одним словом: работает?"}])
        print(f"✅ LLM {r.model}: {r.text.strip()[:40]}")
    except Exception as e:
        ok = False
        print(f"❌ LLM: {e}")
    if s.mcp_token:
        try:
            tools = await YooKassaMCP(s.mcp_url, s.mcp_token).discover()
            print(f"✅ MCP ЮKassa {s.mcp_url}: {len(tools)} инструментов — {', '.join(sorted(tools))}")
        except Exception as e:
            ok = False
            print(f"❌ MCP ЮKassa: {e}")
    else:
        print("⚠️  YOOKASSA_MCP_TOKEN не задан — будет использован локальный MCP (мок)")
    if s.telegram_bot_token:
        try:
            from aiogram import Bot

            async with Bot(s.telegram_bot_token) as bot:
                me = await bot.get_me()
            print(f"✅ Telegram: @{me.username}")
        except Exception as e:
            ok = False
            print(f"❌ Telegram: {e}")
    else:
        print("⚠️  TELEGRAM_BOT_TOKEN не задан")
    return 0 if ok else 1


async def web_only() -> None:
    """Кабинет и веб-чат без Telegram (например, для публичного демо)."""
    from .web import RoutingOutbox, panel_key_for, start_web

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from .app import quiet_connection_resets

    quiet_connection_resets()
    settings = load_settings()
    app = Closer(settings)
    app.outbox = RoutingOutbox(app, None)
    await app.start()
    runner = await start_web(app, settings.web_host, settings.web_port, panel_key_for(app), settings.demo_open_edit)
    try:
        await app.followup_loop()
    finally:
        await runner.cleanup()


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "chat"
    if cmd == "chat":
        asyncio.run(chat_loop())
    elif cmd == "doctor":
        sys.exit(asyncio.run(doctor()))
    elif cmd == "reset-chats":
        from .store import Store

        n = Store(load_settings().db_path).reset_conversations()
        print(f"Переписка очищена ({n} сообщений), корзины пусты. Заказы, каталог и журнал на месте.")
    elif cmd == "web":
        asyncio.run(web_only())
    elif cmd == "bot":
        from .telegram_bot import run

        asyncio.run(run())
    else:
        print("Использование: python -m closer [chat|bot|web|doctor|reset-chats]")
        sys.exit(2)
