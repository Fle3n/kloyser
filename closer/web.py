"""Веб-кабинет продавца и веб-чат покупателя.

- Кабинет: товары (добавить, изменить, снять, импорт CSV), заказы, метрики, согласования, журнал решений агента.
- Чат «попробовать как покупатель»: тот же агент, что в Telegram, — жюри может проверить сценарий без мессенджера.
Чтение открыто; изменения требуют ключа кабинета (PANEL_KEY), если не включён DEMO_OPEN_EDIT.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from decimal import Decimal
from pathlib import Path

from aiohttp import web

from .app import Buttons, Closer
from .catalog import CatalogError
from .limits import LimitError
from .shop import fmt_rub
from .store import Chat

log = logging.getLogger("closer.web")
STATIC = Path(__file__).parent / "static"
PAID = {"paid", "refunded", "partially_refunded"}


def _mask(contact: dict | None) -> str:
    if not contact:
        return "—"
    value = next(iter(contact.values()))
    if "@" in value:
        name, _, domain = value.partition("@")
        return f"{name[:2]}***@{domain}"
    return f"+{value[:2]}***{value[-2:]}"


def _session_chat_id(sid: str) -> int:
    return int(hashlib.sha1(sid.encode()).hexdigest()[:12], 16)


class WebOutbox:
    """Сообщения покупателям веб-чата: кладём в историю, страница забирает их опросом."""

    def __init__(self, app: Closer):
        self.app = app

    async def to_customer(self, chat: Chat, text: str) -> None:
        last = self.app.store.history(chat.chat_key, limit=1)
        if not last or last[-1]["content"] != text:
            self.app.store.add_message(chat.chat_key, "assistant", text)


class RoutingOutbox:
    """Отправляет покупателю в его канал; уведомления владельца — в Telegram и в ленту кабинета."""

    def __init__(self, app: Closer, telegram=None):
        self.app = app
        self.telegram = telegram
        self.web = WebOutbox(app)

    async def to_customer(self, chat: Chat, text: str) -> None:
        # Любое исходящее сообщение попадает в историю (без повторов): агент помнит, что уже писал покупателю.
        await self.web.to_customer(chat, text)
        if chat.channel != "web" and self.telegram is not None:
            await self.telegram.to_customer(chat, text)

    async def to_owner(self, text: str, buttons: Buttons | None = None) -> None:
        self.app.store.audit("owner_notice", {"text": text, "buttons": bool(buttons)})
        if self.telegram is not None:
            try:
                await self.telegram.to_owner(text, buttons)
            except Exception:
                log.exception("telegram owner notify failed")


def build_web_app(app: Closer, panel_key: str, open_edit: bool = False) -> web.Application:
    routes = web.RouteTableDef()

    def can_edit(request: web.Request) -> bool:
        return open_edit or secrets.compare_digest(
            request.headers.get("X-Panel-Key", "") or request.query.get("key", ""), panel_key)

    def require_edit(request: web.Request) -> None:
        if not can_edit(request):
            raise web.HTTPForbidden(text="Нужен ключ кабинета (ссылка с ?key=… из журнала запуска бота)")

    @routes.get("/")
    async def index(_: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / "index.html")

    @routes.get("/api/shop")
    async def shop_info(request: web.Request) -> web.Response:
        return web.json_response({
            "name": app.shop.name, "about": app.shop.about.strip(),
            "order_limit": app.order_limit.describe(),
            "payment_flow": app.payments.flow(), "receipts": app.shop.receipt.enabled,
            "mcp": "локальная копия" if app.mcp.is_mock else app.mcp.url,
            "tools": sorted(app.mcp.tools), "models": app.settings.llm_models,
            "can_edit": can_edit(request),
        })

    # --- товары ----------------------------------------------------------------------------

    @routes.get("/api/products")
    async def products(_: web.Request) -> web.Response:
        return web.json_response({"products": app.catalog.items()})

    @routes.post("/api/products")
    async def save_product(request: web.Request) -> web.Response:
        require_edit(request)
        body = await request.json()
        fields = {k: body[k] for k in ("sku", "name", "price", "aliases", "description", "in_stock", "payment_subject")
                  if k in body and body[k] not in (None, "")}
        try:
            p = app.catalog.save(**fields)
        except CatalogError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "sku": p.sku})

    @routes.delete("/api/products/{sku}")
    async def remove_product(request: web.Request) -> web.Response:
        require_edit(request)
        try:
            app.catalog.remove(request.match_info["sku"])
        except CatalogError as e:
            return web.json_response({"error": str(e)}, status=404)
        return web.json_response({"ok": True})

    @routes.post("/api/products/import")
    async def import_products(request: web.Request) -> web.Response:
        require_edit(request)
        try:
            n = app.catalog.import_csv(await request.text())
        except CatalogError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "imported": n})

    # --- заказы, метрики, журнал ------------------------------------------------------------

    @routes.get("/api/orders")
    async def orders(_: web.Request) -> web.Response:
        out = []
        for o in app.store.orders(limit=100):
            chat = app.store.get_chat(o.chat_key)
            out.append({"id": o.id, "total": fmt_rub(o.total), "status": o.status, "kind": o.kind,
                        "items": "; ".join(f"{d['name']} × {d['qty']}" for d in o.lines),
                        "customer": chat.customer_name or chat.channel, "channel": chat.channel,
                        "contact": _mask(o.customer), "reminders": o.reminders, "pay_url": o.pay_url,
                        "created_at": o.created_at, "paid_at": o.paid_at})
        return web.json_response({"orders": out})

    @routes.get("/api/metrics")
    async def metrics(_: web.Request) -> web.Response:
        orders = app.store.orders(limit=10000)
        issued = [o for o in orders if o.yk_id]
        paid = [o for o in issued if o.status in PAID]
        rescued = [o for o in paid if o.reminders > 0]
        revenue = sum((o.total for o in paid), Decimal("0"))
        injections = len(app.store.audit_tail(1000, kind="injection_attempt"))
        decisions = len(app.store.audit_tail(10000, kind="agent_tool")) + len(app.store.audit_tail(10000, kind="followup"))
        return web.json_response({
            "orders_issued": len(issued), "orders_paid": len(paid),
            "conversion": f"{round(100 * len(paid) / len(issued))}%" if issued else "—",
            "revenue": fmt_rub(revenue), "avg_check": fmt_rub(revenue / len(paid)) if paid else "—",
            "rescued_orders": len(rescued), "rescued_revenue": fmt_rub(sum((o.total for o in rescued), Decimal("0"))),
            "awaiting_payment": len([o for o in orders if o.status == "awaiting_payment"]),
            "pending_approval": len(app.store.pending_approvals()),
            "injections_blocked": injections, "agent_decisions": decisions,
        })

    @routes.get("/api/report")
    async def report(request: web.Request) -> web.Response:
        try:
            return web.json_response(await app.owner.sales_report(request.query.get("period", "today")))
        except Exception as e:
            return web.json_response({"error": str(e)}, status=502)

    @routes.get("/api/log")
    async def audit_log(_: web.Request) -> web.Response:
        items = []
        for e in app.store.audit_tail(80):
            p = e["payload"]
            if e["kind"] == "mcp_call":
                p = {k: p.get(k) for k in ("tool", "ok", "ms", "result")}
            items.append({"ts": e["ts"], "kind": e["kind"], "chat": e["chat_key"], "payload": p})
        return web.json_response({"log": items})

    @routes.get("/api/settings")
    async def get_settings(_: web.Request) -> web.Response:
        limit = app.order_limit.get()
        return web.json_response({"order_limit": str(limit) if limit is not None else "0",
                                  "order_limit_text": app.order_limit.describe(),
                                  "reminders": app.reminders.short(), "reminders_text": app.reminders.describe()})

    @routes.post("/api/settings")
    async def save_settings(request: web.Request) -> web.Response:
        require_edit(request)
        body = await request.json()
        try:
            if "order_limit" in body:
                app.order_limit.set(body.get("order_limit"))
            if "reminders" in body:
                app.reminders.set(body.get("reminders"))
        except LimitError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"ok": True, "order_limit_text": app.order_limit.describe(),
                                  "reminders_text": app.reminders.describe()})

    @routes.get("/api/approvals")
    async def approvals(_: web.Request) -> web.Response:
        out = []
        for a in app.store.pending_approvals():
            o = app.store.order(a["order_id"])
            out.append({"id": a["id"], "kind": a["kind"], "order_id": o.id, "total": fmt_rub(o.total),
                        "items": "; ".join(f"{d['name']} × {d['qty']}" for d in o.lines),
                        "reason": a["payload"].get("reason", "")})
        return web.json_response({"approvals": out})

    @routes.post("/api/approvals/{id}")
    async def decide(request: web.Request) -> web.Response:
        require_edit(request)
        body = await request.json()
        result = await app.decide(int(request.match_info["id"]), bool(body.get("approve")))
        return web.json_response({"result": result})

    # --- веб-чат покупателя ------------------------------------------------------------------

    def _chat(sid: str) -> Chat:
        if not sid or len(sid) > 64:
            raise web.HTTPBadRequest(text="bad sid")
        return app.store.chat("web", _session_chat_id(sid), customer_name="Гость сайта")

    @routes.get("/api/chat")
    async def chat_poll(request: web.Request) -> web.Response:
        chat = _chat(request.query.get("sid", ""))
        after = int(request.query.get("after", "0") or 0)
        return web.json_response({"messages": app.store.messages_since(chat.chat_key, after)})

    @routes.post("/api/chat")
    async def chat_send(request: web.Request) -> web.Response:
        body = await request.json()
        chat = _chat(str(body.get("sid", "")))
        text = str(body.get("text", "")).strip()[:1000]
        if not text:
            raise web.HTTPBadRequest(text="empty")
        try:
            result = await app.on_customer_message(chat, text)
        except Exception as e:
            log.exception("web chat failed")
            return web.json_response({"error": f"Агент не ответил: {e}"}, status=502)
        return web.json_response({"reply": result.text, "model": result.model,
                                  "tools": [t["tool"] for t in result.tool_trace]})

    @routes.post("/api/chat/pay")
    async def chat_pay(request: web.Request) -> web.Response:
        """Только для локальной копии ЮKassa: имитация оплаты последнего счёта (в реальном магазине — тестовой картой)."""
        if not app.mock:
            raise web.HTTPBadRequest(text="Оплатите по ссылке тестовой картой ЮKassa")
        body = await request.json()
        chat = _chat(str(body.get("sid", "")))
        for o in app.store.orders(chat_key=chat.chat_key):
            if o.yk_id and o.status == "awaiting_payment":
                app.mock.pay(o.yk_id)
                await app.run_followup_once()
                return web.json_response({"ok": True, "order_id": o.id})
        return web.json_response({"error": "Нет неоплаченных заказов"}, status=404)

    wapp = web.Application()
    wapp.add_routes(routes)
    return wapp


async def start_web(app: Closer, host: str, port: int, panel_key: str, open_edit: bool) -> web.AppRunner:
    runner = web.AppRunner(build_web_app(app, panel_key, open_edit), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("Кабинет: http://%s:%d/?key=%s", "localhost" if host in {"0.0.0.0", "127.0.0.1"} else host, port, panel_key)
    return runner


def panel_key_for(app: Closer) -> str:
    key = app.settings.panel_key or app.store.get_kv("panel_key")
    if not key:
        key = secrets.token_urlsafe(9)
        app.store.set_kv("panel_key", key)
    return key
