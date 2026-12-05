"""Локальная копия MCP-сервера ЮKassa для тестов и офлайн-демо.

Инструменты и форма ответов повторяют хакатонную версию сервера (9 инструментов),
поэтому агент проходит через настоящий протокол MCP (tools/list, tools/call) даже без сети.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class MockYooKassa:
    def __init__(self, receipts_required: bool = True):
        self.receipts_required = receipts_required
        self.payments: dict[str, dict] = {}
        self.invoices: dict[str, dict] = {}
        self.refunds: dict[str, dict] = {}
        self.receipts: list[dict] = []
        self.server = self._build()

    # --- управление состоянием из демо/тестов ---------------------------------------------

    def pay(self, object_id: str) -> dict:
        """Имитирует оплату покупателем (платежа или счёта)."""
        if object_id in self.invoices:
            inv = self.invoices[object_id]
            pid = self._new_payment(inv["amount"], inv.get("description"), inv.get("_receipt"))
            self.payments[pid]["status"] = "succeeded"
            self._receipt_succeeded("payment", payment_id=pid)
            inv["status"] = "succeeded"
            inv["payment_details"] = {"id": pid, "status": "succeeded"}
            inv.pop("expires_at", None)
            return inv
        p = self.payments[object_id]
        p["status"] = "succeeded"
        self._receipt_succeeded("payment", payment_id=object_id)
        return p

    def _receipt_succeeded(self, kind: str, **ids: str) -> None:
        for r in self.receipts:
            if r["type"] == kind and all(r.get(k) == v for k, v in ids.items()):
                r["status"] = "succeeded"
                r["registered_at"] = _now()
                r["fiscal_document_number"] = str(1000 + len(self.receipts))

    def _check_receipt(self, receipt: dict | None) -> None:
        if not self.receipts_required:
            return
        if not receipt:
            raise ToolError("Включён режим проверки чеков: передайте receipt")
        if not receipt.get("customer", {}).get("email") and not receipt.get("customer", {}).get("phone"):
            raise ToolError("receipt.customer: нужен email или phone")
        if not receipt.get("items"):
            raise ToolError("receipt.items: нужна хотя бы одна позиция")

    def _new_payment(self, amount: dict, description: str | None, receipt: dict | None,
                     save_payment_method: str | None = None, payment_method_id: str | None = None) -> str:
        pid = str(uuid.uuid4())
        self.payments[pid] = {
            "id": pid,
            "status": "succeeded" if payment_method_id else "pending",
            "amount": amount,
            "description": description,
            "confirmation_url": None if payment_method_id else f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={pid}",
            "created_at": _now(),
        }
        if save_payment_method in {"required", "optional"}:
            self.payments[pid]["payment_method_id"] = str(uuid.uuid4())
        if receipt:
            self.receipts.append({"id": str(uuid.uuid4()), "type": "payment", "payment_id": pid,
                                  "status": "pending", "items": receipt["items"]})
        return pid

    # --- MCP-сервер ----------------------------------------------------------------------

    def _build(self) -> MCPServer:
        srv = MCPServer("yookassa-mock")
        st = self

        @srv.tool(description="Создать платёж и получить ссылку на страницу оплаты")
        def create_payment(amount: dict, description: str | None = None, receipt: dict | None = None,
                           save_payment_method: str | None = None, payment_method_id: str | None = None,
                           gateway_id: str | None = None) -> dict:
            st._check_receipt(receipt)
            pid = st._new_payment(amount, description, receipt, save_payment_method, payment_method_id)
            return {k: v for k, v in st.payments[pid].items() if v is not None}

        @srv.tool(description="Получить информацию о платеже")
        def get_payment(id: str) -> dict:
            if id not in st.payments:
                raise ToolError(f"Платёж {id} не найден")
            return {k: v for k, v in st.payments[id].items() if v is not None}

        @srv.tool(description="Список платежей с фильтрами")
        def get_payments(created_at_gte: str | None = None, created_at_lte: str | None = None,
                              payment_method: str | None = None, status: str | None = None,
                              limit: int = 10, cursor: str | None = None) -> dict:
            items = [p for p in st.payments.values()
                     if (not status or p["status"] == status)
                     and (not created_at_gte or p["created_at"] >= created_at_gte)
                     and (not created_at_lte or p["created_at"] <= created_at_lte)]
            items.sort(key=lambda p: p["created_at"], reverse=True)
            return {"items": [{k: v for k, v in p.items() if v is not None} for p in items[:limit]]}

        @srv.tool(description="Создать счёт и получить ссылку на страницу счёта")
        def create_invoice(amount: dict, expires_at: str, cart: list[dict], description: str | None = None,
                           receipt: dict | None = None, gateway_id: str | None = None) -> dict:
            st._check_receipt(receipt)
            total = sum(Decimal(c["price"]["value"]) * Decimal(str(c["quantity"])) for c in cart)
            if total != Decimal(amount["value"]):
                raise ToolError("Сумма счёта не совпадает с суммой корзины")
            iid = "in-" + uuid.uuid4().hex[:24]
            st.invoices[iid] = {"id": iid, "status": "pending", "amount": amount, "description": description,
                                "url": f"https://yookassa.ru/my/i/{iid}/l", "expires_at": expires_at,
                                "_receipt": receipt}
            return {k: v for k, v in st.invoices[iid].items() if not k.startswith("_") and v is not None}

        @srv.tool(description="Получить информацию о счёте")
        def get_invoice(id: str) -> dict:
            if id not in st.invoices:
                raise ToolError(f"Счёт {id} не найден")
            return {k: v for k, v in st.invoices[id].items() if not k.startswith("_") and v is not None}

        @srv.tool(description="Создать полный или частичный возврат платежа")
        def create_refund(payment_id: str, amount: dict, description: str | None = None,
                          receipt: dict | None = None) -> dict:
            p = st.payments.get(payment_id)
            if not p or p["status"] != "succeeded":
                raise ToolError("Возврат возможен только для успешного платежа")
            st._check_receipt(receipt)
            done = sum(Decimal(r["amount"]["value"]) for r in st.refunds.values() if r["payment_id"] == payment_id)
            if done + Decimal(amount["value"]) > Decimal(p["amount"]["value"]):
                raise ToolError("Сумма возвратов превышает сумму платежа")
            rid = str(uuid.uuid4())
            st.refunds[rid] = {"id": rid, "payment_id": payment_id, "status": "succeeded", "amount": amount,
                               "created_at": _now(), "description": description}
            if receipt:
                st.receipts.append({"id": str(uuid.uuid4()), "type": "refund", "payment_id": payment_id,
                                    "refund_id": rid, "status": "succeeded", "items": receipt["items"]})
            return {k: v for k, v in st.refunds[rid].items() if v is not None}

        @srv.tool(description="Получить информацию о возврате")
        def get_refund(id: str) -> dict:
            if id not in st.refunds:
                raise ToolError(f"Возврат {id} не найден")
            return st.refunds[id]

        @srv.tool(description="Список возвратов с фильтрами")
        def get_refunds(created_at_gte: str | None = None, created_at_lte: str | None = None,
                             payment_id: str | None = None, status: str | None = None,
                             limit: int = 10, cursor: str | None = None) -> dict:
            items = [r for r in st.refunds.values()
                     if (not payment_id or r["payment_id"] == payment_id)
                     and (not status or r["status"] == status)
                     and (not created_at_gte or r["created_at"] >= created_at_gte)]
            return {"items": items[:limit]}

        @srv.tool(description="Список чеков, их статусы и фискальные реквизиты")
        def get_receipts(payment_id: str | None = None, refund_id: str | None = None,
                         status: str | None = None, limit: int = 10, cursor: str | None = None,
                         created_at_gte: str | None = None, created_at_lte: str | None = None) -> dict:
            items = [r for r in st.receipts
                     if (not payment_id or r.get("payment_id") == payment_id)
                     and (not refund_id or r.get("refund_id") == refund_id)
                     and (not status or r["status"] == status)]
            return {"items": items[:limit]}

        return srv


