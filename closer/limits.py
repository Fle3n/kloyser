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


# --- расписание напоминаний об оплате ------------------------------------------------------

REMINDERS_OFF = {"0", "нет", "выкл", "off", "выключить", "не напоминать", "без напоминаний", "none"}
MIN_REMINDER, MAX_REMINDER, MAX_REMINDERS = 60, 7 * 86400, 5


def fmt_duration(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400} дн"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч"
    return f"{seconds // 60} мин"


def parse_schedule(raw: object) -> list[int]:
    """«10 мин, 24 ч» → [600, 86400]. Число без единицы — минуты. 0 — напоминания выключены."""
    text = str(raw if raw is not None else "").strip().lower()
    if text in REMINDERS_OFF:
        return []
    # дробная часть — только через точку: «10,60» продавец пишет как два напоминания
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-zа-яё]*)", text)
    if not parts:
        raise LimitError("Укажите время, например: 10 мин, 24 ч (или 0 — не напоминать)")
    out = []
    for num, unit in parts:
        value = float(num.replace(",", "."))
        if not unit or unit.startswith(("м", "m")):
            mult = 60
        elif unit.startswith(("ч", "h")):
            mult = 3600
        elif unit.startswith(("д", "d", "сут")):
            mult = 86400
        elif unit.startswith(("с", "s")):
            mult = 1
        else:
            raise LimitError(f"Не понял единицу «{unit}»: используйте мин, ч или дн")
        seconds = int(value * mult)
        if not MIN_REMINDER <= seconds <= MAX_REMINDER:
            raise LimitError("Каждое напоминание — от 1 минуты до 7 дней после выставления счёта")
        out.append(seconds)
    out = sorted(set(out))
    if len(out) > MAX_REMINDERS:
        raise LimitError(f"Не больше {MAX_REMINDERS} напоминаний")
    return out


class ReminderSchedule:
    """Когда напоминать неоплатившим покупателям: секунды от выставления счёта, по возрастанию."""

    KEY = "reminders"

    def __init__(self, store: Store, default: list[int]):
        self.store = store
        self.default = sorted(default)

    def get(self) -> list[int]:
        raw = self.store.get_kv(self.KEY)
        if raw is None:
            return list(self.default)
        if raw == "off":
            return []
        return [int(x) for x in raw.split(",") if x]

    def set(self, raw: object) -> list[int]:
        schedule = parse_schedule(raw)
        self.store.set_kv(self.KEY, ",".join(map(str, schedule)) if schedule else "off")
        self.store.audit("reminders_changed", {"schedule": schedule})
        return schedule

    def describe(self) -> str:
        schedule = self.get()
        if not schedule:
            return "напоминания выключены"
        return "через " + " и через ".join(fmt_duration(s) for s in schedule) + " после счёта"

    def short(self) -> str:
        schedule = self.get()
        return ", ".join(fmt_duration(s) for s in schedule) if schedule else "0"
