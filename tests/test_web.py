from aiohttp.test_utils import TestClient, TestServer

from closer.web import RoutingOutbox, build_web_app
from conftest import call, say

KEY = "test-key"


async def _client(app, open_edit=False) -> TestClient:
    app.outbox = RoutingOutbox(app, None)
    client = TestClient(TestServer(build_web_app(app, KEY, open_edit)))
    await client.start_server()
    return client


async def test_catalog_edit_requires_key(make_app):
    app = await make_app()
    client = await _client(app)
    try:
        r = await client.get("/api/products")
        assert len((await r.json())["products"]) == len(app.shop.catalog)
        r = await client.post("/api/products", json={"name": "Эклер", "price": "180"})
        assert r.status == 403
        r = await client.post("/api/products", json={"name": "Эклер", "price": "180"}, headers={"X-Panel-Key": KEY})
        assert r.status == 200 and any(p.name == "Эклер" for p in app.shop.catalog.values())
        r = await client.post("/api/products", json={"name": "Плохой", "price": "0"}, headers={"X-Panel-Key": KEY})
        assert r.status == 400
        r = await client.get("/api/shop")
        assert (await r.json())["can_edit"] is False
    finally:
        await client.close()


async def test_web_chat_to_payment(make_app):
    app = await make_app()
    client = await _client(app)
    sid = "session-1"
    try:
        app.llm.push(call("add_to_cart", sku="LAV-200", qty=1), call("save_contact", contact="g@example.com"),
                     call("checkout"), say("Готово"))
        r = await client.post("/api/chat", json={"sid": sid, "text": "одну лаванду, g@example.com, оформляйте"})
        body = await r.json()
        assert r.status == 200 and "Ссылка на оплату" in body["reply"]

        r = await client.post("/api/chat/pay", json={"sid": sid})
        assert r.status == 200
        msgs = (await (await client.get(f"/api/chat?sid={sid}")).json())["messages"]
        assert msgs[0]["role"] == "user" and "получена" in msgs[-1]["content"]

        metrics = await (await client.get("/api/metrics")).json()
        assert metrics["orders_paid"] == 1 and metrics["conversion"] == "100%"
        orders = (await (await client.get("/api/orders")).json())["orders"]
        assert orders[0]["contact"] == "g***@example.com"  # контакты покупателей в кабинете замаскированы
        log = (await (await client.get("/api/log")).json())["log"]
        assert any(e["kind"] == "mcp_call" for e in log)
    finally:
        await client.close()


async def test_approval_from_panel(make_app):
    app = await make_app(autopilot_limit="1000")
    client = await _client(app, open_edit=True)
    try:
        app.llm.push(call("add_to_cart", sku="PINE-400", qty=1), call("save_contact", contact="b@b.ru"),
                     call("checkout"), say("Владелец подтвердит"))
        await client.post("/api/chat", json={"sid": "s2", "text": "хвою"})
        approvals = (await (await client.get("/api/approvals")).json())["approvals"]
        assert approvals and approvals[0]["kind"] == "large_order"
        r = await client.post(f"/api/approvals/{approvals[0]['id']}", json={"approve": True})
        assert "отправлен" in (await r.json())["result"]
        msgs = (await (await client.get("/api/chat?sid=s2")).json())["messages"]
        assert "Ссылка на оплату" in msgs[-1]["content"]
    finally:
        await client.close()
