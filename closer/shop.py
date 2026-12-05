"""Профиль магазина (тенанта): каталог, тон общения, налоговые настройки для чеков.

Новый магазин = новая папка в shops/ с файлом shop.toml (и при желании catalog.csv).
Код при этом не меняется — так «Клоузер» подключается к любому клиенту ЮKassa.
"""

from __future__ import annotations

import csv
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path


class ShopConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Product:
    sku: str
    name: str
    price: Decimal
    aliases: tuple[str, ...] = ()
    description: str = ""
    in_stock: bool = True
    payment_subject: str | None = None  # переопределяет признак предмета расчёта для чека


@dataclass(frozen=True)
class ReceiptSettings:
    enabled: bool = True
    tax_system_code: int = 2  # УСН «доходы»
    vat_code: int = 1  # без НДС
    payment_subject: str = "commodity"
    payment_mode: str = "full_payment"


@dataclass
class Shop:
    slug: str
    name: str
    about: str
    tone: str
    checklist: str = ""
    currency: str = "RUB"
    payment_flow: str = "invoice"  # invoice — счёт с корзиной; payment — платёжная ссылка
    invoice_ttl_hours: int = 72
    receipt: ReceiptSettings = field(default_factory=ReceiptSettings)
    autopilot_limit: Decimal | None = None
    max_qty_per_item: int = 20
    catalog: dict[str, Product] = field(default_factory=dict)

    def product(self, sku: str) -> Product | None:
        return self.catalog.get(sku.strip().upper())

    def catalog_prompt(self) -> str:
        rows = []
        for p in self.catalog.values():
            stock = "" if p.in_stock else " (НЕТ В НАЛИЧИИ)"
            alias = f"; ещё называют: {', '.join(p.aliases)}" if p.aliases else ""
            desc = f" — {p.description}" if p.description else ""
            rows.append(f"- {p.sku}: {p.name}, {fmt_rub(p.price)}{stock}{desc}{alias}")
        return "\n".join(rows)


def fmt_rub(value: Decimal) -> str:
    q = value.quantize(Decimal("0.01"))
    whole = f"{int(q):,}".replace(",", " ")
    kop = int((q - int(q)) * 100)
    return f"{whole} ₽" if kop == 0 else f"{whole},{kop:02d} ₽"


def _price(raw: object, where: str) -> Decimal:
    try:
        value = Decimal(str(raw).replace(" ", "").replace(",", "."))
    except InvalidOperation as e:
        raise ShopConfigError(f"{where}: цена «{raw}» — не число") from e
    if value <= 0:
        raise ShopConfigError(f"{where}: цена должна быть больше нуля")
    return value.quantize(Decimal("0.01"))


def _product(row: dict, where: str) -> Product:
    sku = str(row.get("sku", "")).strip().upper()
    name = str(row.get("name", "")).strip()
    if not sku or not name:
        raise ShopConfigError(f"{where}: у товара должны быть sku и name")
    aliases = row.get("aliases") or ()
    if isinstance(aliases, str):
        aliases = [a.strip() for a in aliases.replace(";", ",").split(",") if a.strip()]
    in_stock = row.get("in_stock", True)
    if isinstance(in_stock, str):
        in_stock = in_stock.strip().lower() not in {"0", "false", "нет", "no"}
    return Product(
        sku=sku,
        name=name[:128],
        price=_price(row.get("price"), f"{where} ({sku})"),
        aliases=tuple(aliases),
        description=str(row.get("description", "")).strip(),
        in_stock=bool(in_stock),
        payment_subject=row.get("payment_subject") or None,
    )


def load_catalog_csv(path: Path) -> dict[str, Product]:
    catalog: dict[str, Product] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for i, row in enumerate(csv.DictReader(f), start=2):
            p = _product(row, f"{path.name}:{i}")
            catalog[p.sku] = p
    return catalog


def load_shop(shop_dir: Path) -> Shop:
    cfg_path = shop_dir / "shop.toml"
    if not cfg_path.exists():
        raise ShopConfigError(f"Не найден {cfg_path}")
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    s = data.get("shop", {})
    r = data.get("receipt", {})
    pol = data.get("policy", {})
    shop = Shop(
        slug=s.get("slug") or shop_dir.name,
        name=s.get("name") or shop_dir.name,
        about=s.get("about", ""),
        tone=s.get("tone", "вежливо, на «вы», коротко"),
        checklist=s.get("checklist", "").strip(),
        currency=s.get("currency", "RUB"),
        payment_flow=s.get("payment_flow", "invoice"),
        invoice_ttl_hours=int(s.get("invoice_ttl_hours", 72)),
        receipt=ReceiptSettings(
            enabled=bool(r.get("enabled", True)),
            tax_system_code=int(r.get("tax_system_code", 2)),
            vat_code=int(r.get("vat_code", 1)),
            payment_subject=r.get("payment_subject", "commodity"),
            payment_mode=r.get("payment_mode", "full_payment"),
        ),
        autopilot_limit=_price(pol["autopilot_limit"], "policy.autopilot_limit") if "autopilot_limit" in pol else None,
        max_qty_per_item=int(pol.get("max_qty_per_item", 20)),
    )
    if shop.payment_flow not in {"invoice", "payment"}:
        raise ShopConfigError("shop.payment_flow должен быть invoice или payment")
    if not 1 <= shop.invoice_ttl_hours <= 30 * 24:
        raise ShopConfigError("shop.invoice_ttl_hours: от 1 часа до 30 дней (лимит счетов ЮKassa)")
    for i, row in enumerate(data.get("catalog", []), start=1):
        p = _product(row, f"shop.toml catalog #{i}")
        shop.catalog[p.sku] = p
    csv_path = shop_dir / "catalog.csv"
    if csv_path.exists():
        shop.catalog.update(load_catalog_csv(csv_path))
    if not shop.catalog:
        raise ShopConfigError("Каталог пуст: добавьте [[catalog]] в shop.toml или catalog.csv")
    return shop
