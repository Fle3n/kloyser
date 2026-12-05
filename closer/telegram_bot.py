"""Канал Telegram.

Один бот работает в двух режимах сразу:
- Telegram Business — продавец подключает бота к своему аккаунту (Настройки → Telegram для бизнеса → Чат-боты),
  и агент отвечает покупателям в его личных переписках. Если продавец пишет в чат сам, агент замолкает
  в этом чате на 30 минут: человек всегда главнее.
- Витрина — покупатель пишет боту напрямую.
Владелец общается с ботом в личке: вопросы о деньгах, /summary, кнопки подтверждения возвратов и крупных заказов.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import BusinessConnection, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from .app import Buttons, Closer, quiet_connection_resets
from .config import load_settings
from .limits import LimitError
from .money import CartError
from .store import Chat, now_iso
from .storefront import Rows, apply_button, cart_buttons, cart_text, catalog_buttons, catalog_text

log = logging.getLogger("closer.telegram")
HUMAN_TAKEOVER = timedelta(minutes=30)
MSK = timezone(timedelta(hours=3))

OWNER_HELP = """Я — Клоузер, ИИ-продавец вашего магазина.
• Подключите меня к своему аккаунту: Настройки → Telegram для бизнеса → Чат-боты — и я буду отвечать покупателям в ваших личных чатах.
• Или дайте покупателям ссылку на этого бота.
Спрашивайте меня о деньгах обычными словами: «сколько заработали за неделю?», «кто не оплатил?», «верни деньги по заказу 5».
Каталог тоже веду я: «добавь свечу „Кедр“ за 1590», «подними лаванду до 950», «хвоя закончилась».
Команды: /summary — сводка за сегодня, /orders — последние заказы, /log — журнал решений агента,
/limit 20000 — лимит крупного заказа: дороже — счёт только после вашей кнопки (/limit 0 — без лимита).
/reminders 10м 24ч — когда напоминать неоплатившим (/reminders 0 — не напоминать).
/buyer — посмотреть на бота глазами покупателя (сделать тестовый заказ), /owner — вернуться в режим владельца."""

BUYER_HELP = ("🛒 Режим покупателя. Пишите как клиент магазина: «хочу две лавандовые свечи» — или выбирайте в /catalog. "
              "Уведомления владельца и кнопки подтверждения продолжат приходить сюда же. "
              "Оплатить счёт можно тестовой картой ЮKassa. Вернуться: /owner")


BUYER_COMMANDS = [BotCommand(command="catalog", description="Ассортимент и цены"),
                  BotCommand(command="cart", description="Моя корзина"),
                  BotCommand(command="start", description="Начать сначала")]
OWNER_COMMANDS = [BotCommand(command="summary", description="Сводка за сегодня"),
                  BotCommand(command="orders", description="Последние заказы"),
                  BotCommand(command="log", description="Журнал решений агента"),
                  BotCommand(command="limit", description="Лимит крупного заказа (0 — без лимита)"),
                  BotCommand(command="reminders", description="Когда напоминать об оплате"),
                  BotCommand(command="buyer", description="Режим покупателя (тестовый заказ)"),
                  BotCommand(command="owner", description="Режим владельца"),
                  *BUYER_COMMANDS[:2]]


def keyboard(rows: Rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row]
                                                 for row in rows])


async def setup_commands(bot: Bot, owner_id: int | None) -> None:
    """Меню команд: покупателям — каталог и корзина, владельцу — ещё и отчёты."""
    try:
        await bot.set_my_commands(BUYER_COMMANDS, scope=BotCommandScopeDefault())
        if owner_id:
            await bot.set_my_commands(OWNER_COMMANDS, scope=BotCommandScopeChat(chat_id=owner_id))
    except Exception:
        log.exception("set_my_commands failed")


class TelegramOutbox:
    def __init__(self, bot: Bot, app: Closer):
        self.bot = bot
        self.app = app

    async def to_customer(self, chat: Chat, text: str) -> None:
        kwargs = {"business_connection_id": chat.business_connection_id} if chat.channel == "tgbiz" else {}
        await self.bot.send_message(chat.chat_id, text, **kwargs)

    async def to_owner(self, text: str, buttons: Buttons | None = None) -> None:
        owner = self.app.settings.owner_telegram_id
        if not owner:
            log.warning("OWNER_TELEGRAM_ID не задан, уведомление пропущено: %s", text)
            return
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in buttons]]) if buttons else None
        await self.bot.send_message(owner, text, reply_markup=markup)


def _paused(chat: Chat) -> bool:
    return bool(chat.paused_until) and chat.paused_until > now_iso()


async def _typing(bot: Bot, chat_id: int, business_connection_id: str | None = None) -> None:
    try:
        await bot.send_chat_action(chat_id, "typing", business_connection_id=business_connection_id)
    except Exception:  # индикатор набора — не критично
        pass


def build_dispatcher(app: Closer, bot: Bot) -> Dispatcher:
    dp = Dispatcher()
    owners: dict[str, int] = {}  # business_connection_id → id владельца аккаунта
    if app.settings.owner_telegram_id is None and app.store.get_kv("owner_telegram_id"):
        app.settings.owner_telegram_id = int(app.store.get_kv("owner_telegram_id"))

    def is_owner(user_id: int | None) -> bool:
        return user_id is not None and user_id == app.settings.owner_telegram_id

    def claim_owner(user_id: int) -> None:
        """Без OWNER_TELEGRAM_ID владельцем становится первый, кто запустил бота или подключил его к Business."""
        if app.settings.owner_telegram_id is None:
            app.settings.owner_telegram_id = user_id
            app.store.set_kv("owner_telegram_id", str(user_id))
            app.store.audit("owner_claimed", {"user": user_id})

    def buyer_mode(user_id: int) -> bool:
        return app.store.get_kv(f"buyer_mode:{user_id}") == "1"

    async def answer_customer(chat: Chat, text: str) -> None:
        await _typing(bot, chat.chat_id, chat.business_connection_id if chat.channel == "tgbiz" else None)
        try:
            result = await app.on_customer_message(chat, text)
            reply = result.text
        except Exception:
            log.exception("agent failed")
            reply = "Секунду, уточню и вернусь к вам 🙏"
            await app.outbox.to_owner(f"⚠️ Агент не смог ответить в чате {chat.customer_name or chat.chat_id}, ответьте сами.")
        if reply:
            await app.outbox.to_customer(chat, reply)

    # --- Telegram Business ---------------------------------------------------------------

    @dp.business_connection()
    async def on_connection(conn: BusinessConnection) -> None:
        owners[conn.id] = conn.user.id
        claim_owner(conn.user.id)
        state = "подключён" if conn.is_enabled else "отключён"
        app.store.audit("business_connection", {"id": conn.id, "user": conn.user.id, "enabled": conn.is_enabled})
        await bot.send_message(conn.user.id, f"Клоузер {state} к вашему аккаунту. "
                                             "Если напишете покупателю сами — я замолчу в этом чате на 30 минут.")

    @dp.business_message()
    async def on_business_message(message: Message) -> None:
        conn_id = message.business_connection_id
        if conn_id not in owners:
            try:
                conn = await bot.get_business_connection(conn_id)
                owners[conn_id] = conn.user.id
            except Exception:
                log.exception("cannot resolve business connection")
                return
        if not message.text:
            return
        chat = app.store.chat("tgbiz", message.chat.id, business_connection_id=conn_id,
                              customer_name=message.chat.first_name)
        if message.from_user and message.from_user.id == owners[conn_id]:
            # продавец ответил сам — уступаем ему диалог
            until = (datetime.now(timezone.utc) + HUMAN_TAKEOVER).isoformat(timespec="seconds")
            app.store.pause(chat.chat_key, until)
            app.store.add_message(chat.chat_key, "assistant", message.text)
            return
        if _paused(chat):
            app.store.add_message(chat.chat_key, "user", message.text)
            return
        await answer_customer(chat, message.text)

    # --- владелец --------------------------------------------------------------------------

    @dp.callback_query(F.data.startswith("ap:"))
    async def on_decision(cb: CallbackQuery) -> None:
        if not is_owner(cb.from_user.id):
            await cb.answer("Только владелец магазина", show_alert=True)
            return
        _, approval_id, verdict = cb.data.split(":")
        await cb.answer("Выполняю…")
        result = await app.decide(int(approval_id), verdict == "yes")
        if cb.message:
            await cb.message.edit_reply_markup(reply_markup=None)
            await cb.message.answer(result)

    @dp.message(Command("summary"), F.chat.type == "private")
    async def on_summary(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        await _typing(bot, message.chat.id)
        await message.answer(await app.on_owner_message("Дай сводку за сегодня: выручка, оплаты, кто не оплатил, что сделать."))

    @dp.message(Command("orders"), F.chat.type == "private")
    async def on_orders(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        rows = [f"№{o.id} · {o.total} ₽ · {o.status} · напоминаний {o.reminders}" for o in app.store.orders(limit=10)]
        await message.answer("\n".join(rows) or "Заказов пока нет")

    @dp.message(Command("log"), F.chat.type == "private")
    async def on_log(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        lines = []
        for e in reversed(app.store.audit_tail(15)):
            p = e["payload"]
            what = p.get("tool") or p.get("decision") or p.get("flags") or ""
            lines.append(f"{e['ts'][11:16]} {e['kind']} {what}")
        await message.answer("\n".join(lines) or "Журнал пуст")

    @dp.message(Command("limit"), F.chat.type == "private")
    async def on_limit(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        arg = (message.text or "").partition(" ")[2].strip()
        if not arg:
            await message.answer(f"Лимит крупного заказа: {app.order_limit.describe()}.\n"
                                 "Дороже — счёт выставляется только после вашей кнопки «Да».\n"
                                 "Изменить: /limit 20000, без лимита: /limit 0")
            return
        try:
            app.order_limit.set(arg)
        except LimitError as e:
            await message.answer(str(e))
            return
        if app.order_limit.get() is None:
            await message.answer("Готово: лимита нет — агент выставляет счёт на любую сумму сам.")
        else:
            await message.answer(f"Готово: заказы дороже {app.order_limit.describe()} — только после вашей кнопки «Да».")

    @dp.message(Command("reminders"), F.chat.type == "private")
    async def on_reminders(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        arg = (message.text or "").partition(" ")[2].strip()
        if not arg:
            await message.answer("Напоминания об оплате: " + app.reminders.describe() + ". Ночью агент не пишет."
                                 + chr(10) + "Изменить: /reminders 10м 24ч, выключить: /reminders 0")
            return
        try:
            app.reminders.set(arg)
        except LimitError as e:
            await message.answer(str(e))
            return
        await message.answer("Готово: " + app.reminders.describe() + ".")

    @dp.message(Command("buyer"), F.chat.type == "private")
    async def on_buyer(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        app.store.set_kv(f"buyer_mode:{message.from_user.id}", "1")
        await message.answer(BUYER_HELP)

    @dp.message(Command("owner"), F.chat.type == "private")
    async def on_owner_mode(message: Message) -> None:
        if not is_owner(message.from_user.id):
            return
        app.store.set_kv(f"buyer_mode:{message.from_user.id}", "0")
        await message.answer("👤 Режим владельца. Спрашивайте о деньгах: «сколько заработали сегодня?», /summary, /orders, /log")

    # --- витрина: ассортимент и корзина кнопками ----------------------------------------------

    def buyer_chat(chat_id: int, first_name: str | None) -> Chat:
        return app.store.chat("tg", chat_id, customer_name=first_name)

    async def send_catalog(chat: Chat) -> None:
        await bot.send_message(chat.chat_id, catalog_text(app.shop, chat.cart), reply_markup=keyboard(catalog_buttons(app.shop)))

    async def send_cart(chat: Chat) -> None:
        await bot.send_message(chat.chat_id, cart_text(app.shop, chat.cart),
                               reply_markup=keyboard(cart_buttons(app.shop, chat.cart)))

    @dp.message(Command("catalog"), F.chat.type == "private")
    async def on_catalog(message: Message) -> None:
        await send_catalog(buyer_chat(message.chat.id, message.from_user.first_name))

    @dp.message(Command("cart"), F.chat.type == "private")
    async def on_cart(message: Message) -> None:
        await send_cart(buyer_chat(message.chat.id, message.from_user.first_name))

    @dp.callback_query(F.data.regexp(r"^(add|dec|clear|cart|catalog|checkout)(:|$)"))
    async def on_shop_button(cb: CallbackQuery) -> None:
        action, _, sku = cb.data.partition(":")
        chat = buyer_chat(cb.message.chat.id, cb.from_user.first_name)
        if action == "catalog":
            await cb.answer()
            await send_catalog(chat)
            return
        if action == "cart":
            await cb.answer()
            await send_cart(chat)
            return
        if action == "checkout":
            if not chat.cart.items:
                await cb.answer("Корзина пуста — выберите что-нибудь в каталоге", show_alert=True)
                return
            await cb.answer("Оформляем")
            await answer_customer(chat, "Хочу оформить заказ — товары уже выбрал в корзине кнопками.")
            return
        try:
            note = apply_button(app.shop, chat.cart, action, sku)
        except CartError as e:
            await cb.answer(str(e), show_alert=True)
            return
        app.store.save_cart(chat.chat_key, chat.cart)
        app.store.audit("button", {"action": action, "sku": sku}, chat.chat_key)
        await cb.answer(note)
        # обновляем то сообщение, на котором нажали кнопку: каталог показывает итог корзины, корзина — состав
        try:
            if cb.message.text and cb.message.text.startswith("🛒"):
                await cb.message.edit_text(cart_text(app.shop, chat.cart),
                                           reply_markup=keyboard(cart_buttons(app.shop, chat.cart)))
            else:
                await cb.message.edit_text(catalog_text(app.shop, chat.cart),
                                           reply_markup=keyboard(catalog_buttons(app.shop)))
        except Exception:  # «message is not modified» и подобное — не страшно
            pass

    @dp.message(CommandStart(), F.chat.type == "private")
    async def on_start(message: Message) -> None:
        claim_owner(message.from_user.id)
        await setup_commands(bot, app.settings.owner_telegram_id)
        if is_owner(message.from_user.id) and not buyer_mode(message.from_user.id):
            await message.answer(OWNER_HELP)
            return
        chat = buyer_chat(message.chat.id, message.from_user.first_name)
        await answer_customer(chat, "Здравствуйте!")
        await send_catalog(app.store.get_chat(chat.chat_key))

    @dp.message(F.chat.type == "private", F.text)
    async def on_private(message: Message) -> None:
        if is_owner(message.from_user.id) and not buyer_mode(message.from_user.id):
            await _typing(bot, message.chat.id)
            await message.answer(await app.on_owner_message(message.text))
            return
        chat = app.store.chat("tg", message.chat.id, customer_name=message.from_user.first_name)
        await answer_customer(chat, message.text)

    return dp


async def daily_summary_loop(app: Closer, hour: int = 9) -> None:
    """Утренняя сводка владельцу без запроса — агент сам приходит с цифрами."""
    while True:
        now = datetime.now(MSK)
        target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            text = await app.on_owner_message("Утренняя сводка за вчера: выручка, оплаты, возвраты, кто не оплатил и что сделать сегодня.")
            await app.outbox.to_owner("☀️ " + text)
        except Exception:
            log.exception("daily summary failed")


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = load_settings()
    if not settings.telegram_bot_token:
        raise SystemExit("Укажите TELEGRAM_BOT_TOKEN в .env")
    quiet_connection_resets()
    app = Closer(settings)
    tools = await app.start()
    log.info("MCP: %s, инструменты: %s", "мок" if app.mcp.is_mock else settings.mcp_url, ", ".join(tools))
    from .web import RoutingOutbox, panel_key_for, start_web

    async with Bot(settings.telegram_bot_token) as bot:
        app.outbox = RoutingOutbox(app, TelegramOutbox(bot, app))
        dp = build_dispatcher(app, bot)
        await setup_commands(bot, app.settings.owner_telegram_id)
        runner = await start_web(app, settings.web_host, settings.web_port, panel_key_for(app), settings.demo_open_edit)
        background = [asyncio.create_task(app.followup_loop()), asyncio.create_task(daily_summary_loop(app))]
        try:
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        finally:
            for t in background:
                t.cancel()
            await runner.cleanup()
