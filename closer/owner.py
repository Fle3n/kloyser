"""Агент-финдиректор для владельца: отвечает на вопросы о деньгах по данным ЮKassa.

Цифры считает код по get_payments / get_refunds, модель только выбирает,
какие данные нужны, и объясняет их человеческим языком. Возврат денег — всегда через кнопку
подтверждения: модель может его подготовить, но не провести.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .agent import plain
from .llm import LLM
from .mcp_gateway import McpError, YooKassaMCP
from .payments import PaymentService
from .shop import Shop, fmt_rub
from .catalog import CatalogService
from .limits import LimitError, OrderLimit, ReminderSchedule
from .store import Store

MSK = timezone(timedelta(hours=3))
PERIODS = {"today": "сегодня", "yesterday": "вчера", "7d": "последние 7 дней", "30d": "последние 30 дней"}


def _fn(name, description, properties=None, required=None):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties or {}, "required": required or []}}}


OWNER_TOOLS = [
    _fn("sales_report", "Выручка, число оплат, средний чек, возвраты и воронка заказов за период",
        {"period": {"type": "string", "enum": list(PERIODS)}}, ["period"]),
    _fn("list_orders", "Последние заказы магазина, можно отфильтровать по статусу",
        {"status": {"type": "string", "enum": ["awaiting_payment", "paid", "pending_approval", "canceled",
                                               "expired", "refunded", "partially_refunded"]}}),
    _fn("order_details", "Подробности заказа, статус оплаты и чеки из ЮKassa",
        {"order_id": {"type": "integer"}}, ["order_id"]),
    _fn("prepare_refund", "Подготовить возврат по заказу. Деньги вернутся только после нажатия кнопки владельцем.",
        {"order_id": {"type": "integer"},
         "items": {"type": "object", "description": "Частичный возврат: {артикул: количество}. Пусто — полный возврат.",
                   "additionalProperties": {"type": "integer"}},
         "reason": {"type": "string"}}, ["order_id"]),
    _fn("list_products", "Текущий каталог: артикулы, названия, цены, наличие"),
    _fn("save_product", "Добавить новый товар (без sku) или изменить существующий (с sku): название, цену, "
        "синонимы, описание, наличие. Передавай только то, что владелец просит изменить.",
        {"sku": {"type": "string", "description": "Артикул существующего товара; не указывай для нового"},
         "name": {"type": "string"},
         "price": {"type": "string", "description": "Цена в рублях, например 1590"},
         "aliases": {"type": "array", "items": {"type": "string"},
                     "description": "Как покупатели могут называть товар"},
         "description": {"type": "string"},
         "in_stock": {"type": "boolean"},
         "payment_subject": {"type": "string", "enum": ["commodity", "service", "job"]}}),
    _fn("set_order_limit", "Изменить лимит крупного заказа: дороже этой суммы счёт выставляется только после "
        "подтверждения владельца кнопкой. 0 — без лимита.",
        {"amount": {"type": "string", "description": "Сумма в рублях, например 20000; 0 — без лимита"}}, ["amount"]),
    _fn("set_reminders", "Изменить, когда агент напоминает неоплатившим покупателям: время после выставления счёта, "
        "например «10 мин, 24 ч». 0 — не напоминать.",
        {"schedule": {"type": "string", "description": "Например: 10 мин, 3 ч, 1 дн; 0 — выключить"}}, ["schedule"]),
    _fn("remove_product", "Убрать товар из каталога (покупатели больше не смогут его заказать)",
        {"sku": {"type": "string"}}, ["sku"]),
]


def period_start(period: str, now: datetime | None = None) -> tuple[datetime, datetime | None]:
    """Начало и конец периода; конец None означает «по текущий момент»."""
    now = (now or datetime.now(timezone.utc)).astimezone(MSK)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        return midnight, None
    if period == "yesterday":
        return midnight - timedelta(days=1), midnight
    days = 7 if period == "7d" else 30
    return now - timedelta(days=days), None


def _hhmm(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone(MSK).strftime("%H:%M")
    except ValueError:
        return "?"


def iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class OwnerAgent:
    def __init__(self, shop: Shop, store: Store, llm: LLM, mcp: YooKassaMCP, payments: PaymentService,
                 catalog: CatalogService | None = None, reminder_schedule: ReminderSchedule | None = None,
                 order_limit: OrderLimit | None = None):
        self.shop = shop
        self.store = store
        self.llm = llm
        self.mcp = mcp
        self.payments = payments
        self.catalog = catalog
        self.reminder_schedule = reminder_schedule
        self.order_limit = order_limit

    async def sales_report(self, period: str) -> dict:
        start, end = period_start(period)
        payments = await self.mcp.list_all("get_payments", created_at_gte=iso_z(start), created_at_lte=iso_z(end))
        ok = [p for p in payments if p.get("status") == "succeeded"]
        revenue = sum((Decimal(p["amount"]["value"]) for p in ok), Decimal("0"))
        refunds = await self.mcp.list_all("get_refunds", created_at_gte=iso_z(start), created_at_lte=iso_z(end))
        refunded = sum((Decimal(r["amount"]["value"]) for r in refunds if r.get("status") == "succeeded"), Decimal("0"))
        local = [o for o in self.store.orders(limit=1000) if start.astimezone(timezone.utc).isoformat() <= o.created_at]
        issued = [o for o in local if o.yk_id]
        paid = [o for o in issued if o.status in {"paid", "refunded", "partially_refunded"}]
        rescued = [o for o in paid if o.reminders > 0]
        return {
            "period": PERIODS.get(period, period),
            "revenue": fmt_rub(revenue), "payments_succeeded": len(ok),
            "payments_pending_or_canceled": len(payments) - len(ok),
            "avg_check": fmt_rub(revenue / len(ok)) if ok else "—",
            "refunds": fmt_rub(refunded), "refunds_count": len(refunds),
            "agent_orders_issued": len(issued), "agent_orders_paid": len(paid),
            "agent_conversion": f"{round(100 * len(paid) / len(issued))}%" if issued else "—",
            "paid_after_reminder": len(rescued),
            "rescued_revenue": fmt_rub(sum((o.total for o in rescued), Decimal("0"))),
            "awaiting_payment": len([o for o in local if o.status == "awaiting_payment"]),
        }

    async def _tool(self, name: str, args: dict, events: list[dict]) -> dict:
        try:
            if name == "sales_report":
                return await self.sales_report(args.get("period", "today"))
            if name == "list_orders":
                return {"orders": [{"id": o.id, "total": fmt_rub(o.total), "status": o.status,
                                    "items": "; ".join(f"{d['name']} × {d['qty']}" for d in o.lines),
                                    "created_at": o.created_at, "reminders": o.reminders}
                                   for o in self.store.orders(status=args.get("status"), limit=15)]}
            if name == "order_details":
                o = self.store.order(int(args["order_id"]))
                o = await self.payments.refresh(o)
                receipts = await self.payments.receipts(o)
                return {"id": o.id, "status": o.status, "total": fmt_rub(o.total), "kind": o.kind, "yk_id": o.yk_id,
                        "items": o.lines, "reminders": o.reminders, "paid_at": o.paid_at,
                        "receipts": [{"type": r.get("type"), "status": r.get("status"),
                                      "fiscal_document_number": r.get("fiscal_document_number")} for r in receipts]}
            if name == "prepare_refund":
                o = self.store.order(int(args["order_id"]))
                if o.status not in {"paid", "partially_refunded"}:
                    return {"ok": False, "error": f"Заказ №{o.id} в статусе {o.status}, вернуть нельзя"}
                items = {str(k).upper(): int(v) for k, v in (args.get("items") or {}).items()} or None
                approval_id = self.store.add_approval("refund", {"items": items, "reason": args.get("reason", ""),
                                                                 "total": str(o.total)},
                                                      chat_key=o.chat_key, order_id=o.id)
                events.append({"type": "approval_needed", "approval_id": approval_id, "order_id": o.id})
                return {"ok": True, "note": "Кнопка подтверждения возврата отправлена владельцу."}
            if name == "set_reminders":
                if self.reminder_schedule is None:
                    return {"ok": False, "error": "Настройка напоминаний недоступна"}
                self.reminder_schedule.set(args.get("schedule"))
                return {"ok": True, "reminders": self.reminder_schedule.describe()}
            if name == "set_order_limit":
                if self.order_limit is None:
                    return {"ok": False, "error": "Настройка лимита недоступна"}
                self.order_limit.set(args.get("amount"))
                return {"ok": True, "limit": self.order_limit.describe()}
            if name in {"list_products", "save_product", "remove_product"} and self.catalog is None:
                return {"ok": False, "error": "Каталог недоступен"}
            if name == "list_products":
                return {"products": self.catalog.items()}
            if name == "save_product":
                fields = {k: args[k] for k in ("sku", "name", "price", "aliases", "description", "in_stock",
                                               "payment_subject") if args.get(k) not in (None, "")}
                is_new = "sku" not in fields
                p = self.catalog.save(**fields)
                return {"ok": True, "action": "добавлен" if is_new else "изменён",
                        "product": {"sku": p.sku, "name": p.name, "price": fmt_rub(p.price), "in_stock": p.in_stock,
                                    "aliases": list(p.aliases)}}
            if name == "remove_product":
                p = self.catalog.remove(str(args["sku"]))
                return {"ok": True, "removed": f"{p.sku} {p.name}"}
        except (McpError, IndexError, KeyError, ValueError, LimitError) as e:
            return {"ok": False, "error": str(e) or type(e).__name__}
        return {"ok": False, "error": f"Неизвестный инструмент {name}"}

    async def handle(self, text: str) -> tuple[str, list[dict]]:
        messages = [
            {"role": "system", "content": (
                f"Ты — помощник владельца магазина «{self.shop.name}». Отвечаешь на вопросы о продажах, "
                "оплатах, возвратах и чеках и ведёшь каталог товаров (добавить, изменить цену, снять с продажи). "
                "Все цифры бери только из инструментов, ничего не придумывай. Перед изменением каталога найди "
                "товар через list_products; если неясно, какой товар имеется в виду, — уточни. После изменения "
                "коротко подтверди, что именно поменялось. "
                f"Лимит крупного заказа сейчас: {self.order_limit.describe() if self.order_limit else 'не задан'} "
                "(дороже — счёт только после кнопки владельца; 0 — без лимита), владелец может его изменить. "
                f"Неоплатившим покупателям агент сам напоминает об оплате ({self._schedule_text()}; владелец может "
                "изменить расписание) — "
                "не советуй владельцу напоминать вручную. Данные меняются со временем: прошлые ответы в истории "
                "(время в квадратных скобках) были верны на свой момент — не называй их ошибкой и не извиняйся. "
                "Отвечай коротко, по делу, с выводом и одной рекомендацией, если она уместна. Без markdown-таблиц. "
                f"Сейчас {datetime.now(MSK):%d.%m.%Y %H:%M} МСК.")},
            *[{"role": m["role"], "content": f"[{_hhmm(m['ts'])}] {m['content']}"}
              for m in self.store.history_ts("owner", limit=10)],
            {"role": "user", "content": text},
        ]
        events: list[dict] = []
        answer = ""
        for _ in range(5):
            reply = await self.llm.chat(messages, OWNER_TOOLS)
            if not reply.tool_calls:
                answer = reply.text
                break
            messages.append(reply.raw_message)
            for call in reply.tool_calls:
                result = await self._tool(call.name, call.arguments, events)
                self.store.audit("owner_tool", {"tool": call.name, "args": call.arguments}, "owner")
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(result, ensure_ascii=False, default=str)})
        self.store.add_message("owner", "user", text)
        answer = plain(answer) or "Не получилось ответить, попробуйте переформулировать."
        self.store.add_message("owner", "assistant", answer)
        return answer, events

    def _schedule_text(self) -> str:
        if self.reminder_schedule is None:
            return "по расписанию"
        return self.reminder_schedule.describe() + ", ночью не пишет"
