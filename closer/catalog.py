"""Каталог магазина: добавление, изменение и снятие товаров во время работы.

Источник правды — база. При первом запуске каталог переносится из shop.toml / catalog.csv,
дальше владелец правит его из чата («добавь свечу „Кедр“ за 1590») или в веб-кабинете.
Агент-продавец видит изменения сразу: промпт с каталогом собирается на каждом сообщении.
"""

from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, InvalidOperation

from .shop import Product, Shop
from .store import Store

MAX_PRICE = Decimal("10000000")
_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                      "t", "u", "f", "h", "c", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"]))


class CatalogError(ValueError):
    pass


def parse_price(raw: object) -> Decimal:
    try:
        value = Decimal(str(raw).replace("₽", "").replace(" ", "").replace(" ", "").replace(",", "."))
    except InvalidOperation as e:
        raise CatalogError(f"Цена «{raw}» — не число") from e
    if value <= 0 or value > MAX_PRICE:
        raise CatalogError("Цена должна быть больше 0 и меньше 10 млн ₽")
    return value.quantize(Decimal("0.01"))


def make_sku(name: str, taken: set[str]) -> str:
    words = re.findall(r"[a-zа-яё0-9]+", name.lower())[:2] or ["item"]
    base = "-".join("".join(_TRANSLIT.get(ch, ch) for ch in w) for w in words).upper()[:20] or "ITEM"
    sku, n = base, 2
    while sku in taken:
        sku, n = f"{base}-{n}", n + 1
    return sku


def _aliases(raw: object) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        raw = raw.replace(";", ",").split(",")
    return [str(a).strip() for a in raw if str(a).strip()][:10]


class CatalogService:
    def __init__(self, shop: Shop, store: Store):
        self.shop = shop
        self.store = store

    def load(self) -> None:
        """Первый запуск: переносим каталог из файлов в базу. Дальше читаем из базы."""
        if not self.store.products(self.shop.slug, include_archived=True):
            for p in self.shop.catalog.values():
                self.store.upsert_product(self.shop.slug, self._to_row(p))
        self._refresh()

    def _refresh(self) -> None:
        self.shop.catalog = {
            r["sku"]: Product(sku=r["sku"], name=r["name"], price=Decimal(r["price"]), aliases=tuple(r["aliases"]),
                              description=r["description"], in_stock=bool(r["in_stock"]),
                              payment_subject=r["payment_subject"])
            for r in self.store.products(self.shop.slug)
        }

    @staticmethod
    def _to_row(p: Product) -> dict:
        return {"sku": p.sku, "name": p.name, "price": str(p.price), "aliases": list(p.aliases),
                "description": p.description, "in_stock": p.in_stock, "payment_subject": p.payment_subject}

    def items(self) -> list[dict]:
        return [{**self._to_row(p), "price": str(p.price)} for p in self.shop.catalog.values()]

    def save(self, *, name: str | None = None, price: object = None, sku: str | None = None,
             aliases: object = None, description: str | None = None, in_stock: bool | None = None,
             payment_subject: str | None = None) -> Product:
        """Добавить товар (без sku) или изменить существующий (с sku). Не переданные поля не меняются."""
        current = self.shop.product(sku) if sku else None
        if sku and current is None:
            raise CatalogError(f"Товара с артикулом {sku} нет в каталоге")
        if current is None:
            if not name or price is None:
                raise CatalogError("Для нового товара нужны название и цена")
            all_skus = {r["sku"] for r in self.store.products(self.shop.slug, include_archived=True)}
            sku = make_sku(name, all_skus)
            # артикул архивного товара с тем же названием переиспользуем
            for r in self.store.products(self.shop.slug, include_archived=True):
                if r["archived"] and r["name"].strip().lower() == name.strip().lower():
                    sku = r["sku"]
        clean_name = (name if name is not None else current.name).strip()[:128]
        if not clean_name:
            raise CatalogError("Название не может быть пустым")
        if payment_subject not in (None, "", "commodity", "service", "job"):
            raise CatalogError("Признак предмета расчёта: commodity (товар), service (услуга) или job (работа)")
        row = {
            "sku": sku.upper(),
            "name": clean_name,
            "price": str(parse_price(price) if price is not None else current.price),
            "aliases": _aliases(aliases) if aliases is not None else list(current.aliases if current else ()),
            "description": (description if description is not None else (current.description if current else "")).strip()[:300],
            "in_stock": in_stock if in_stock is not None else (current.in_stock if current else True),
            "payment_subject": payment_subject or (current.payment_subject if current else None),
        }
        self.store.upsert_product(self.shop.slug, row)
        self.store.audit("catalog_saved", {"sku": row["sku"], "name": row["name"], "price": row["price"],
                                           "in_stock": row["in_stock"], "new": current is None})
        self._refresh()
        return self.shop.catalog[row["sku"]]

    def remove(self, sku: str) -> Product:
        p = self.shop.product(sku)
        if p is None:
            raise CatalogError(f"Товара с артикулом {sku} нет в каталоге")
        self.store.archive_product(self.shop.slug, p.sku)
        self.store.audit("catalog_removed", {"sku": p.sku, "name": p.name})
        self._refresh()
        return p

    def import_csv(self, text: str) -> int:
        """CSV с колонками name, price и необязательными sku, aliases, description, in_stock."""
        reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
        if not reader.fieldnames or not {"name", "price"} <= {f.strip().lower() for f in reader.fieldnames}:
            raise CatalogError("В CSV нужны колонки name и price")
        count = 0
        for i, raw in enumerate(reader, start=2):
            row = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if k}
            if not row.get("name"):
                continue
            sku = row.get("sku", "").upper() or None
            try:
                if sku and self.shop.product(sku) is None:
                    self.store.upsert_product(self.shop.slug, {"sku": sku, "name": row["name"][:128],
                                                               "price": str(parse_price(row["price"])),
                                                               "aliases": _aliases(row.get("aliases")),
                                                               "description": row.get("description", "")})
                    self._refresh()
                else:
                    self.save(sku=sku, name=row["name"], price=row["price"], aliases=row.get("aliases") or None,
                              description=row.get("description") or None)
            except CatalogError as e:
                raise CatalogError(f"Строка {i}: {e}") from e
            count += 1
        return count
