"""Автономный дожим: агент сам следит за неоплаченными заказами.

Каждые N секунд код проверяет статус оплаты через MCP. Для неоплаченных заказов, у которых
подошло время напоминания, модель решает, что делать: напомнить (и каким текстом), подождать
или закрыть заказ. Код ограничивает её решения: не больше напоминаний, чем в расписании,
и никаких сообщений ночью.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .limits import ReminderSchedule
from .llm import LLM
from .mcp_gateway import McpError
from .payments import PaymentService
from .shop import Shop, fmt_rub
from .store import Order, Store, now_iso

log = logging.getLogger("closer.followup")
MSK = timezone(timedelta(hours=3))

DECIDE_TOOLS = [
    {"type": "function", "function": {
        "name": "send_reminder", "description": "Отправить покупателю короткое напоминание об оплате",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "wait", "description": "Пока не писать покупателю",
        "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}}},
    {"type": "function", "function": {
        "name": "close_order", "description": "Закрыть заказ: покупатель явно отказался",
        "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}}},
]


@dataclass
class FollowUpAction:
    order_id: int
    chat_key: str
    kind: str  # paid | reminder | closed | expired
    text: str = ""


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


class FollowUp:
    def __init__(self, shop: Shop, store: Store, llm: LLM, payments: PaymentService,
                 schedule: "list[int] | ReminderSchedule", quiet_hours: tuple[int, int] | None = (22, 9)):
        self.shop = shop
        self.store = store
        self.llm = llm
        self.payments = payments
        self._schedule = schedule
        self.quiet_hours = quiet_hours

    @property
    def schedule(self) -> list[int]:
        src = self._schedule
        return src.get() if hasattr(src, "get") else list(src)

    def _quiet(self, now: datetime) -> bool:
        if not self.quiet_hours:
            return False
        h = now.astimezone(MSK).hour
        start, end = self.quiet_hours
        return h >= start or h < end

    def _due(self, order: Order, now: datetime) -> bool:
        if order.reminders >= len(self.schedule):
            return False
        return now - _parse(order.created_at) >= timedelta(seconds=self.schedule[order.reminders])

    async def tick(self, now: datetime | None = None) -> list[FollowUpAction]:
        now = now or datetime.now(timezone.utc)
        actions: list[FollowUpAction] = []
        watched = (self.store.orders(status="awaiting_payment") + self.store.orders(status="replaced", limit=30)
                   + [o for o in self.store.orders(status="canceled", limit=30) if o.yk_id])
        for order in watched:
            try:
                fresh = await self.payments.refresh(order)
            except McpError as e:
                log.warning("refresh order %s failed: %s", order.id, e)
                continue
            if order.status in {"replaced", "canceled"}:
                if fresh.status == "paid":  # покупатель оплатил старую ссылку — сообщим владельцу
                    actions.append(FollowUpAction(order.id, order.chat_key, "paid"))
                continue
            if fresh.status == "paid":
                actions.append(FollowUpAction(order.id, order.chat_key, "paid"))
                self.store.audit("followup", {"order_id": order.id, "decision": "paid"}, order.chat_key)
                continue
            if fresh.status in {"expired", "canceled"}:
                actions.append(FollowUpAction(order.id, order.chat_key, "expired"))
                continue
            if self._due(fresh, now) and not self._quiet(now):
                action = await self._decide(fresh, now)
                if action:
                    actions.append(action)
        return actions

    async def _decide(self, order: Order, now: datetime) -> FollowUpAction | None:
        age_min = int((now - _parse(order.created_at)).total_seconds() // 60)
        items = "; ".join(f"{d['name']} × {d['qty']}" for d in order.lines)
        history = self.store.history(order.chat_key, limit=8)
        convo = "\n".join(f"{'Покупатель' if m['role'] == 'user' else 'Магазин'}: {m['content']}" for m in history)
        prompt = [
            {"role": "system", "content": (
                f"Ты — ИИ-продавец магазина «{self.shop.name}». Тон: {self.shop.tone}. "
                "Ты решаешь, напомнить ли покупателю о неоплаченном заказе. Напоминание — 1–2 предложения, "
                "по-человечески, с учётом переписки, без давления и без выдуманных скидок. Ссылку код добавит сам. "
                "Если покупатель явно отказался — close_order. Если просил подождать (зарплата, позже) — wait.")},
            {"role": "user", "content": (
                f"Заказ №{order.id}: {items}, сумма {fmt_rub(order.total)}. Выставлен {age_min} мин назад. "
                f"Напоминаний уже было: {order.reminders} из {len(self.schedule)}.\n\nПереписка:\n{convo or '(нет)'}")},
        ]
        try:
            reply = await self.llm.chat(prompt, DECIDE_TOOLS, temperature=0.5)
        except Exception as e:  # модель недоступна — напомним шаблоном, деньги важнее красоты
            log.warning("followup llm failed: %s", e)
            reply = None
        call = reply.tool_calls[0] if reply and reply.tool_calls else None
        decision = call.name if call else "send_reminder"
        args = call.arguments if call else {}
        self.store.audit("followup", {"order_id": order.id, "decision": decision, "args": args,
                                      "model": reply.model if reply else None}, order.chat_key)
        if decision == "wait":
            # Модель решила подождать: сдвигаем этот шаг расписания, не теряя следующие.
            self.store.update_order(order.id, reminders=order.reminders + 1, last_reminder_at=now_iso())
            return None
        if decision == "close_order":
            self.store.update_order(order.id, status="canceled")
            return FollowUpAction(order.id, order.chat_key, "closed", args.get("reason", ""))
        text = (args.get("text") or (reply.text if reply else "") or
                f"Напоминаю про заказ №{order.id} на {fmt_rub(order.total)} — ссылка ниже.").strip()
        if order.pay_url and order.pay_url not in text:
            text += f"\n{order.pay_url}"
        self.store.update_order(order.id, reminders=order.reminders + 1, last_reminder_at=now_iso())
        self.store.add_message(order.chat_key, "assistant", text)
        return FollowUpAction(order.id, order.chat_key, "reminder", text)


def summarize_actions(actions: list[FollowUpAction]) -> str:
    return json.dumps([a.__dict__ for a in actions], ensure_ascii=False)
