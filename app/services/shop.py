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
            CREATE TABLE IF NOT EXISTS bot_blocked (
                user_id INTEGER PRIMARY KEY,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY,
                text TEXT NOT NULL,
                photo BLOB,
                file_id TEXT,
                pin INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'sending' CHECK (state IN ('sending', 'done', 'unpinning', 'unpinned')),
                cursor INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                failed INTEGER NOT NULL DEFAULT 0,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS broadcast_messages (
                broadcast_id INTEGER NOT NULL REFERENCES broadcasts(id),
                user_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (broadcast_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS warranty_requests (
                code TEXT PRIMARY KEY,
                order_code TEXT NOT NULL,
                buyer INTEGER NOT NULL,
                note TEXT NOT NULL,
                photo TEXT,
                state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved')),
                reply TEXT,
                created INTEGER NOT NULL,
                resolved INTEGER,
                notified INTEGER NOT NULL DEFAULT 1
            );
            CREATE UNIQUE INDEX IF NOT EXISTS warranty_open_order ON warranty_requests(order_code) WHERE state='open';
            CREATE TABLE IF NOT EXISTS shop_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS restock_seen (product_id TEXT PRIMARY KEY);
        """)
        with self.transaction():
            columns = {column["name"] for column in self.db.execute("PRAGMA table_info(products)")}
            if "category_id" not in columns:
                self.db.execute("ALTER TABLE products ADD COLUMN category_id INTEGER REFERENCES categories(id)")
            for column in ("description", "guide"):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE products ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "kind" not in columns:
                # 'slot': nothing in the inventory, the buyer leaves an email and the shop hands it over by hand
                self.db.execute("ALTER TABLE products ADD COLUMN kind TEXT NOT NULL DEFAULT 'account'")
            customer_columns = {column["name"] for column in self.db.execute("PRAGMA table_info(bot_customers)")}
            for column, definition in (("ctv", "INTEGER NOT NULL DEFAULT 0"), ("referrer", "INTEGER"), ("referred", "INTEGER")):
                if column not in customer_columns:
                    self.db.execute(f"ALTER TABLE bot_customers ADD COLUMN {column} {definition}")
            if "outcome" not in {column["name"] for column in self.db.execute("PRAGMA table_info(warranty_requests)")}:
                self.db.execute("ALTER TABLE warranty_requests ADD COLUMN outcome TEXT")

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
                INSERT INTO bot_customers (user_id, display_name, username) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, username=excluded.username
                WHERE display_name<>excluded.display_name OR username<>excluded.username
            """, (user["id"], name, username))

    def category_id(self, category):
        if not category:
            return None
        self.db.execute("INSERT INTO categories (name) VALUES (?) ON CONFLICT(name) DO NOTHING", (category,))
        return self.db.execute("SELECT id FROM categories WHERE name=?", (category,)).fetchone()["id"]

    def upsert_product(self, sku, name, price, category=None):
        with self.transaction():
            self.db.execute("""
                INSERT INTO products (sku, name, price, category_id) VALUES (?, ?, ?, ?)
                ON CONFLICT(sku) DO UPDATE SET name=excluded.name, price=excluded.price, active=1,
                    category_id=coalesce(excluded.category_id, products.category_id)
            """, (sku, name, price, self.category_id(category)))

    def set_kind(self, sku, kind):
        with self.db:
            self.db.execute("UPDATE products SET kind=? WHERE sku=?", ("slot" if kind == "slot" else "account", sku))

    def settings(self):
        """Shop-wide sales settings the web admin edits and the bot reads as it goes."""
        return dict(self.db.execute("SELECT key, value FROM shop_settings").fetchall())

    def save_settings(self, values):
        with self.transaction():
            self.db.executemany("INSERT INTO shop_settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                [(key, str(value)) for key, value in values.items()])

    def set_ctv(self, user_id, ctv):
        with self.db:
            return self.db.execute("UPDATE bot_customers SET ctv=? WHERE user_id=?", (int(ctv), user_id)).rowcount == 1

    def newly_stocked(self, product_ids):
        """Products in stock now that were not at the last call; the first call only remembers them."""
        with self.transaction():
            seeded = self.db.execute("SELECT 1 FROM shop_settings WHERE key='restock_seeded'").fetchone()
            seen = {row[0] for row in self.db.execute("SELECT product_id FROM restock_seen")}
            current = set(product_ids)
            self.db.executemany("DELETE FROM restock_seen WHERE product_id=?", [(item,) for item in seen - current])
            self.db.executemany("INSERT INTO restock_seen VALUES (?)", [(item,) for item in current - seen])
            if not seeded:
                self.db.execute("INSERT INTO shop_settings VALUES ('restock_seeded', '1')")
                return set()
            return current - seen

    def set_details(self, sku, category, description, guide):
        """Set a product's category (empty clears it), description and usage guide."""
        with self.transaction():
            self.db.execute("UPDATE products SET category_id=?, description=?, guide=? WHERE sku=?",
                            (self.category_id(category), description, guide, sku))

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
            SELECT p.*, c.name AS category, (
                SELECT count(*) FROM inventory AS i LEFT JOIN orders AS o
                  ON o.item_id=i.id AND (o.hold_until IS NULL OR o.hold_until>?)
                WHERE i.sku=p.sku AND o.id IS NULL
            ) AS stock
            FROM products AS p LEFT JOIN categories AS c ON c.id=p.category_id WHERE (? OR p.active=1) AND (? IS NULL OR p.sku=?)
              AND (? IS NULL OR p.category_id=?)
            )
            SELECT * FROM listing WHERE NOT ? OR stock>0 OR kind='slot'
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

    def is_blocked(self, user_id):
        return self.db.execute("SELECT 1 FROM bot_blocked WHERE user_id=?", (user_id,)).fetchone() is not None

    def set_blocked(self, user_id, blocked):
        with self.db:
            if blocked:
                self.db.execute("INSERT OR IGNORE INTO bot_blocked VALUES (?, ?)", (user_id, int(time())))
            else:
                self.db.execute("DELETE FROM bot_blocked WHERE user_id=?", (user_id,))

    def create_broadcast(self, text, photo=None, pin=False):
        with self.db:
            return self.db.execute("INSERT INTO broadcasts(text, photo, pin, created) VALUES (?, ?, ?, ?)",
                                   (text, photo, int(pin), int(time()))).lastrowid

    def broadcast_work(self):
        return self.db.execute("""
            SELECT * FROM broadcasts WHERE state IN ('sending', 'unpinning') ORDER BY id LIMIT 1
        """).fetchone()

    def broadcast_targets(self, job, limit):
        # Recipients are walked in user_id order, so the cursor survives restarts without repeats.
        if job["state"] == "unpinning":
            return self.db.execute("""
                SELECT user_id, message_id FROM broadcast_messages WHERE broadcast_id=? AND user_id>?
                ORDER BY user_id LIMIT ?
            """, (job["id"], job["cursor"], limit)).fetchall()
        return self.db.execute("""
            SELECT user_id, NULL AS message_id FROM bot_customers
            WHERE user_id>? AND user_id NOT IN (SELECT user_id FROM bot_blocked) ORDER BY user_id LIMIT ?
        """, (job["cursor"], limit)).fetchall()

    def record_broadcast(self, job_id, user_id, message_id=None, *, delivered=True, pinned=False):
        with self.db:
            self.db.execute("""
                UPDATE broadcasts SET cursor=?, sent=sent+?, failed=failed+? WHERE id=? AND state='sending'
            """, (user_id, int(delivered), int(not delivered), job_id))
            if pinned:
                self.db.execute("INSERT OR IGNORE INTO broadcast_messages VALUES (?, ?, ?)", (job_id, user_id, message_id))

    def advance_unpin(self, job_id, user_id):
        with self.db:
            self.db.execute("UPDATE broadcasts SET cursor=? WHERE id=? AND state='unpinning'", (user_id, job_id))

    def keep_broadcast_file(self, job_id, file_id):
        # Telegram keeps the upload, so the stored bytes are no longer needed (an empty blob still marks a photo).
        with self.db:
            self.db.execute("UPDATE broadcasts SET file_id=?, photo=x'' WHERE id=?", (file_id, job_id))

    def finish_broadcast(self, job_id):
        with self.db:
            self.db.execute("""
                UPDATE broadcasts SET state=CASE state WHEN 'sending' THEN 'done' ELSE 'unpinned' END, cursor=0
                WHERE id=? AND state IN ('sending', 'unpinning')
            """, (job_id,))

    def request_unpin(self, job_id):
        with self.db:
            return self.db.execute("""
                UPDATE broadcasts SET state='unpinning', cursor=0 WHERE id=? AND state='done' AND pin=1
            """, (job_id,)).rowcount == 1

    def create_warranty(self, order_code, buyer, note, photo=None):
        code = "WRM" + uuid4().hex[:12].upper()
        try:
            with self.db:
                self.db.execute("""
                    INSERT INTO warranty_requests(code, order_code, buyer, note, photo, created) VALUES (?, ?, ?, ?, ?, ?)
                """, (code, order_code, buyer, note, photo, int(time())))
        except sqlite3.IntegrityError:
            return None  # this order already has an open request
        return code

    def open_warranty(self, order_code):
        return self.db.execute("SELECT code FROM warranty_requests WHERE order_code=? AND state='open'",
                               (order_code,)).fetchone()

    def resolve_warranty(self, code, reply, outcome="fixed"):
        """Close an open request; the bot then sends the reply. Refunds and replacements go through BankOrders."""
        with self.db:
            return self.db.execute("""
                UPDATE warranty_requests SET state='resolved', outcome=?, reply=?, resolved=?, notified=0
                WHERE code=? AND state='open'
            """, (outcome, reply, int(time()), code)).rowcount == 1

    def warranty_notice(self):
        return self.db.execute("""
            SELECT * FROM warranty_requests WHERE state='resolved' AND notified=0 ORDER BY resolved LIMIT 1
        """).fetchone()

    def warranty_notified(self, code):
        with self.db:
            self.db.execute("UPDATE warranty_requests SET notified=1 WHERE code=?", (code,))
