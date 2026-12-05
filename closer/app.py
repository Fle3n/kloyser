"""Сборка приложения: один объект связывает магазин, MCP, модель, агентов и каналы доставки сообщений."""

from __future__ import annotations

import asyncio
import logging
from decimal import Decimal
from typing import Protocol

from .agent import AgentResult, SalesAgent
from .catalog import CatalogService
from .limits import OrderLimit, ReminderSchedule
from .config import Settings
from .followup import FollowUp, FollowUpAction
from .llm import LLM, OpenAICompatLLM
from .mcp_gateway import McpError, YooKassaMCP
from .mock_yookassa import MockYooKassa
from .owner import OwnerAgent
from .payments import PaymentService
from .shop import Shop, fmt_rub, load_shop
from .store import Chat, Store

log = logging.getLogger("closer")

Buttons = list[tuple[str, str]]  # (текст кнопки, callback-данные)


def quiet_connection_resets() -> None:
    """Windows: asyncio пишет в журнал ConnectionResetError, когда сервер закрывает соединение. Это шум, а не сбой."""
    loop = asyncio.get_running_loop()

    def handler(lp: asyncio.AbstractEventLoop, context: dict) -> None:
        if isinstance(context.get("exception"), ConnectionResetError):
            return
        lp.default_exception_handler(context)

    loop.set_exception_handler(handler)


class Outbox(Protocol):
    """Куда отправлять сообщения: Telegram, консоль, тесты."""

    async def to_customer(self, chat: Chat, text: str) -> None: ...

    async def to_owner(self, text: str, buttons: Buttons | None = None) -> None: ...


class Closer:
    def __init__(self, settings: Settings, *, shop: Shop | None = None, store: Store | None = None,
                 llm: LLM | None = None, mock: MockYooKassa | None = None):
        self.settings = settings
        self.shop = shop or load_shop(settings.shop_dir)
        self.store = store or Store(settings.db_path)
        self.catalog = CatalogService(self.shop, self.store)
        self.catalog.load()
        if settings.mock_mcp or mock is not None:
            self.mock = mock or MockYooKassa(receipts_required=self.shop.receipt.enabled)
            self.mcp = YooKassaMCP(server=self.mock.server, audit=self._audit_mcp)
        else:
            self.mock = None
            self.mcp = YooKassaMCP(settings.mcp_url, settings.mcp_token, audit=self._audit_mcp)
        self.llm = llm or OpenAICompatLLM(settings.llm_api_key, settings.llm_base_url, settings.llm_models,
                                          settings.llm_timeout)
        self.payments = PaymentService(self.mcp, self.shop, self.store)
        self.order_limit = OrderLimit(self.store, self.shop.autopilot_limit or settings.autopilot_limit)
        self.sales = SalesAgent(self.shop, self.store, self.llm, self.payments, self.order_limit)
        self.reminders = ReminderSchedule(self.store, settings.reminder_after)
        self.owner = OwnerAgent(self.shop, self.store, self.llm, self.mcp, self.payments, self.catalog,
                                self.reminders, self.order_limit)
        self.followup = FollowUp(self.shop, self.store, self.llm, self.payments, self.reminders)
        self.outbox: Outbox | None = None

    def _audit_mcp(self, kind: str, entry: dict) -> None:
        self.store.audit(kind, entry)

    async def start(self) -> list[str]:
        tools = await self.mcp.discover()
        await self._sync_refunds()
        return sorted(tools)

    async def _sync_refunds(self) -> None:
        """Сверяет суммы возвратов с ЮKassa: возврат мог пройти до учёта в базе или из личного кабинета."""
        for status in ("paid", "partially_refunded", "refunded"):
            for o in self.store.orders(status=status, limit=200):
                if not o.payment_id:
                    continue
                try:
                    total = await self.payments.refunded_total(o.payment_id)
                except McpError:
                    return
                if total != o.refunded:
                    new_status = o.status if total == 0 else ("refunded" if total >= o.total else "partially_refunded")
                    self.store.update_order(o.id, refunded=str(total), status=new_status)

    # --- входящие ------------------------------------------------------------------------

    async def on_customer_message(self, chat: Chat, text: str) -> AgentResult:
        result = await self.sales.handle(chat, text)
        await self.dispatch(result.events)
        return result

    async def on_owner_message(self, text: str) -> str:
        answer, events = await self.owner.handle(text)
        await self.dispatch(events)
        return answer

    # --- события агентов → уведомления владельцу -----------------------------------------------

    async def dispatch(self, events: list[dict]) -> None:
        if not self.outbox:
            return
        for ev in events:
            t = ev["type"]
            if t == "approval_needed":
                await self._ask_approval(ev["approval_id"])
            elif t == "handoff":
                chat = self.store.get_chat(ev["chat_key"])
                who = chat.customer_name or chat.chat_key
                await self.outbox.to_owner(f"🙋 Нужен человек в диалоге с {who}: {ev.get('reason', '')}")
            elif t == "orders_canceled":
                chat = self.store.get_chat(ev["chat_key"])
                nums = ", ".join(f"№{i}" for i in ev["order_ids"])
                await self.outbox.to_owner(f"🗑 {chat.customer_name or 'Покупатель'} отменил(а) неоплаченные заказы: {nums}")
            elif t == "order_issued":
                o = self.store.order(ev["order_id"])
                await self.outbox.to_owner(f"🧾 Заказ №{o.id} выставлен: {fmt_rub(o.total)} — "
                                           + "; ".join(f"{d['name']} × {d['qty']}" for d in o.lines))
            elif t == "paid":
                await self._notify_paid(ev["order_id"])
            elif t == "error":
                await self.outbox.to_owner(f"⚠️ Ошибка ({ev.get('where')}): {ev.get('error')}")

    async def _ask_approval(self, approval_id: int) -> None:
        a = self.store.approval(approval_id)
        if not a or not self.outbox:
            return
        o = self.store.order(a["order_id"])
        items = "; ".join(f"{d['name']} × {d['qty']}" for d in o.lines)
        if a["kind"] == "large_order":
            text = (f"💰 Крупный заказ №{o.id} на {fmt_rub(o.total)} (лимит для подтверждения {self.order_limit.describe()}).\n"
                    f"{items}\nВыставить счёт покупателю?")
        else:
            part = a["payload"].get("items")
            if part:
                picked = [(d["name"], int(part[d["sku"]]), Decimal(d["unit_price"]) * int(part[d["sku"]]))
                          for d in o.lines if part.get(d["sku"])]
                what = ("частичный, " + fmt_rub(sum((s for *_, s in picked), Decimal("0"))) + ": "
                        + ", ".join(f"{n} × {q}" for n, q, _ in picked))
            else:
                what = f"полный, {fmt_rub(o.total)}"
            text = f"↩️ Возврат по заказу №{o.id} ({what}).\nПричина: {a['payload'].get('reason') or '—'}\nВернуть деньги?"
        await self.outbox.to_owner(text, [("✅ Да", f"ap:{approval_id}:yes"), ("❌ Нет", f"ap:{approval_id}:no")])

    async def _notify_paid(self, order_id: int) -> None:
        o = self.store.order(order_id)
        chat = self.store.get_chat(o.chat_key)
        if self.outbox:
            await self.outbox.to_customer(chat, f"Оплата по заказу №{o.id} получена, спасибо! Чек придёт на "
                                                f"{next(iter((o.customer or {}).values()), 'ваш контакт')}. Скоро свяжемся по доставке.")
            await self.outbox.to_owner(f"✅ Оплачен заказ №{o.id} на {fmt_rub(o.total)}"
                                       + (f" (после {o.reminders} напоминаний)" if o.reminders else ""))

    async def decide(self, approval_id: int, approve: bool) -> str:
        """Решение владельца по кнопке. Только здесь проводятся крупные счета и возвраты."""
        a = self.store.approval(approval_id)
        if not a or not self.store.decide_approval(approval_id, "approved" if approve else "rejected"):
            return "Это решение уже принято."
        o = self.store.order(a["order_id"])
        chat = self.store.get_chat(o.chat_key)
        self.store.audit("owner_decision", {"approval_id": approval_id, "kind": a["kind"], "approve": approve}, o.chat_key)
        if a["kind"] == "large_order":
            if not approve:
                self.store.update_order(o.id, status="canceled")
                if self.outbox:
                    await self.outbox.to_customer(chat, f"К сожалению, заказ №{o.id} сейчас не можем принять. "
                                                        "Владелец магазина свяжется с вами.")
                return f"Заказ №{o.id} отклонён."
            if o.status != "pending_approval":
                return f"Заказ №{o.id} уже в статусе {o.status}."
            try:
                o = await self.payments.issue(o)
            except McpError as e:
                return f"Не удалось выставить счёт: {e}"
            text = f"Заказ №{o.id} подтверждён! Сумма {fmt_rub(o.total)}.\nСсылка на оплату: {o.pay_url}"
            self.store.add_message(chat.chat_key, "assistant", text)  # агент должен помнить, что ссылка отправлена
            if self.outbox:
                await self.outbox.to_customer(chat, text)
            return f"Счёт по заказу №{o.id} отправлен покупателю."
        # возврат
        if not approve:
            return f"Возврат по заказу №{o.id} отклонён."
        try:
            res = await self.payments.refund(o, a["payload"].get("items"), a["payload"].get("reason", ""))
        except McpError as e:
            return f"Возврат не прошёл: {e}"
        if self.outbox:
            await self.outbox.to_customer(chat, f"Оформили возврат {fmt_rub(Decimal(res['refunded_now']))} по заказу №{o.id}. "
                                                "Деньги вернутся на тот же способ оплаты.")
        return f"Возврат {fmt_rub(Decimal(res['refunded_now']))} по заказу №{o.id} проведён (статус ЮKassa: {res.get('status')})."

    # --- фоновый дожим ---------------------------------------------------------------------

    async def run_followup_once(self) -> list[FollowUpAction]:
        actions = await self.followup.tick()
        for a in actions:
            chat = self.store.get_chat(a.chat_key)
            if a.kind == "paid":
                await self._notify_paid(a.order_id)
            elif a.kind == "reminder" and self.outbox:
                await self.outbox.to_customer(chat, a.text)
                await self.outbox.to_owner(f"🔔 Напомнил об оплате заказа №{a.order_id}")
            elif a.kind == "closed" and self.outbox:
                await self.outbox.to_owner(f"🗑 Заказ №{a.order_id} закрыт агентом: {a.text}")
        return actions

    async def followup_loop(self) -> None:
        while True:
            try:
                await self.run_followup_once()
            except Exception:
                log.exception("followup tick failed")
            await asyncio.sleep(self.settings.followup_interval)
