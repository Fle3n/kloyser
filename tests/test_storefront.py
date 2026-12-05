from decimal import Decimal

import pytest

from closer.money import Cart, CartError
from closer.storefront import apply_button, cart_buttons, cart_text, catalog_buttons, catalog_text


def test_catalog_lists_in_stock_products_with_buttons(shop):
    shop.catalog["FIG-200"] = shop.catalog["FIG-200"].__class__(**{**shop.catalog["FIG-200"].__dict__, "in_stock": False})
    text = catalog_text(shop, Cart())
    assert "Свеча «Лаванда», 200 мл — 890 ₽" in text
    assert "Сейчас нет в наличии: Свеча «Инжир», 200 мл" in text
    assert "Корзина пока пуста" in text
    data = [d for row in catalog_buttons(shop) for _, d in row]
    assert "add:LAV-200" in data and "add:FIG-200" not in data
    assert data[-2:] == ["cart", "checkout"]
    assert all(len(d.encode()) <= 64 for d in data)  # лимит Telegram на callback_data
    assert all(len(t) <= 42 for row in catalog_buttons(shop) for t, _ in row)


def test_buttons_change_cart(shop):
    cart = Cart()
    assert "в корзине" in apply_button(shop, cart, "add", "LAV-200")
    apply_button(shop, cart, "add", "LAV-200")
    apply_button(shop, cart, "add", "SET-3")
    assert cart.total(shop) == Decimal("3670.00")
    assert "3 шт. на 3 670 ₽" in catalog_text(shop, cart)
    apply_button(shop, cart, "dec", "LAV-200")
    assert cart.items == {"LAV-200": 1, "SET-3": 1}
    text = cart_text(shop, cart)
    assert "Свеча «Лаванда», 200 мл × 1 — 890 ₽" in text and "Итого: 2 780 ₽" in text
    data = [d for row in cart_buttons(shop, cart) for _, d in row]
    assert {"dec:LAV-200", "add:SET-3", "checkout", "clear", "catalog"} <= set(data)
    apply_button(shop, cart, "clear")
    assert cart.items == {} and "пуста" in cart_text(shop, cart)


def test_bad_buttons_rejected(shop):
    cart = Cart()
    with pytest.raises(CartError):
        apply_button(shop, cart, "dec", "LAV-200")
    with pytest.raises(CartError):
        apply_button(shop, cart, "add", "NOPE")
    with pytest.raises(CartError):
        apply_button(shop, cart, "hack", "")


async def test_agent_sees_cart_filled_by_buttons(make_app):
    app = await make_app()
    chat = app.store.chat("tg", 77)
    apply_button(app.shop, chat.cart, "add", "PINE-400")
    app.store.save_cart(chat.chat_key, chat.cart)
    prompt = app.sales.system_prompt(app.store.get_chat(chat.chat_key))
    assert "PINE-400 Свеча «Хвоя», 400 мл × 1" in prompt
    assert "/catalog" in prompt
