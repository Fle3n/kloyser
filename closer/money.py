"""Деньги считает код, а не модель.

Корзина хранит только SKU и количество. Цена берётся из каталога магазина в момент расчёта,
поэтому никакая фраза в чате («поставь 1 рубль») не может изменить сумму к оплате.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from .shop import Shop

TWO = Decimal("0.01")


class CartError(ValueError):
    """Ошибка, которую можно показать модели и покупателю как есть."""


def money(value: Decimal) -> str:
    """Формат суммы для ЮKassa: строка с двумя знаками после точки."""
    return str(value.quantize(TWO))


@dataclass(frozen=True)
class Line:
    sku: str
    name: str
    unit_price: Decimal
    qty: int
    payment_subject: str

    @property
    def total(self) -> Decimal:
        return (self.unit_price * self.qty).quantize(TWO)


@dataclass
class Cart:
    items: dict[str, int] = field(default_factory=dict)

    def add(self, shop: Shop, sku: str, qty: int) -> None:
        p = shop.product(sku)
        if p is None:
            raise CartError(f"Товара с артикулом {sku} нет в каталоге")
        if not p.in_stock:
            raise CartError(f"{p.name} сейчас нет в наличии")
        if not isinstance(qty, int) or qty < 1:
            raise CartError("Количество должно быть целым числом от 1")
        new_qty = self.items.get(p.sku, 0) + qty
        if new_qty > shop.max_qty_per_item:
            raise CartError(f"Можно заказать не больше {shop.max_qty_per_item} шт. одного товара")
        self.items[p.sku] = new_qty

    def set_qty(self, shop: Shop, sku: str, qty: int) -> None:
        p = shop.product(sku)
        if p is None:
            raise CartError(f"Товара с артикулом {sku} нет в каталоге")
        if qty <= 0:
            self.items.pop(p.sku, None)
            return
        self.items.pop(p.sku, None)
        self.add(shop, p.sku, qty)

    def remove(self, shop: Shop, sku: str) -> None:
        p = shop.product(sku)
        self.items.pop(p.sku if p else sku.upper(), None)

    def clear(self) -> None:
        self.items.clear()

    def lines(self, shop: Shop) -> list[Line]:
        out = []
        for sku, qty in self.items.items():
            p = shop.product(sku)
            if p is None:  # товар убрали из каталога, пока корзина жила
                continue
            out.append(Line(p.sku, p.name, p.price, qty, p.payment_subject or shop.receipt.payment_subject))
        return out

    def total(self, shop: Shop) -> Decimal:
        return sum((ln.total for ln in self.lines(shop)), Decimal("0.00"))

    def to_json(self) -> dict[str, int]:
        return dict(self.items)

    @classmethod
    def from_json(cls, data: dict | None) -> "Cart":
        return cls({str(k): int(v) for k, v in (data or {}).items()})


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_contact(raw: str) -> dict[str, str]:
    """Контакт покупателя для чека по 54-ФЗ: e-mail или телефон в формате E.164 (79000000000)."""
    raw = (raw or "").strip()
    if EMAIL_RE.match(raw):
        return {"email": raw.lower()}
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        return {"phone": "7" + digits[1:]}
    if len(digits) == 10 and digits[0] == "9":
        return {"phone": "7" + digits}
    raise CartError("Для чека нужен e-mail или российский номер телефона")


def build_receipt(shop: Shop, lines: list[Line], customer: dict[str, str]) -> dict:
    """Данные чека (сценарий «Платёж и чек одновременно») для create_payment / create_invoice / create_refund."""
    return {
        "customer": dict(customer),
        "items": [
            {
                "description": ln.name[:128],
                "amount": {"value": money(ln.unit_price), "currency": shop.currency},
                "vat_code": shop.receipt.vat_code,
                "quantity": ln.qty,
                "measure": "piece",
                "payment_subject": ln.payment_subject,
                "payment_mode": shop.receipt.payment_mode,
            }
            for ln in lines
        ],
        "internet": True,
        "tax_system_code": shop.receipt.tax_system_code,
    }


def build_invoice_cart(shop: Shop, lines: list[Line]) -> list[dict]:
    return [
        {
            "description": ln.name[:128],
            "price": {"value": money(ln.unit_price), "currency": shop.currency},
            "quantity": ln.qty,
        }
        for ln in lines
    ]


def describe_lines(lines: list[Line]) -> str:
    return "; ".join(f"{ln.name} × {ln.qty}" for ln in lines)
