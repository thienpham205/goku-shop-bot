"""Chợ giữa các seller cùng một web quản trị.

Seller đăng gói hàng tự nhập lên chợ với giá chợ và giá tối thiểu treo. Seller khác lấy gói về bán trong bot của
mình; khi giao, tài khoản lấy từ kho người bán, ví chợ người treo bị trừ giá chợ và ví người bán được cộng.
"""

from contextlib import closing, contextmanager
from pathlib import Path
from secrets import token_hex
import sqlite3
from time import time

from app.services.payments.binance import USDT_UNIT, usdt_label
from app.services.payments.sepay_orders import BankOrders
from app.services.shop import ShopStore
from app.services.supplier import MARKET_PREFIX, OWN_PREFIX, SupplierProduct

LEDGER_KINDS = {"deposit": "Nạp ví chợ", "withdrawal": "Rút ví chợ", "purchase": "Nhập hàng chợ",
                "sale": "Bán qua chợ", "refund": "Hoàn tiền nhập hàng"}
DEPOSIT_METHODS = {"bep20": "USDT (BEP20)", "binance_pay": "Binance ID"}
DEPOSIT_STATES = {"pending": "Chờ duyệt", "approved": "Đã cộng ví", "rejected": "Từ chối"}


class Market:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA journal_mode = WAL;
            CREATE TABLE IF NOT EXISTS listings (
                id INTEGER PRIMARY KEY,
                seller TEXT NOT NULL,
                bot TEXT NOT NULL,
                database TEXT NOT NULL,
                sku TEXT NOT NULL,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category TEXT,
                price INTEGER NOT NULL CHECK (price > 0),
                min_price INTEGER NOT NULL,
                updated INTEGER NOT NULL,
                UNIQUE (seller, sku),
                CHECK (min_price >= price)
            );
            CREATE TABLE IF NOT EXISTS resales (
                listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                reseller TEXT NOT NULL,
                bot TEXT NOT NULL,
                created INTEGER NOT NULL,
                PRIMARY KEY (listing_id, reseller)
            );
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('deposit','withdrawal','purchase','sale','refund')),
                reference TEXT NOT NULL,
                delta INTEGER NOT NULL CHECK (delta <> 0),
                note TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL,
                UNIQUE (kind, reference)
            );
            CREATE TABLE IF NOT EXISTS trades (
                reseller TEXT NOT NULL,
                code TEXT NOT NULL,
                listing_id INTEGER NOT NULL,
                seller TEXT NOT NULL,
                database TEXT NOT NULL,
                sku TEXT NOT NULL,
                name TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                cost INTEGER NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('taking','done','failed')),
                delivery TEXT,
                created INTEGER NOT NULL,
                PRIMARY KEY (reseller, code)
            );
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                method TEXT NOT NULL CHECK (method IN ('bep20','binance_pay')),
                txid TEXT NOT NULL,
                usdt_units INTEGER NOT NULL CHECK (usdt_units > 0),
                amount INTEGER NOT NULL CHECK (amount > 0),
                state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','approved','rejected')),
                note TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL,
                settled INTEGER
            );
            -- a TxID pays for one deposit; rejecting a request frees it for a corrected one
            CREATE UNIQUE INDEX IF NOT EXISTS deposits_txid ON deposits (method, txid) WHERE state <> 'rejected';
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def close(self):
        self.db.close()

    def listings(self):
        return self.db.execute("SELECT * FROM listings ORDER BY name COLLATE NOCASE, id").fetchall()

    def listing(self, listing_id):
        return self.db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()

    def put(self, seller, bot, database, product, price, min_price):
        """List or update one of the seller's own products; product is its ShopStore row."""
        with self.db:
            self.db.execute("""
                INSERT INTO listings (seller, bot, database, sku, name, description, category, price, min_price, updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(seller, sku) DO UPDATE SET bot=excluded.bot, database=excluded.database, name=excluded.name,
                    description=excluded.description, category=excluded.category, price=excluded.price,
                    min_price=excluded.min_price, updated=excluded.updated
            """, (seller, bot, str(database), product["sku"], product["name"], product["description"], product["category"],
                  price, min_price, int(time())))

    def remove(self, seller, listing_id):
        with self.db:
            return self.db.execute("DELETE FROM listings WHERE id=? AND seller=?", (listing_id, seller)).rowcount == 1

    def resellers(self):
        """Bots reselling each listing."""
        result = {}
        for row in self.db.execute("SELECT listing_id, bot FROM resales ORDER BY created"):
            result.setdefault(row["listing_id"], []).append(row["bot"])
        return result

    def resold(self, reseller):
        return self.db.execute("""
            SELECT l.* FROM resales AS r JOIN listings AS l ON l.id=r.listing_id WHERE r.reseller=?
            ORDER BY l.name COLLATE NOCASE, l.id
        """, (reseller,)).fetchall()

    def resell(self, listing_id, reseller, bot):
        with self.db:
            self.db.execute("INSERT INTO resales VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                            (listing_id, reseller, bot, int(time())))

    def drop(self, listing_id, reseller):
        with self.db:
            self.db.execute("DELETE FROM resales WHERE listing_id=? AND reseller=?", (listing_id, reseller))

    def balance(self, account):
        return self.db.execute("SELECT coalesce(sum(delta), 0) FROM ledger WHERE account=?", (account,)).fetchone()[0]

    def history(self, account, limit=200):
        return self.db.execute("SELECT * FROM ledger WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)).fetchall()

    def adjust(self, account, delta, note):
        """Record money the operator received (positive) or paid out (negative) for an account's market wallet."""
        with self.transaction():
            if delta < 0 and self.balance(account) + delta < 0:
                raise ValueError("Số dư ví chợ không đủ để rút.")
            self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, ?, ?, ?, ?, ?)",
                            (account, "deposit" if delta > 0 else "withdrawal", token_hex(8), delta, note, int(time())))

    def deposit_settings(self):
        """Where sellers send USDT for their market wallet, and how many VND one USDT adds."""
        values = dict(self.db.execute("SELECT key, value FROM settings").fetchall())
        return {"bep20": values.get("bep20", ""), "binance_pay": values.get("binance_pay", ""),
                "rate": int(values.get("rate") or 0)}

    def configure_deposits(self, bep20, binance_pay, rate):
        with self.transaction():
            self.db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                (("bep20", bep20), ("binance_pay", binance_pay), ("rate", str(rate))))

    def request_deposit(self, account, method, txid, usdt_units):
        """A seller's word that they sent USDT; the wallet only moves when the operator approves it."""
        settings = self.deposit_settings()
        if method not in DEPOSIT_METHODS or not settings[method] or not settings["rate"]:
            raise ValueError("Phương thức nạp này chưa được mở.")
        amount = usdt_units * settings["rate"] // USDT_UNIT
        if amount <= 0:
            raise ValueError("Số USDT quá nhỏ.")
        try:
            with self.transaction():
                return self.db.execute("""
                    INSERT INTO deposits (account, method, txid, usdt_units, amount, created) VALUES (?, ?, ?, ?, ?, ?)
                """, (account, method, txid, usdt_units, amount, int(time()))).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError("TxID này đã được gửi xác nhận.") from None

    def deposits(self, account=None, limit=200):
        """Requests waiting for the operator first, then the newest."""
        where, params = ("WHERE account=?", (account,)) if account is not None else ("", ())
        return self.db.execute(f"SELECT * FROM deposits {where} ORDER BY state <> 'pending', id DESC LIMIT ?",
                               (*params, limit)).fetchall()

    def settle_deposit(self, deposit_id, approve, note=""):
        """Approve a pending deposit, crediting the wallet once, or reject it."""
        with self.transaction():
            row = self.db.execute("SELECT * FROM deposits WHERE id=?", (deposit_id,)).fetchone()
            if row is None or row["state"] != "pending":
                raise ValueError("Yêu cầu này không còn chờ duyệt.")
            now = int(time())
            self.db.execute("UPDATE deposits SET state=?, note=?, settled=? WHERE id=?",
                            ("approved" if approve else "rejected", note, now, deposit_id))
            if approve:
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'deposit', ?, ?, ?, ?)",
                                (row["account"], f"request:{deposit_id}", row["amount"],
                                 f"{DEPOSIT_METHODS[row['method']]} · {usdt_label(row['usdt_units'])} · {row['txid']}", now))

    def stock(self, listing):
        """Accounts the seller can still hand over: unsold, and not held by the seller's own paid orders."""
        path = Path(listing["database"])
        if not path.is_file():
            return 0
        with closing(ShopStore(path)) as store:
            row = store.product(listing["sku"])
            if not row or not row["active"]:
                return 0
            return max(0, row["stock"] - BankOrders(store).reserved(OWN_PREFIX + listing["sku"], ("paid", "sending")))

    def products(self, reseller):
        """What the reseller's bot lists: (product priced at the market price, listing)."""
        return [(SupplierProduct(MARKET_PREFIX + str(listing["id"]), listing["name"], "account", str(listing["price"]),
                                 "VND", self.stock(listing), listing["description"]), listing)
                for listing in self.resold(reseller)]

    def deliver(self, reseller, job):
        """Buy a reseller's paid order from the seller.

        Returns the accounts handed over, or None when the order cannot be supplied; the reseller's wallet is then
        refunded. Safe to call again for the same order after a crash or a locked database.
        """
        code, quantity = job["code"], job["quantity"]
        reference = f"{reseller}:{code}"
        now = int(time())
        with self.transaction():
            trade = self.db.execute("SELECT * FROM trades WHERE reseller=? AND code=?", (reseller, code)).fetchone()
            if trade is None:
                listing = self.listing(int(job["product_id"].removeprefix(MARKET_PREFIX)))
                if listing is None or self.balance(reseller) < listing["price"] * quantity:
                    return None
                cost = listing["price"] * quantity
                self.db.execute("""
                    INSERT INTO trades (reseller, code, listing_id, seller, database, sku, name, quantity, cost, state, created)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'taking', ?)
                """, (reseller, code, listing["id"], listing["seller"], listing["database"], listing["sku"], listing["name"],
                      quantity, cost, now))
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'purchase', ?, ?, ?)",
                                (reseller, reference, -cost, now))
                trade = self.db.execute("SELECT * FROM trades WHERE reseller=? AND code=?", (reseller, code)).fetchone()
            elif trade["state"] != "taking":
                return trade["delivery"]
        delivery = take_accounts(trade, now)
        with self.transaction():
            if delivery is None:
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'refund', ?, ?, ?)",
                                (reseller, reference, trade["cost"], now))
            else:
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'sale', ?, ?, ?)",
                                (trade["seller"], reference, trade["cost"], now))
            self.db.execute("UPDATE trades SET state=?, delivery=? WHERE reseller=? AND code=?",
                            ("failed" if delivery is None else "done", delivery, reseller, code))
        return delivery


def take_accounts(trade, now):
    """Move the trade's accounts out of the seller's inventory, once: order rows named after the trade hold them."""
    path = Path(trade["database"])
    if not path.is_file():
        return None
    ids = [f"mkt-{trade['reseller']}-{trade['code']}-{number}" for number in range(1, trade["quantity"] + 1)]
    marks = ",".join("?" * len(ids))
    with closing(ShopStore(path)) as store:
        orders = BankOrders(store)  # its schema check must run outside the transaction below
        with store.transaction():
            taken = store.db.execute(f"""
                SELECT i.content FROM orders AS o JOIN inventory AS i ON i.id=o.item_id WHERE o.id IN ({marks}) ORDER BY o.id
            """, ids).fetchall()
            if not taken:
                product = store.product(trade["sku"])
                reserved = orders.reserved(OWN_PREFIX + trade["sku"], ("paid", "sending"))
                if not product or not product["active"] or product["stock"] - reserved < trade["quantity"]:
                    return None
                taken = store.db.execute("""
                    SELECT i.id, i.content FROM inventory AS i LEFT JOIN orders AS o ON o.item_id=i.id
                    WHERE i.sku=? AND o.id IS NULL ORDER BY i.id LIMIT ?
                """, (trade["sku"], trade["quantity"])).fetchall()
                if len(taken) < trade["quantity"]:
                    return None
                store.db.executemany("""
                    INSERT INTO orders (id, buyer, sku, name, price, created, item_id) VALUES (?, 0, ?, ?, ?, ?, ?)
                """, [(order_id, trade["sku"], trade["name"], trade["cost"] // trade["quantity"], now, item["id"])
                      for order_id, item in zip(ids, taken)])
    return "\n".join(row["content"] for row in taken)
