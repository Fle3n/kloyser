"""Лимит крупного заказа: выше этой суммы счёт выставляется только после «Да» владельца.

Значение по умолчанию — из профиля магазина (shop.toml, policy.autopilot_limit). Владелец меняет его
во время работы — командой /limit, фразой в чате или в веб-кабинете; новое значение хранится в базе.
0 — без лимита: агент выставляет счёт на любую сумму сам.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from .shop import fmt_rub
from .store import Store

MAX_LIMIT = Decimal("10000000")
NO_LIMIT_WORDS = {"0", "нет", "без лимита", "без", "off", "выкл", "отключить", "none"}


class LimitError(ValueError):
    pass


def parse_limit(raw: object) -> Decimal:
    text = str(raw if raw is not None else "").strip().lower()
    if text in NO_LIMIT_WORDS:
        return Decimal("0")
    text = re.sub(r"[\s  ₽]|руб\w*|р\.", "", text).replace(",", ".")
    try:
        value = Decimal(text)
    except InvalidOperation as e:
        raise LimitError(f"Лимит «{raw}» — не число. Пример: 20000, или 0 — без лимита") from e
    if value < 0 or value > MAX_LIMIT:
        raise LimitError("Лимит — от 0 (без лимита) до 10 000 000 ₽")
    return value.quantize(Decimal("0.01"))


class OrderLimit:
    KEY = "order_limit"

    def __init__(self, store: Store, default: Decimal | None):
        self.store = store
        self.default = default if default is not None else Decimal("0")

    def get(self) -> Decimal | None:
        """Текущий лимит; None — без лимита."""
        raw = self.store.get_kv(self.KEY)
        value = Decimal(raw) if raw not in (None, "") else self.default
        return None if value <= 0 else value

    def set(self, raw: object) -> Decimal | None:
        value = parse_limit(raw)
        self.store.set_kv(self.KEY, str(value))
        self.store.audit("order_limit_changed", {"limit": str(value)})
        return self.get()

    def needs_approval(self, total: Decimal) -> bool:
        limit = self.get()
        return limit is not None and total > limit

    def describe(self) -> str:
        limit = self.get()
        return "без лимита" if limit is None else fmt_rub(limit)
