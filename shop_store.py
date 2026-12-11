import sqlite3
from contextlib import contextmanager
from time import time
from uuid import uuid4


RESERVATION_SECONDS = 20 * 60
INVOICE_SECONDS = 30 * 60


class ShopStore:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS bot_preferences (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL CHECK (language IN ('vi', 'en'))
            );
            CREATE TABLE IF NOT EXISTS bot_customers (
                user_id INTEGER PRIMARY KEY,
                display_name TEXT NOT NULL,
                username TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE
            );
            CREATE TABLE IF NOT EXISTS products (
                sku TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                price INTEGER NOT NULL CHECK (price > 0),
                active INTEGER NOT NULL DEFAULT 1,
                category_id INTEGER REFERENCES categories(id)
            );
            CREATE TABLE IF NOT EXISTS inventory (
                id INTEGER PRIMARY KEY,
                sku TEXT NOT NULL REFERENCES products(sku),
                content TEXT NOT NULL,
                UNIQUE (sku, content)
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                buyer INTEGER NOT NULL,
                sku TEXT NOT NULL REFERENCES products(sku),
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                created INTEGER NOT NULL,
                checkout_id TEXT,
                hold_until INTEGER,
                item_id INTEGER UNIQUE REFERENCES inventory(id)
            );
            CREATE TABLE IF NOT EXISTS payments (
                charge TEXT PRIMARY KEY,
                order_id TEXT REFERENCES orders(id),
                buyer INTEGER NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('paid', 'refund_pending', 'refunded')),
                notified INTEGER NOT NULL DEFAULT 0,
                retry_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS payments_buyer ON payments(buyer);
            CREATE INDEX IF NOT EXISTS payments_order ON payments(order_id);

            CREATE INDEX IF NOT EXISTS orders_holds ON orders(hold_until);
        """)
        with self.transaction():
            columns = {column["name"] for column in self.db.execute("PRAGMA table_info(products)")}
            if "category_id" not in columns:
                self.db.execute("ALTER TABLE products ADD COLUMN category_id INTEGER REFERENCES categories(id)")

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def close(self):
        self.db.close()

    def language(self, user_id):
        row = self.db.execute("SELECT language FROM bot_preferences WHERE user_id=?", (user_id,)).fetchone()
        return row["language"] if row else "vi"

    def set_language(self, user_id, language):
        with self.transaction():
            self.db.execute("""
                INSERT INTO bot_preferences (user_id, language) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET language=excluded.language
            """, (user_id, language))

    def remember_customer(self, user):
        if not user.get("first_name"):
            return
        name = " ".join(filter(None, (user["first_name"], user.get("last_name"))))[:160]
        username = user.get("username", "")[:64]
        with self.db:
            self.db.execute("""
                INSERT INTO bot_customers VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, username=excluded.username
                WHERE display_name<>excluded.display_name OR username<>excluded.username
            """, (user["id"], name, username))

    def upsert_product(self, sku, name, price, category=None):
        with self.transaction():
            category_id = None
            if category:
                self.db.execute("INSERT INTO categories (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (category,))
                category_id = self.db.execute("SELECT id FROM categories WHERE name=?", (category,)).fetchone()["id"]
            self.db.execute("""
                INSERT INTO products (sku, name, price, category_id) VALUES (?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET name=excluded.name, price=excluded.price, active=1,
                    category_id=coalesce(excluded.category_id, products.category_id)
            """, (sku, name, price, category_id))

    def categories(self):
        return self.db.execute("""
            SELECT c.id, c.name FROM categories AS c
            WHERE EXISTS (SELECT 1 FROM products AS p WHERE p.active=1 AND p.category_id=c.id)
            ORDER BY c.name COLLATE NOCASE
        """).fetchall()

    def hide_product(self, sku):
        with self.db:
            result = self.db.execute("UPDATE products SET active=0 WHERE sku=?", (sku,))
        return result.rowcount > 0

    def add_stock(self, sku, items):
        with self.transaction():
            if not self.db.execute("SELECT 1 FROM products WHERE sku=?", (sku,)).fetchone():
                return None, 0
            added = self.db.executemany("""
                INSERT INTO inventory (sku, content) VALUES (?, ?) ON CONFLICT(sku, content) DO NOTHING
            """, [(sku, item) for item in items]).rowcount
            return self.product(sku), added

    def products(self, sku=None, *, include_hidden=False, category_id=None, offset=0, limit=9, in_stock=False):
        return self.db.execute("""
            WITH listing AS (
            SELECT p.*, (
                SELECT count(*) FROM inventory AS i LEFT JOIN orders AS o
                  ON o.item_id=i.id AND (o.hold_until IS NULL OR o.hold_until>?)
                WHERE i.sku=p.sku AND o.id IS NULL
            ) AS stock
            FROM products AS p WHERE (? OR p.active=1) AND (? IS NULL OR p.sku=?)
              AND (? IS NULL OR p.category_id=?)
            )
            SELECT * FROM listing WHERE NOT ? OR stock>0
            ORDER BY name COLLATE NOCASE, sku LIMIT ? OFFSET ?
        """, (int(time()), include_hidden, sku, sku, category_id, category_id, in_stock, limit, offset)).fetchall()

    def product(self, sku):
        return next(iter(self.products(sku, include_hidden=True)), None)

    def create_order(self, sku, buyer):
        with self.transaction():
            product = self.product(sku)
            if not product or not product["active"] or not product["stock"]:
                return None
            order_id = uuid4().hex
            self.db.execute("""
                INSERT INTO orders (id, buyer, sku, name, price, created) VALUES (?, ?, ?, ?, ?, ?)
            """, (order_id, buyer, sku, product["name"], product["price"], int(time())))
            return self.order(order_id)

    def order(self, order_id):
        return self.db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()

    def release_expired(self, now):
        self.db.execute("""
            UPDATE orders SET item_id=NULL, hold_until=NULL WHERE hold_until<=?
        """, (now,))

    def free_item(self, sku):
        return self.db.execute("""
            SELECT i.id FROM inventory AS i LEFT JOIN orders AS o ON o.item_id=i.id
            WHERE i.sku=? AND o.id IS NULL ORDER BY i.id LIMIT 1
        """, (sku,)).fetchone()

    def reserve(self, order_id, buyer, price, checkout_id):
        now = int(time())
        with self.transaction():
            self.release_expired(now)
            order = self.order(order_id)
            if not order or order["buyer"] != buyer or order["price"] != price:
                return False
            if order["checkout_id"]:
                return order["checkout_id"] == checkout_id and order["hold_until"] is not None
            if order["created"] + INVOICE_SECONDS <= now or not self.product(order["sku"])["active"]:
                return False
            item = self.free_item(order["sku"])
            if not item:
                return False
            self.db.execute("""
                UPDATE orders SET item_id=?, checkout_id=?, hold_until=? WHERE id=?
            """, (item["id"], checkout_id, now + RESERVATION_SECONDS, order_id))
            return True

    def accept_payment(self, order_id, buyer, price, charge):
        with self.transaction():
            if self.db.execute("SELECT 1 FROM payments WHERE charge=?", (charge,)).fetchone():
                return
            self.release_expired(int(time()))
            order = self.order(order_id)
            status = "refund_pending"
            linked_order = None
            if order and order["buyer"] == buyer and order["price"] == price and order["checkout_id"]:
                prior = self.db.execute("SELECT 1 FROM payments WHERE order_id=?", (order_id,)).fetchone()
                if prior is None:
                    linked_order = order_id
                    item_id = order["item_id"]
                    if item_id is None:
                        item = self.free_item(order["sku"])
                        item_id = item["id"] if item else None
                    if item_id is not None:
                        self.db.execute("UPDATE orders SET item_id=?, hold_until=NULL WHERE id=?", (item_id, order_id))
                        status = "paid"
            self.db.execute("""
                INSERT INTO payments (charge, order_id, buyer, status) VALUES (?, ?, ?, ?)
            """, (charge, linked_order, buyer, status))

    def request_refund(self, order_id):
        with self.db:
            result = self.db.execute("""
                UPDATE payments SET status='refund_pending', notified=0, retry_at=0
                WHERE order_id=? AND status='paid'
            """, (order_id,))
        return result.rowcount > 0

    def mark_refunded(self, charge):
        with self.db:
            self.db.execute("""
                UPDATE payments SET status='refunded', notified=0, retry_at=0
                WHERE charge=? AND status<>'refunded'
            """, (charge,))

    def next_payment_work(self):
        return self.db.execute("""
            SELECT p.*, o.name, i.content FROM payments AS p
            LEFT JOIN orders AS o ON o.id=p.order_id LEFT JOIN inventory AS i ON i.id=o.item_id
            WHERE p.notified=0 AND p.retry_at<=? ORDER BY p.retry_at, p.rowid LIMIT 1
        """, (int(time()),)).fetchone()

    def record_notice(self, charge, *, sent, delay=60):
        with self.db:
            self.db.execute("UPDATE payments SET notified=?, retry_at=? WHERE charge=?",
                            (sent, 0 if sent else int(time()) + delay, charge))

    def purchases(self, buyer, order_id=None):
        return self.db.execute("""
            SELECT p.order_id, p.status, o.name, o.price, i.content FROM payments AS p
            JOIN orders AS o ON o.id=p.order_id LEFT JOIN inventory AS i ON i.id=o.item_id
            WHERE p.buyer=? AND (? IS NULL OR p.order_id=?) ORDER BY p.rowid DESC LIMIT 10
        """, (buyer, order_id, order_id)).fetchall()
