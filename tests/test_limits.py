from decimal import Decimal

import pytest
from aiohttp.test_utils import TestClient, TestServer

from closer.limits import LimitError, OrderLimit, parse_limit
from closer.store import Store
from closer.web import RoutingOutbox, build_web_app
from conftest import call, say


@pytest.mark.parametrize("raw,expected", [
    ("20000", Decimal("20000.00")), ("20 000 ₽", Decimal("20000.00")), ("15000 руб", Decimal("15000.00")),
    ("0", Decimal("0")), ("без лимита", Decimal("0")), ("нет", Decimal("0")), ("1500,50", Decimal("1500.50")),
])
def test_parse_limit(raw, expected):
    assert parse_limit(raw) == expected


@pytest.mark.parametrize("raw", ["абв", "-5", "99999999"])
def test_parse_limit_rejects(raw):
    with pytest.raises(LimitError):
        parse_limit(raw)


def test_order_limit_default_set_and_off():
    limit = OrderLimit(Store(":memory:"), Decimal("15000"))
    assert limit.get() == Decimal("15000") and limit.needs_approval(Decimal("15000.01"))
    assert not limit.needs_approval(Decimal("15000"))
    limit.set("20000")
    assert limit.get() == Decimal("20000.00") and limit.describe().startswith("20")
    limit.set("0")
    assert limit.get() is None and limit.describe() == "без лимита"
    assert not limit.needs_approval(Decimal("1000000"))


async def test_no_limit_issues_large_order_without_approval(make_app):
    app = await make_app(autopilot_limit="1000")
    app.order_limit.set("0")
    chat = app.store.chat("tg", 40)
    app.llm.push(call("add_to_cart", sku="PINE-400", qty=10), call("save_contact", contact="b@b.ru"),
                 call("checkout"), say("Готово"))
    await app.on_customer_message(chat, "10 хвойных, оформляйте")
    order = app.store.orders(chat_key=chat.chat_key)[0]
    assert order.status == "awaiting_payment" and order.total == Decimal("15900.00")
    assert app.store.pending_approvals() == []


async def test_owner_changes_limit_from_chat(make_app):
    app = await make_app()
    app.llm.push(call("set_order_limit", amount="25000"), say("Лимит теперь 25 000 ₽"))
    await app.on_owner_message("поставь лимит на крупные заказы 25 тысяч")
    assert app.order_limit.get() == Decimal("25000.00")
    # новый лимит виден помощнику владельца в инструкциях
    app.llm.push(say("Сейчас лимит 25 000 ₽"))
    await app.on_owner_message("какой сейчас лимит?")
    assert "25" in app.llm.seen[-1][0]["content"]


async def test_limit_in_web_cabinet_requires_key(make_app):
    app = await make_app()
    app.outbox = RoutingOutbox(app, None)
    client = TestClient(TestServer(build_web_app(app, "k")))
    await client.start_server()
    try:
        r = await client.post("/api/settings", json={"order_limit": "0"})
        assert r.status == 403
        r = await client.post("/api/settings", json={"order_limit": "0"}, headers={"X-Panel-Key": "k"})
        assert (await r.json())["order_limit_text"] == "без лимита"
        r = await client.post("/api/settings", json={"order_limit": "abc"}, headers={"X-Panel-Key": "k"})
        assert r.status == 400
        assert (await (await client.get("/api/settings")).json())["order_limit"] == "0"
    finally:
        await client.close()
