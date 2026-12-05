"""Хранилище на SQLite: диалоги, корзины, заказы, согласования и журнал решений агента."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from .money import Cart

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    chat_key TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    business_connection_id TEXT,
    customer_name TEXT,
    contact_json TEXT,
    cart_json TEXT NOT NULL DEFAULT '{}',
    paused_until TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_key TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_chat ON messages(chat_key, id);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_key TEXT NOT NULL,
    shop TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    total TEXT NOT NULL,
    status TEXT NOT NULL,
    kind TEXT,
    yk_id TEXT,
    pay_url TEXT,
    payment_id TEXT,
    customer_json TEXT,
    reminders INTEGER NOT NULL DEFAULT 0,
    last_reminder_at TEXT,
    refunded TEXT NOT NULL DEFAULT '0',
    created_at TEXT NOT NULL,
    paid_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(status);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    chat_key TEXT,
    order_id INTEGER,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS products (
    shop TEXT NOT NULL,
    sku TEXT NOT NULL,
    name TEXT NOT NULL,
    price TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    in_stock INTEGER NOT NULL DEFAULT 1,
    payment_subject TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (shop, sku)
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    chat_key TEXT,
    payload_json TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Chat:
    chat_key: str
    channel: str
    chat_id: int
    business_connection_id: str | None
    customer_name: str | None
    contact: dict | None
    cart: Cart
    paused_until: str | None


@dataclass
class Order:
    id: int
    chat_key: str
    shop: str
    lines: list[dict]
    total: Decimal
    status: str
    kind: str | None
    yk_id: str | None
    pay_url: str | None
    payment_id: str | None
    customer: dict | None
    reminders: int
    last_reminder_at: str | None
    created_at: str
    paid_at: str | None
    refunded: Decimal = Decimal("0")


class Store:
    def __init__(self, path: Path | str = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(orders)")}
            if "refunded" not in cols:  # миграция базы, созданной до учёта возвратов
                self._db.execute("ALTER TABLE orders ADD COLUMN refunded TEXT NOT NULL DEFAULT '0'")
                self._db.commit()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    # --- чаты ----------------------------------------------------------------------------

    def chat(self, channel: str, chat_id: int, *, business_connection_id: str | None = None,
             customer_name: str | None = None) -> Chat:
        key = f"{channel}:{chat_id}"
        self._exec(
            """INSERT INTO chats(chat_key, channel, chat_id, business_connection_id, customer_name, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(chat_key) DO UPDATE SET
                 business_connection_id=COALESCE(excluded.business_connection_id, chats.business_connection_id),
                 customer_name=COALESCE(excluded.customer_name, chats.customer_name)""",
            (key, channel, chat_id, business_connection_id, customer_name, now_iso()),
        )
        return self.get_chat(key)

    def get_chat(self, chat_key: str) -> Chat:
        r = self._all("SELECT * FROM chats WHERE chat_key=?", (chat_key,))[0]
        return Chat(r["chat_key"], r["channel"], r["chat_id"], r["business_connection_id"], r["customer_name"],
                    json.loads(r["contact_json"]) if r["contact_json"] else None,
                    Cart.from_json(json.loads(r["cart_json"])), r["paused_until"])

    def save_cart(self, chat_key: str, cart: Cart) -> None:
        self._exec("UPDATE chats SET cart_json=?, updated_at=? WHERE chat_key=?",
                   (json.dumps(cart.to_json()), now_iso(), chat_key))

    def save_contact(self, chat_key: str, contact: dict) -> None:
        self._exec("UPDATE chats SET contact_json=?, updated_at=? WHERE chat_key=?",
                   (json.dumps(contact, ensure_ascii=False), now_iso(), chat_key))

    def pause(self, chat_key: str, until_iso: str | None) -> None:
        self._exec("UPDATE chats SET paused_until=? WHERE chat_key=?", (until_iso, chat_key))

    # --- сообщения -----------------------------------------------------------------------

    def add_message(self, chat_key: str, role: str, content: str) -> None:
        self._exec("INSERT INTO messages(chat_key, role, content, ts) VALUES (?,?,?,?)",
                   (chat_key, role, content, now_iso()))

    def messages_since(self, chat_key: str, after_id: int = 0, limit: int = 100) -> list[dict]:
        rows = self._all("SELECT id, role, content, ts FROM messages WHERE chat_key=? AND id>? ORDER BY id LIMIT ?",
                         (chat_key, after_id, limit))
        return [dict(r) for r in rows]

    def history_ts(self, chat_key: str, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT role, content, ts FROM messages WHERE chat_key=? ORDER BY id DESC LIMIT ?",
                         (chat_key, limit))
        return [dict(r) for r in reversed(rows)]

    def history(self, chat_key: str, limit: int = 20) -> list[dict]:
        rows = self._all("SELECT role, content FROM messages WHERE chat_key=? ORDER BY id DESC LIMIT ?",
                         (chat_key, limit))
        return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    # --- заказы --------------------------------------------------------------------------

    def create_order(self, chat_key: str, shop: str, lines: list[dict], total: Decimal, status: str,
                     customer: dict | None) -> Order:
        cur = self._exec(
            "INSERT INTO orders(chat_key, shop, lines_json, total, status, customer_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (chat_key, shop, json.dumps(lines, ensure_ascii=False), str(total), status,
             json.dumps(customer, ensure_ascii=False) if customer else None, now_iso()),
        )
        return self.order(cur.lastrowid)

    def update_order(self, order_id: int, **fields: Any) -> Order:
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE orders SET {cols} WHERE id=?", (*fields.values(), order_id))
        return self.order(order_id)

    def order(self, order_id: int) -> Order:
        return self._to_order(self._all("SELECT * FROM orders WHERE id=?", (order_id,))[0])

    def orders(self, *, status: str | None = None, chat_key: str | None = None, limit: int = 100) -> list[Order]:
        sql, params = "SELECT * FROM orders WHERE 1=1", []
        if status:
            sql += " AND status=?"
            params.append(status)
        if chat_key:
            sql += " AND chat_key=?"
            params.append(chat_key)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [self._to_order(r) for r in self._all(sql, tuple(params))]

    def open_order(self, chat_key: str) -> Order | None:
        for o in self.orders(chat_key=chat_key, limit=10):
            if o.status in {"awaiting_payment", "pending_approval"}:
                return o
        return None

    @staticmethod
    def _to_order(r: sqlite3.Row) -> Order:
        return Order(r["id"], r["chat_key"], r["shop"], json.loads(r["lines_json"]), Decimal(r["total"]),
                     r["status"], r["kind"], r["yk_id"], r["pay_url"], r["payment_id"],
                     json.loads(r["customer_json"]) if r["customer_json"] else None,
                     r["reminders"], r["last_reminder_at"], r["created_at"], r["paid_at"],
                     Decimal(r["refunded"] or "0"))

    # --- согласования владельца ------------------------------------------------------------

    def add_approval(self, kind: str, payload: dict, *, chat_key: str | None = None, order_id: int | None = None) -> int:
        cur = self._exec(
            "INSERT INTO approvals(kind, chat_key, order_id, payload_json, created_at) VALUES (?,?,?,?,?)",
            (kind, chat_key, order_id, json.dumps(payload, ensure_ascii=False), now_iso()),
        )
        return cur.lastrowid

    def approval(self, approval_id: int) -> dict | None:
        rows = self._all("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not rows:
            return None
        r = rows[0]
        return {**dict(r), "payload": json.loads(r["payload_json"])}

    def decide_approval(self, approval_id: int, status: str) -> bool:
        cur = self._exec("UPDATE approvals SET status=?, decided_at=? WHERE id=? AND status='pending'",
                         (status, now_iso(), approval_id))
        return cur.rowcount == 1

    def pending_approvals(self) -> list[dict]:
        return [{**dict(r), "payload": json.loads(r["payload_json"])}
                for r in self._all("SELECT * FROM approvals WHERE status='pending' ORDER BY id")]

    # --- каталог ---------------------------------------------------------------------------

    def products(self, shop: str, *, include_archived: bool = False) -> list[dict]:
        sql = "SELECT * FROM products WHERE shop=?" + ("" if include_archived else " AND archived=0")
        rows = self._all(sql + " ORDER BY position, rowid", (shop,))
        return [{**dict(r), "aliases": json.loads(r["aliases_json"])} for r in rows]

    def upsert_product(self, shop: str, p: dict) -> None:
        pos = self._all("SELECT COALESCE(MAX(position), 0) + 1 AS n FROM products WHERE shop=?", (shop,))[0]["n"]
        self._exec(
            """INSERT INTO products(shop, sku, name, price, aliases_json, description, in_stock, payment_subject,
                                    archived, position, updated_at)
               VALUES (?,?,?,?,?,?,?,?,0,?,?)
               ON CONFLICT(shop, sku) DO UPDATE SET name=excluded.name, price=excluded.price,
                 aliases_json=excluded.aliases_json, description=excluded.description, in_stock=excluded.in_stock,
                 payment_subject=excluded.payment_subject, archived=0, updated_at=excluded.updated_at""",
            (shop, p["sku"], p["name"], p["price"], json.dumps(p.get("aliases", []), ensure_ascii=False),
             p.get("description", ""), 1 if p.get("in_stock", True) else 0, p.get("payment_subject"), pos, now_iso()),
        )

    def archive_product(self, shop: str, sku: str) -> bool:
        cur = self._exec("UPDATE products SET archived=1, updated_at=? WHERE shop=? AND sku=? AND archived=0",
                         (now_iso(), shop, sku))
        return cur.rowcount == 1

    # --- настройки, которые меняются во время работы ---------------------------------------

    def get_kv(self, key: str) -> str | None:
        rows = self._all("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_kv(self, key: str, value: str) -> None:
        self._exec("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))

    def reset_conversations(self) -> int:
        """Очищает переписку и корзины (перед демо); заказы, каталог и журнал остаются."""
        n = self._all("SELECT COUNT(*) AS n FROM messages")[0]["n"]
        self._exec("DELETE FROM messages")
        self._exec("UPDATE chats SET cart_json='{}', paused_until=NULL")
        self._exec("DELETE FROM kv WHERE key LIKE 'reopened:%' OR key LIKE 'buyer_mode:%'")
        return n

    # --- журнал --------------------------------------------------------------------------

    def audit(self, kind: str, payload: dict, chat_key: str | None = None) -> None:
        self._exec("INSERT INTO audit(ts, kind, chat_key, payload_json) VALUES (?,?,?,?)",
                   (now_iso(), kind, chat_key, json.dumps(payload, ensure_ascii=False, default=str)))

    def audit_tail(self, limit: int = 30, kind: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM audit", []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in self._all(sql, tuple(params))]
