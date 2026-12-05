"""Витрина в мессенджере: ассортимент и корзина кнопками.

Покупатель может и листать каталог кнопками, и просто писать агенту — корзина общая:
агент видит, что положено кнопками, и продолжает диалог с того же места.
"""

from __future__ import annotations

from .money import Cart, CartError
from .shop import Shop, fmt_rub

Rows = list[list[tuple[str, str]]]  # строки кнопок: (текст, callback-данные)
MAX_BUTTON = 42


def _short(text: str, limit: int = MAX_BUTTON) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _intro(shop: Shop) -> str:
    about = shop.about.strip().split("\n")[0]
    first = about.split(". ")[0].rstrip(".")
    return first + "." if first else ""


def cart_line(shop: Shop, cart: Cart) -> str:
    lines = cart.lines(shop)
    if not lines:
        return "🛒 Корзина пока пуста"
    count = sum(ln.qty for ln in lines)
    return f"🛒 В корзине: {count} шт. на {fmt_rub(cart.total(shop))}"


def catalog_text(shop: Shop, cart: Cart) -> str:
    items = [p for p in shop.catalog.values() if p.in_stock]
    rows = [f"• {p.name} — {fmt_rub(p.price)}" for p in items]
    gone = [p.name for p in shop.catalog.values() if not p.in_stock]
    text = f"🕯 {shop.name}\n{_intro(shop)}\n\n" + "\n".join(rows)
    if gone:
        text += "\n\nСейчас нет в наличии: " + ", ".join(gone)
    text += ("\n\nНажмите на товар, чтобы положить его в корзину, или просто напишите, что ищете, — помогу выбрать."
             f"\n\n{cart_line(shop, cart)}")
    return text


def catalog_buttons(shop: Shop) -> Rows:
    rows: Rows = [[(_short(f"＋ {p.name} · {fmt_rub(p.price)}"), f"add:{p.sku}")]
                  for p in shop.catalog.values() if p.in_stock]
    rows.append([("🛒 Корзина", "cart"), ("✅ Оформить", "checkout")])
    return rows


def cart_text(shop: Shop, cart: Cart) -> str:
    lines = cart.lines(shop)
    if not lines:
        return "🛒 Корзина пуста. Загляните в каталог — /catalog"
    body = "\n".join(f"• {ln.name} × {ln.qty} — {fmt_rub(ln.total)}" for ln in lines)
    return f"🛒 Ваша корзина:\n{body}\n\nИтого: {fmt_rub(cart.total(shop))}"


def cart_buttons(shop: Shop, cart: Cart) -> Rows:
    lines = cart.lines(shop)
    if not lines:
        return [[("🕯 Каталог", "catalog")]]
    rows: Rows = [[(_short(f"－ {ln.name}", 30), f"dec:{ln.sku}"), ("＋", f"add:{ln.sku}")] for ln in lines]
    rows.append([("✅ Оформить", "checkout"), ("🗑 Очистить", "clear")])
    rows.append([("🕯 Каталог", "catalog")])
    return rows


def apply_button(shop: Shop, cart: Cart, action: str, sku: str = "") -> str:
    """Меняет корзину по нажатию кнопки и возвращает короткий ответ для всплывающего уведомления."""
    if action == "add":
        cart.add(shop, sku, 1)
        p = shop.product(sku)
        return _short(f"✓ {p.name} в корзине", 60)
    if action == "dec":
        p = shop.product(sku)
        if p is None or p.sku not in cart.items:
            raise CartError("Этого товара нет в корзине")
        cart.set_qty(shop, p.sku, cart.items[p.sku] - 1)
        return "Убрал одну штуку"
    if action == "clear":
        cart.clear()
        return "Корзина очищена"
    raise CartError("Неизвестная кнопка")
