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


# --- напоминания ---

from datetime import datetime, timedelta, timezone

from closer.limits import ReminderSchedule, parse_schedule


@pytest.mark.parametrize("raw,expected", [
    ("10 мин, 24 ч", [600, 86400]), ("10м 24ч", [600, 86400]), ("15 минут и 3 часа", [900, 10800]),
    ("10", [600]), ("1 день", [86400]), ("0", []), ("не напоминать", []),
])
def test_parse_schedule(raw, expected):
    assert parse_schedule(raw) == expected


@pytest.mark.parametrize("raw", ["скоро", "30 сек", "10 лет", "1м 2м 3м 4м 5м 6м"])
def test_parse_schedule_rejects(raw):
    with pytest.raises(LimitError):
        parse_schedule(raw)


def test_reminder_schedule_default_set_off():
    rs = ReminderSchedule(Store(":memory:"), [600, 86400])
    assert rs.get() == [600, 86400] and rs.describe() == "через 10 мин и через 1 дн после счёта"
    rs.set("15 мин")
    assert rs.get() == [900] and rs.short() == "15 мин"
    rs.set("0")
    assert rs.get() == [] and rs.describe() == "напоминания выключены"


async def test_followup_uses_live_schedule(make_app):
    app = await make_app()
    app.followup.quiet_hours = None
    chat = app.store.chat("tg", 50)
    app.llm.push(call("add_to_cart", sku="LAV-200", qty=1), call("save_contact", contact="a@a.ru"),
                 call("checkout"), say("Ссылка"))
    await app.on_customer_message(chat, "лаванду, оформляйте")
    soon = datetime.now(timezone.utc) + timedelta(minutes=12)
    app.reminders.set("0")  # владелец выключил напоминания
    assert await app.followup.tick(soon) == []
    app.reminders.set("10 мин")  # и включил снова: через 10 минут
    app.llm.push(call("send_reminder", text="Напоминаю про заказ"))
    actions = await app.followup.tick(soon)
    assert [a.kind for a in actions] == ["reminder"]


async def test_owner_changes_reminders_from_chat(make_app):
    app = await make_app()
    app.llm.push(call("set_reminders", schedule="15 мин, 3 ч"), say("Готово"))
    await app.on_owner_message("напоминай через 15 минут и через 3 часа")
    assert app.reminders.get() == [900, 10800]


async def test_reminders_in_web_cabinet(make_app):
    app = await make_app()
    app.outbox = RoutingOutbox(app, None)
    client = TestClient(TestServer(build_web_app(app, "k")))
    await client.start_server()
    try:
        r = await client.post("/api/settings", json={"reminders": "20 мин"}, headers={"X-Panel-Key": "k"})
        assert (await r.json())["reminders_text"] == "через 20 мин после счёта"
        r = await client.post("/api/settings", json={"reminders": "скоро"}, headers={"X-Panel-Key": "k"})
        assert r.status == 400
        assert (await (await client.get("/api/settings")).json())["reminders"] == "20 мин"
    finally:
        await client.close()
