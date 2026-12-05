from decimal import Decimal

import pytest

from closer.catalog import CatalogError, make_sku
from conftest import call, say


async def test_add_product_and_sell_it(make_app):
    app = await make_app()
    p = app.catalog.save(name="Свеча «Кедр», 400 мл", price="1 590", aliases=["кедр", "кедровая"])
    assert p.sku == "SVECHA-KEDR" and p.price == Decimal("1590.00")
    # агент-продавец сразу видит новый товар в промпте и может его продать
    assert "SVECHA-KEDR" in app.sales.system_prompt(app.store.chat("tg", 1))
    chat = app.store.chat("tg", 1)
    app.llm.push(call("add_to_cart", sku="SVECHA-KEDR", qty=2), say("Добавила"))
    await app.on_customer_message(chat, "две кедровые")
    assert app.store.get_chat(chat.chat_key).cart.total(app.shop) == Decimal("3180.00")


async def test_update_price_and_stock(make_app):
    app = await make_app()
    app.catalog.save(sku="LAV-200", price="950")
    assert app.shop.product("LAV-200").price == Decimal("950.00")
    assert app.shop.product("LAV-200").name == "Свеча «Лаванда», 200 мл"  # остальное не тронуто
    app.catalog.save(sku="LAV-200", in_stock=False)
    assert "НЕТ В НАЛИЧИИ" in app.shop.catalog_prompt()


async def test_remove_product(make_app):
    app = await make_app()
    app.catalog.remove("DIFF-100")
    assert app.shop.product("DIFF-100") is None
    with pytest.raises(CatalogError):
        app.catalog.remove("DIFF-100")


async def test_bad_prices_rejected(make_app):
    app = await make_app()
    for bad in ("0", "-5", "абв", "99999999"):
        with pytest.raises(CatalogError):
            app.catalog.save(name="Тест", price=bad)


async def test_import_csv(make_app):
    app = await make_app()
    n = app.catalog.import_csv("name,price,aliases\nТорт «Наполеон»,2400,наполеон;торт\nЭклер,180,\n")
    assert n == 2
    names = {p.name for p in app.shop.catalog.values()}
    assert {"Торт «Наполеон»", "Эклер"} <= names


async def test_owner_edits_catalog_from_chat(make_app):
    app = await make_app()
    app.llm.push(call("list_products"), call("save_product", name="Свеча «Кедр»", price="1590"),
                 say("Добавил «Кедр» за 1 590 ₽"))
    answer = await app.on_owner_message("добавь свечу Кедр за 1590")
    assert "Кедр" in answer
    assert any(p.name == "Свеча «Кедр»" for p in app.shop.catalog.values())


async def test_catalog_survives_restart(make_app, shop):
    app = await make_app()
    app.catalog.save(name="Эклер", price="180")
    from closer.catalog import CatalogService
    shop.catalog = {}  # как будто перечитали shop.toml заново
    CatalogService(shop, app.store).load()
    assert any(p.name == "Эклер" for p in shop.catalog.values())


def test_make_sku_is_unique():
    assert make_sku("Свеча лаванда", set()) == "SVECHA-LAVANDA"
    assert make_sku("Свеча лаванда", {"SVECHA-LAVANDA"}) == "SVECHA-LAVANDA-2"


async def test_reset_conversations_keeps_orders(make_app):
    app = await make_app()
    chat = app.store.chat("tg", 99)
    app.store.add_message(chat.chat_key, "user", "привет")
    chat.cart.add(app.shop, "LAV-200", 1)
    app.store.save_cart(chat.chat_key, chat.cart)
    app.store.create_order(chat.chat_key, "ogonek", [], Decimal("1"), "paid", None)
    assert app.store.reset_conversations() == 1
    assert app.store.history(chat.chat_key) == [] and app.store.get_chat(chat.chat_key).cart.items == {}
    assert len(app.store.orders()) == 1
