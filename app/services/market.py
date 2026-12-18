"""Chợ giữa các seller cùng một web quản trị.

Seller đăng gói hàng tự nhập lên chợ với giá chợ và giá tối thiểu treo. Seller khác lấy gói về bán trong bot của
mình; khi giao, tài khoản lấy từ kho người bán, ví chợ người treo bị trừ giá chợ và ví người bán được cộng.

Nguồn hàng API của quản trị viên cũng nằm trên chợ: mỗi gói nguồn là một gói chợ của quản trị viên, giá chợ và giá
tối thiểu bằng giá nguồn. Bot mua ở nguồn bằng khóa của quản trị viên rồi trừ ví chợ người treo.
"""

from contextlib import closing, contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from secrets import token_hex
import sqlite3
from time import time

from app.services.payments.binance import USDT_UNIT, usdt_label
from app.services.payments.sepay_orders import BankOrders
from app.services.shop import ShopStore
from app.services.supplier import MARKET_PREFIX, OWN_PREFIX, SupplierCatalog, SupplierProduct, fetch_products

LEDGER_KINDS = {"deposit": "Nạp ví chợ", "withdrawal": "Rút ví chợ", "purchase": "Nhập hàng chợ",
                "sale": "Bán qua chợ", "refund": "Hoàn tiền nhập hàng"}
DEPOSIT_METHODS = {"bep20": "USDT (BEP20)", "binance_pay": "Binance ID"}
DEPOSIT_STATES = {"pending": "Chờ duyệt", "approved": "Đã cộng ví", "rejected": "Từ chối"}
WITHDRAWAL_STATES = {"pending": "Chờ chuyển", "paid": "Đã chuyển", "rejected": "Từ chối · đã hoàn ví"}
SOURCE = "source"  # listings.database of the admin's source products: the goods come from the source API


def unit_price(product):
    """A source product's price for one unit in VND, or None when the bot cannot quote it."""
    if product.currency != "VND" or product.group == "other":
        return None
    amount = Decimal(product.amount)
    return int(amount) if 0 < amount <= 2**62 and amount == amount.to_integral_value() else None


class Market:
    def __init__(self, path):
        # The admin's source catalog sits beside the market; bots refresh it at checkout with the admin's key.
        self.source = SupplierCatalog(Path(path).with_name("source.sqlite3"))
        self.source_cache = (None, {})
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
            -- part of a sale kept back for the warranty period, paid to the seller when it ends
            CREATE TABLE IF NOT EXISTS holds (
                reference TEXT PRIMARY KEY,
                seller TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                release_at INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'held' CHECK (state IN ('held','released','refunded')),
                settled INTEGER
            );
            CREATE TABLE IF NOT EXISTS trusted (account TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS changes (
                id INTEGER PRIMARY KEY,
                listing_id INTEGER NOT NULL,
                note TEXT NOT NULL,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                method TEXT NOT NULL CHECK (method IN ('bep20','binance_pay')),
                address TEXT NOT NULL,
                usdt_units INTEGER NOT NULL CHECK (usdt_units > 0),
                amount INTEGER NOT NULL CHECK (amount > 0),
                state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','paid','rejected')),
                txid TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                created INTEGER NOT NULL,
                settled INTEGER
            );
        """)

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def close(self):
        self.db.close()
        self.source.close()

    def source_settings(self):
        values = dict(self.db.execute("SELECT key, value FROM settings WHERE key LIKE 'source_%'").fetchall())
        return {"key": values.get("source_key", ""), "seller": values.get("source_seller", ""),
                "synced": int(values.get("source_synced") or 0)}

    def configure_source(self, key, seller):
        """Save the admin's source API key (empty forgets it); the admin's account sells the source goods."""
        with self.transaction():
            self.db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                (("source_key", key), ("source_seller", seller)))

    def source_products(self):
        """The source catalog by product id, read again only after a sync saved a new one."""
        fetched = self.source.db.execute("SELECT fetched_at FROM supplier_catalog").fetchone()
        if fetched != self.source_cache[0]:
            self.source_cache = (fetched, {product.product_id: product for product in self.source.load()[1]})
        return self.source_cache[1]

    def sync_source(self):
        """Fetch the source catalog with the admin's key and list every product as the admin's. Returns the count.

        Raises CatalogError when the source cannot be read. A product the source drops keeps its listing with no stock,
        so resellers keep their price for when it comes back.
        """
        settings = self.source_settings()
        if not settings["key"] or not settings["seller"]:
            return None
        products = fetch_products(settings["key"])
        self.source.save(products)
        listed = {row["sku"]: row for row in self.db.execute("SELECT * FROM listings WHERE database=?", (SOURCE,))}
        for product in products:
            price, old = unit_price(product), listed.get(product.product_id)
            if price is None or (old and (old["seller"], old["name"], old["description"], old["price"])
                                 == (settings["seller"], product.name, product.description, price)):
                continue
            self.put(settings["seller"], "", SOURCE, {"sku": product.product_id, "name": product.name,
                                                      "description": product.description, "category": None}, price, price)
        with self.db:
            self.db.execute("INSERT INTO settings (key, value) VALUES ('source_synced', ?) ON CONFLICT (key) DO UPDATE "
                            "SET value=excluded.value", (str(int(time())),))
        return len(products)

    def source_listing(self, product_id):
        """The listing behind a market product id when it is one of the admin's source products."""
        number = product_id.removeprefix(MARKET_PREFIX)
        if not product_id.startswith(MARKET_PREFIX) or not number.isdigit():
            return None
        listing = self.listing(int(number))
        return listing if listing and listing["database"] == SOURCE else None

    def settle_source(self, reseller, job, result):
        """Charge the reseller once the source took the admin's money for a paid order; give it back if the source
        then cancels. Safe to call again with the same result."""
        listing = self.source_listing(job["product_id"])
        charged = result.state in {"fulfilled", "supplier_pending"} or (result.state == "review" and result.provider_code)
        if listing is None or not (charged or result.state == "rejected"):
            return
        reference, cost, now = f"{reseller}:{job['code']}", job["cost"], int(time())
        with self.transaction():
            trade = self.db.execute("SELECT state FROM trades WHERE reseller=? AND code=?", (reseller, job["code"])).fetchone()
            if charged and trade is None:
                self.db.execute("""
                    INSERT INTO trades (reseller, code, listing_id, seller, database, sku, name, quantity, cost, state, delivery, created)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'done', ?, ?)
                """, (reseller, job["code"], listing["id"], listing["seller"], SOURCE, listing["sku"], listing["name"],
                      job["quantity"], cost, result.content, now))
                self.db.executemany("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, ?, ?, ?, ?)",
                                    ((reseller, "purchase", reference, -cost, now), (listing["seller"], "sale", reference, cost, now)))
            elif result.state == "rejected" and trade and trade["state"] == "done":
                self.db.execute("UPDATE trades SET state='failed' WHERE reseller=? AND code=?", (reseller, job["code"]))
                self.db.executemany("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'refund', ?, ?, ?, ?)",
                                    ((reseller, reference, cost, "Nguồn hàng hủy đơn", now),
                                     (listing["seller"], f"{reference}:seller", -cost, "Nguồn hàng hủy đơn", now)))

    def listings(self):
        return self.db.execute("SELECT * FROM listings ORDER BY name COLLATE NOCASE, id").fetchall()

    def listing(self, listing_id):
        return self.db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()

    def put(self, seller, bot, database, product, price, min_price):
        """List or update one of the seller's own products; product is its ShopStore row.

        Resellers see the change at once; a change of name or price is also logged for them to read.
        """
        with self.db:
            old = self.db.execute("SELECT * FROM listings WHERE seller=? AND sku=?", (seller, product["sku"])).fetchone()
            if old:
                notes = [f"Tên: {old['name']} → {product['name']}" if old["name"] != product["name"] else "",
                         f"Giá chợ: {old['price']:,} → {price:,}" if old["price"] != price else "",
                         f"Giá tối thiểu treo: {old['min_price']:,} → {min_price:,}" if old["min_price"] != min_price else ""]
                if any(notes):
                    self.db.execute("INSERT INTO changes (listing_id, note, created) VALUES (?, ?, ?)",
                                    (old["id"], " · ".join(filter(None, notes)).replace(",", "."), int(time())))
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

    def changes(self, reseller, days=14):
        """What sellers changed in listings this account resells, newest first."""
        return self.db.execute("""
            SELECT c.*, l.name FROM changes AS c JOIN resales AS r ON r.listing_id=c.listing_id AND r.reseller=?
            JOIN listings AS l ON l.id=c.listing_id WHERE c.created>? ORDER BY c.id DESC LIMIT 50
        """, (reseller, int(time()) - days * 86400)).fetchall()

    def hold_settings(self):
        values = dict(self.db.execute("SELECT key, value FROM settings WHERE key IN ('hold_percent','hold_days')").fetchall())
        return {"percent": int(values.get("hold_percent") or 0), "days": int(values.get("hold_days") or 0)}

    def configure_holds(self, percent, days):
        with self.transaction():
            self.db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                (("hold_percent", str(percent)), ("hold_days", str(days))))

    def trusted(self):
        return {row[0] for row in self.db.execute("SELECT account FROM trusted")}

    def trust(self, account, trusted):
        with self.db:
            if trusted:
                self.db.execute("INSERT INTO trusted VALUES (?) ON CONFLICT DO NOTHING", (account,))
            else:
                self.db.execute("DELETE FROM trusted WHERE account=?", (account,))

    def held(self, account):
        return self.db.execute("SELECT coalesce(sum(amount), 0) FROM holds WHERE seller=? AND state='held'", (account,)).fetchone()[0]

    def holds(self, seller=None, limit=200):
        where, params = ("AND seller=?", (seller,)) if seller is not None else ("", ())
        return self.db.execute(f"""
            SELECT h.*, t.name, t.reseller, t.code FROM holds AS h
            LEFT JOIN trades AS t ON t.reseller || ':' || t.code = h.reference
            WHERE 1=1 {where} ORDER BY h.state <> 'held', h.release_at LIMIT ?
        """, (*params, limit)).fetchall()

    def release(self, reference=None, seller=None, *, due_only=False):
        """Pay held money to sellers: one hold, all of a seller's, or (due_only) every hold whose time has come."""
        now = int(time())
        with self.transaction():
            rows = self.db.execute("""
                SELECT * FROM holds WHERE state='held' AND (? IS NULL OR reference=?) AND (? IS NULL OR seller=?)
                AND (NOT ? OR release_at<=?)
            """, (reference, reference, seller, seller, due_only, now)).fetchall()
            for row in rows:
                self.db.execute("UPDATE holds SET state='released', settled=? WHERE reference=?", (now, row["reference"]))
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'sale', ?, ?, ?, ?)",
                                (row["seller"], f"{row['reference']}:release", row["amount"], "Trả tiền giữ bảo hành", now))
        return len(rows)

    def refund_hold(self, reseller, code):
        """A warranty refund on a market order: the held part of that sale goes back to the reseller. Returns it."""
        reference = f"{reseller}:{code}"
        now = int(time())
        with self.transaction():
            row = self.db.execute("SELECT * FROM holds WHERE reference=? AND state='held'", (reference,)).fetchone()
            if row is None:
                return 0
            self.db.execute("UPDATE holds SET state='refunded', settled=? WHERE reference=?", (now, reference))
            self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'refund', ?, ?, ?, ?)",
                            (reseller, f"warranty:{reference}", row["amount"], "Hoàn từ tiền giữ bảo hành", now))
        return row["amount"]

    def trades(self, account, limit=200):
        """This account's market purchases (as reseller) and sales (as seller), newest first."""
        return self.db.execute("""
            SELECT t.*, h.amount AS held, h.state AS hold_state FROM trades AS t
            LEFT JOIN holds AS h ON h.reference = t.reseller || ':' || t.code
            WHERE t.reseller=? OR t.seller=? ORDER BY t.created DESC, t.rowid DESC LIMIT ?
        """, (account, account, limit)).fetchall()

    def ranking(self, limit=20):
        """Listings that sold the most through the market."""
        return self.db.execute("""
            SELECT t.listing_id, t.name, t.seller, sum(t.quantity) AS sold, sum(t.cost) AS revenue, count(DISTINCT t.reseller) AS resellers
            FROM trades AS t WHERE t.state='done' GROUP BY t.listing_id ORDER BY sold DESC, revenue DESC LIMIT ?
        """, (limit,)).fetchall()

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

    def binance_keys(self):
        """The operator's read-only Binance API key, only for checking Binance ID deposits; never sent to a browser."""
        values = dict(self.db.execute("SELECT key, value FROM settings WHERE key IN ('binance_key','binance_secret')").fetchall())
        return values.get("binance_key", ""), values.get("binance_secret", "")

    def configure_binance(self, key, secret):
        with self.transaction():
            self.db.executemany("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                (("binance_key", key), ("binance_secret", secret)))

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

    def request_withdrawal(self, account, method, address, usdt_units):
        """Take the money out of the wallet now, so it cannot be spent while the operator sends the USDT."""
        rate = self.deposit_settings()["rate"]
        if method not in DEPOSIT_METHODS or not rate:
            raise ValueError("Quản trị viên chưa mở rút ví chợ.")
        amount = usdt_units * rate // USDT_UNIT
        if amount <= 0:
            raise ValueError("Số USDT quá nhỏ.")
        now = int(time())
        with self.transaction():
            if self.balance(account) < amount:
                raise ValueError("Số dư ví chợ không đủ để rút.")
            withdrawal_id = self.db.execute("""
                INSERT INTO withdrawals (account, method, address, usdt_units, amount, created) VALUES (?, ?, ?, ?, ?, ?)
            """, (account, method, address, usdt_units, amount, now)).lastrowid
            self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'withdrawal', ?, ?, ?, ?)",
                            (account, f"withdrawal:{withdrawal_id}", -amount,
                             f"{DEPOSIT_METHODS[method]} · {usdt_label(usdt_units)} · {address}", now))
        return withdrawal_id

    def withdrawals(self, account=None, limit=200):
        where, params = ("WHERE account=?", (account,)) if account is not None else ("", ())
        return self.db.execute(f"SELECT * FROM withdrawals {where} ORDER BY state <> 'pending', id DESC LIMIT ?",
                               (*params, limit)).fetchall()

    def settle_withdrawal(self, withdrawal_id, paid, txid="", note=""):
        """Mark a withdrawal sent, or reject it and put the money back in the wallet."""
        with self.transaction():
            row = self.db.execute("SELECT * FROM withdrawals WHERE id=?", (withdrawal_id,)).fetchone()
            if row is None or row["state"] != "pending":
                raise ValueError("Yêu cầu này không còn chờ chuyển.")
            now = int(time())
            self.db.execute("UPDATE withdrawals SET state=?, txid=?, note=?, settled=? WHERE id=?",
                            ("paid" if paid else "rejected", txid, note, now, withdrawal_id))
            if not paid:
                # the ledger has no "return" kind, and changing its CHECK would need a table rebuild
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'deposit', ?, ?, ?, ?)",
                                (row["account"], f"withdrawal-return:{withdrawal_id}", row["amount"],
                                 f"Hoàn lệnh rút #{withdrawal_id}" + (f" · {note}" if note else ""), now))

    def stock(self, listing):
        """Accounts the seller can still hand over: unsold, and not held by the seller's own paid orders."""
        if listing["database"] == SOURCE:
            product = self.source_products().get(listing["sku"])
            return product.stock if product else 0
        path = Path(listing["database"])
        if not path.is_file():
            return 0
        with closing(ShopStore(path)) as store:
            row = store.product(listing["sku"])
            if not row or not row["active"]:
                return 0
            return max(0, row["stock"] - BankOrders(store).reserved(OWN_PREFIX + listing["sku"], ("paid", "sending")))

    def products(self, reseller, source=None, *, direct=False):
        """What the reseller's bot lists: (product priced at the market price, listing).

        A source product keeps its kind, purchase fields and live price from the source catalog (source: its products,
        else the saved catalog); its market price and minimum follow that price.
        """
        if direct and source is None:
            raise ValueError("Cần danh mục Canboso riêng của shop.")
        found = {product.product_id: product for product in source} if source is not None else self.source_products()
        if not direct and not self.source_settings()["key"]:
            found = {}  # without the admin's key the bot cannot buy at the source
        result = []
        for listing in self.resold(reseller):
            product_id = MARKET_PREFIX + str(listing["id"])
            item = found.get(listing["sku"]) if listing["database"] == SOURCE else None
            if listing["database"] != SOURCE:
                product = SupplierProduct(product_id, listing["name"], "account", str(listing["price"]), "VND",
                                          self.stock(listing), listing["description"])
            elif item and (price := unit_price(item)):
                product, listing = replace(item, product_id=product_id), dict(listing) | {"price": price, "min_price": price}
            else:
                product = SupplierProduct(product_id, listing["name"], "account", str(listing["price"]), "VND", 0,
                                          listing["description"])
            result.append((product, listing))
        return result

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
                # Part of the sale is kept for the warranty period unless the operator trusts the seller.
                hold = self.hold_settings()
                held = 0 if trade["seller"] in self.trusted() else trade["cost"] * hold["percent"] // 100
                if trade["cost"] - held:
                    self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'sale', ?, ?, ?)",
                                    (trade["seller"], reference, trade["cost"] - held, now))
                if held:
                    self.db.execute("INSERT INTO holds (reference, seller, amount, release_at) VALUES (?, ?, ?, ?)",
                                    (reference, trade["seller"], held, now + hold["days"] * 86400))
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
