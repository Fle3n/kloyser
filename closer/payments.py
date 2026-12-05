"""Платёжный сервис: единственное место, где формируются запросы к MCP ЮKassa.

Модель сюда не передаёт ни сумм, ни цен — только «оформи заказ» или «проверь оплату».
Сумма, корзина счёта и чек по 54-ФЗ собираются из каталога.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .mcp_gateway import McpError, YooKassaMCP
from .money import Line, build_invoice_cart, build_receipt, money
from .shop import Shop
from .store import Order, Store, now_iso

PAID = {"succeeded"}
DEAD = {"canceled", "expired"}


def lines_from_order(order: Order) -> list[Line]:
    return [Line(d["sku"], d["name"], Decimal(d["unit_price"]), int(d["qty"]), d["payment_subject"]) for d in order.lines]


def lines_to_json(lines: list[Line]) -> list[dict]:
    return [{"sku": ln.sku, "name": ln.name, "unit_price": money(ln.unit_price), "qty": ln.qty,
             "payment_subject": ln.payment_subject} for ln in lines]


class PaymentService:
    def __init__(self, mcp: YooKassaMCP, shop: Shop, store: Store):
        self.mcp = mcp
        self.shop = shop
        self.store = store

    def _description(self, order: Order) -> str:
        return f"Заказ №{order.id} — {self.shop.name}"[:128]

    def flow(self) -> str:
        if self.shop.payment_flow == "invoice" and (not self.mcp.tools or self.mcp.has("create_invoice")):
            return "invoice"
        return "payment"

    async def issue(self, order: Order) -> Order:
        """Выставляет счёт или платёжную ссылку на заказ. Повторный вызов не создаёт дубль."""
        if order.yk_id:
            return order
        lines = lines_from_order(order)
        amount = {"value": money(order.total), "currency": self.shop.currency}
        receipt = build_receipt(self.shop, lines, order.customer) if self.shop.receipt.enabled and order.customer else None
        description = self._description(order)
        if self.flow() == "invoice":
            expires = datetime.now(timezone.utc) + timedelta(hours=self.shop.invoice_ttl_hours)
            res = await self.mcp.call("create_invoice", {
                "amount": amount,
                "cart": build_invoice_cart(self.shop, lines),
                "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "description": description,
                "receipt": receipt,
            })
            return self.store.update_order(order.id, kind="invoice", yk_id=res["id"], pay_url=res.get("url"),
                                           status="awaiting_payment")
        try:
            res = await self.mcp.call("create_payment", {"amount": amount, "description": description, "receipt": receipt})
        except McpError as e:
            # Ответ мог потеряться в сети, а платёж — создаться. Ищем его, прежде чем пробовать снова.
            existing = await self._find_payment(description)
            if not existing:
                raise e
            res = existing
        return self.store.update_order(order.id, kind="payment", yk_id=res["id"], pay_url=res.get("confirmation_url"),
                                       payment_id=res["id"], status="awaiting_payment")

    async def _find_payment(self, description: str) -> dict | None:
        try:
            page = await self.mcp.call("get_payments", {"limit": 20})
        except McpError:
            return None
        for p in page.get("items", []):
            if p.get("description") == description:
                return p
        return None

    async def refresh(self, order: Order) -> Order:
        """Проверяет статус оплаты в ЮKassa и обновляет заказ.

        Отменённый покупателем заказ тоже проверяется: ссылка на оплату в ЮKassa остаётся живой до срока,
        и если её всё-таки оплатили, заказ становится оплаченным.
        """
        if not order.yk_id or order.status in {"paid", "expired", "refunded", "partially_refunded"}:
            return order
        if order.kind == "invoice":
            inv = await self.mcp.call("get_invoice", {"id": order.yk_id})
            details = inv.get("payment_details") or {}
            if inv.get("status") in PAID or details.get("status") in PAID:
                return self.store.update_order(order.id, status="paid", paid_at=now_iso(), payment_id=details.get("id"))
            if inv.get("status") in DEAD and order.status != "canceled":
                return self.store.update_order(order.id, status="expired")
            return order
        p = await self.mcp.call("get_payment", {"id": order.yk_id})
        if p.get("status") in PAID:
            return self.store.update_order(order.id, status="paid", paid_at=now_iso())
        if p.get("status") in DEAD and order.status != "canceled":
            return self.store.update_order(order.id, status="canceled")
        return order

    async def refunded_total(self, payment_id: str) -> Decimal:
        items = await self.mcp.list_all("get_refunds", payment_id=payment_id)
        return sum((Decimal(r["amount"]["value"]) for r in items if r.get("status") != "canceled"), Decimal("0.00"))

    async def refund(self, order: Order, items: dict[str, int] | None = None, reason: str = "") -> dict:
        """Полный (items=None) или частичный возврат по позициям. Сумма считается из строк заказа."""
        if order.status not in {"paid", "partially_refunded"} or not order.payment_id:
            raise McpError("Вернуть можно только оплаченный заказ")
        lines = lines_from_order(order)
        if items:
            picked = []
            for ln in lines:
                q = int(items.get(ln.sku, 0))
                if q < 0 or q > ln.qty:
                    raise McpError(f"Нельзя вернуть {q} шт. «{ln.name}»: в заказе {ln.qty}")
                if q:
                    picked.append(Line(ln.sku, ln.name, ln.unit_price, q, ln.payment_subject))
            lines = picked
        if not lines:
            raise McpError("Не выбрано ни одной позиции для возврата")
        amount = sum((ln.total for ln in lines), Decimal("0.00"))
        already = await self.refunded_total(order.payment_id)
        if already + amount > order.total:
            raise McpError(f"Сумма возвратов превысит оплату: уже возвращено {money(already)} из {money(order.total)}")
        receipt = build_receipt(self.shop, lines, order.customer) if self.shop.receipt.enabled and order.customer else None
        res = await self.mcp.call("create_refund", {
            "payment_id": order.payment_id,
            "amount": {"value": money(amount), "currency": self.shop.currency},
            "description": (reason or f"Возврат по заказу №{order.id}")[:250],
            "receipt": receipt,
        })
        status = "refunded" if already + amount == order.total else "partially_refunded"
        self.store.update_order(order.id, status=status, refunded=str(already + amount))
        return {**res, "refunded_now": money(amount), "refunded_total": money(already + amount)}

    async def receipts(self, order: Order) -> list[dict]:
        if not order.payment_id or not self.mcp.has("get_receipts"):
            return []
        res = await self.mcp.call("get_receipts", {"payment_id": order.payment_id})
        return res.get("items", [])
