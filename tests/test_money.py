from decimal import Decimal

import pytest

from closer.money import Cart, CartError, build_invoice_cart, build_receipt, normalize_contact
from closer.shop import fmt_rub, load_catalog_csv


def test_total_comes_from_catalog(shop):
    cart = Cart()
    cart.add(shop, "lav-200", 2)
    cart.add(shop, "SET-3", 1)
    assert cart.total(shop) == Decimal("3670.00")


def test_quantity_limits_and_unknown_sku(shop):
    cart = Cart()
    with pytest.raises(CartError):
        cart.add(shop, "NOPE", 1)
    with pytest.raises(CartError):
        cart.add(shop, "LAV-200", 0)
    with pytest.raises(CartError):
        cart.add(shop, "LAV-200", shop.max_qty_per_item + 1)
    cart.add(shop, "LAV-200", 3)
    cart.set_qty(shop, "LAV-200", 0)
    assert cart.items == {}


def test_receipt_matches_54fz_shape(shop):
    cart = Cart({"LAV-200": 2, "DELIVERY-MSK": 1})
    receipt = build_receipt(shop, cart.lines(shop), {"email": "a@b.ru"})
    assert receipt["customer"] == {"email": "a@b.ru"}
    assert receipt["internet"] is True and receipt["tax_system_code"] == 2
    lav, delivery = receipt["items"]
    assert lav["amount"] == {"value": "890.00", "currency": "RUB"} and lav["quantity"] == 2
    assert lav["measure"] == "piece" and lav["payment_mode"] == "full_payment" and lav["vat_code"] == 1
    assert delivery["payment_subject"] == "service"


def test_invoice_cart_sums_to_total(shop):
    cart = Cart({"PINE-400": 3, "VAN-200": 1})
    total = sum(Decimal(i["price"]["value"]) * i["quantity"] for i in build_invoice_cart(shop, cart.lines(shop)))
    assert total == cart.total(shop) == Decimal("5760.00")


@pytest.mark.parametrize("raw,expected", [
    ("Anna@Example.com", {"email": "anna@example.com"}),
    ("+7 (916) 123-45-67", {"phone": "79161234567"}),
    ("89161234567", {"phone": "79161234567"}),
    ("9161234567", {"phone": "79161234567"}),
])
def test_contact_normalization(raw, expected):
    assert normalize_contact(raw) == expected


def test_contact_rejects_garbage():
    with pytest.raises(CartError):
        normalize_contact("позвоните мне")


def test_rub_format():
    assert fmt_rub(Decimal("3670")) == "3 670 ₽"
    assert fmt_rub(Decimal("99.5")) == "99,50 ₽"


def test_catalog_csv(tmp_path):
    path = tmp_path / "catalog.csv"
    path.write_text("sku,name,price,aliases\nA1,Торт «Наполеон»,\"2 400,00\",наполеон;торт\n", encoding="utf-8")
    catalog = load_catalog_csv(path)
    assert catalog["A1"].price == Decimal("2400.00")
    assert catalog["A1"].aliases == ("наполеон", "торт")


def test_fallback_models_always_in_chain(tmp_path, monkeypatch):
    from closer.config import FALLBACK_MODELS, PRIMARY_MODEL, load_settings

    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("LLM_MODELS", PRIMARY_MODEL)
    assert load_settings(empty).llm_models == [PRIMARY_MODEL, *FALLBACK_MODELS]
    monkeypatch.delenv("LLM_MODELS")
    assert load_settings(empty).llm_models[0] == PRIMARY_MODEL
