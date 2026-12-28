"""Chợ giữa các seller cùng một web quản trị.

Seller đăng gói hàng tự nhập lên chợ với giá chợ và giá tối thiểu treo. Seller khác lấy gói về bán trong bot của
mình; khi giao, tài khoản lấy từ kho người bán, ví chợ người treo bị trừ giá chợ và ví người bán được cộng.

Nguồn hàng API của quản trị viên cũng nằm trên chợ: mỗi gói nguồn là một gói chợ của quản trị viên, giá chợ và giá
tối thiểu bằng giá nguồn. Bot mua ở nguồn bằng khóa của quản trị viên rồi trừ ví chợ người treo.
"""

from contextlib import closing, contextmanager
from dataclasses import replace
from decimal import Decimal
import json
from math import inf
from pathlib import Path
import re
from secrets import token_hex
import sqlite3
from time import time

from app.services.payments.binance import USDT_UNIT, usdt_label
from app.services.payments.sepay_orders import BankOrders
from app.services.shop import HANDMADE, ShopStore
from app.services.providers import PROVIDERS, fetch as fetch_provider, fetch_balance as fetch_provider_balance, vnd_price
from app.services.supplier import MARKET_PREFIX, OWN_PREFIX, CatalogError, SupplierCatalog, SupplierProduct, fetch_products

LEDGER_KINDS = {"deposit": "Nạp ví chợ", "withdrawal": "Rút ví chợ", "purchase": "Nhập hàng chợ",
                "sale": "Bán qua chợ", "refund": "Hoàn tiền nhập hàng"}
DEPOSIT_METHODS = {"bep20": "USDT (BEP20)", "binance_pay": "Binance ID"}
DEPOSIT_STATES = {"pending": "Đang đối chiếu", "approved": "Đã cộng ví", "rejected": "Từ chối"}
WITHDRAWAL_STATES = {"pending": "Chờ chuyển", "paid": "Đã chuyển", "rejected": "Từ chối · đã hoàn ví"}
SOURCE = "source"  # listings.database of the admin's source products: the goods come from the source API


def provider_kind(sku):
    """Which other source a SOURCE listing comes from ("<kind>:<id>"), or None for the main source."""
    kind = sku.partition(":")[0]
    return kind if ":" in sku and kind in PROVIDERS else None
FEE, FEE_DAYS = 200_000, 30  # VND for so many days of the web, from the accounts the admin charges
WAITING = object()  # deliver(): the seller hands a "manual" product over by hand, the order waits for it
MONTH = 30 * 86400  # one share of a hold over several months


def unit_price(product):
    """A source product's price for one unit in VND, or None when the bot cannot quote it."""
    if product.currency != "VND" or product.group == "other":
        return None
    amount = Decimal(product.amount)
    return int(amount) if 0 < amount <= 2**62 and amount == amount.to_integral_value() else None


def market_price(listing, source_price, markup):
    """What a source product costs on the market: the admin's fixed price for it, never under the source price, else the
    source price plus a percentage: its own, or its source's (markup). In hundredths of a percent; rounded up to 1 đ."""
    if listing and listing["own_price"]:
        return max(listing["own_price"], source_price)
    if listing and listing["own_markup"] is not None:
        markup = listing["own_markup"]
    return -(-source_price * (10_000 + markup) // 10_000)


class Market:
    def __init__(self, path):
        # The admin's source catalog sits beside the market; bots refresh it at checkout with the admin's key.
        self.source = SupplierCatalog(Path(path).with_name("source.sqlite3"))
        self.source_cache = (None, {})
        self.provider_cache = (None, {})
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
            -- the last read of each other source: balance in its own money, products as JSON, why the last read failed
            CREATE TABLE IF NOT EXISTS provider_catalog (
                kind TEXT PRIMARY KEY,
                synced INTEGER NOT NULL DEFAULT 0,
                balance TEXT,
                error TEXT NOT NULL DEFAULT '',
                products TEXT NOT NULL DEFAULT '[]'
            );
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
            CREATE TABLE IF NOT EXISTS source_off (account TEXT PRIMARY KEY);
            -- charged: the admin asks this account for the fee; paid_until stays when that is turned off
            CREATE TABLE IF NOT EXISTS fees (account TEXT PRIMARY KEY, charged INTEGER NOT NULL, paid_until INTEGER NOT NULL DEFAULT 0);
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
        # A reseller's own name, brand, description and usage guide for a listing (NULL shows the seller's),
        # and whether it pays the seller in full at once, waiving the warranty hold for its own orders.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(resales)")}
        for column, kind in (("name", "TEXT"), ("category", "TEXT"), ("description", "TEXT"), ("guide", "TEXT"),
                             ("trust", "INTEGER NOT NULL DEFAULT 0")):
            if column not in columns:
                try:
                    self.db.execute(f"ALTER TABLE resales ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error):  # another bot added it first
                        raise
        # A change note may name one reseller and keep the listing's name and seller's bot, so a removal still reaches
        # the shops that resold the listing once the listing and its resales are gone. detail: [[what, before, after], ...]
        change_columns = {row[1] for row in self.db.execute("PRAGMA table_info(changes)")}
        for column, kind in (("kind", "TEXT NOT NULL DEFAULT 'changed'"), ("reseller", "TEXT"), ("name", "TEXT"), ("bot", "TEXT"),
                             ("detail", "TEXT NOT NULL DEFAULT '[]'")):
            if column not in change_columns:
                try:
                    self.db.execute(f"ALTER TABLE changes ADD COLUMN {column} {kind}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error):
                        raise
        # The admin's own market price or percentage for a source product (both NULL: its source's percentage), and whether the admin
        # took it out of sight: off the market and out of every reseller's bot, which keep their settings for it.
        # seller_guide: the guide when last listed, to tell an edit by (NULL: not known, as for source goods).
        listing_columns = {row[1] for row in self.db.execute("PRAGMA table_info(listings)")}
        for column in ("own_price INTEGER", "own_markup INTEGER", "hidden INTEGER NOT NULL DEFAULT 0", "seller_guide TEXT"):
            if column.split()[0] not in listing_columns:
                try:
                    self.db.execute(f"ALTER TABLE listings ADD COLUMN {column}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error):
                        raise
        # A trade of a product handed over by hand waits in 'taking' until its seller does that; email: whom a slot is
        # for; told: the seller's bot has announced it; source_cost: what the admin paid the source for it (NULL: not
        # known, or the seller's own goods), provider_code: the source's order code. Only the admin may see those.
        trade_columns = {row[1] for row in self.db.execute("PRAGMA table_info(trades)")}
        for column in ("manual INTEGER NOT NULL DEFAULT 0", "email TEXT NOT NULL DEFAULT ''", "told INTEGER NOT NULL DEFAULT 0",
                       "source_cost INTEGER", "provider_code TEXT"):
            if column.split()[0] not in trade_columns:
                try:
                    self.db.execute(f"ALTER TABLE trades ADD COLUMN {column}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error):
                        raise
        # A transfer that pays the fee for using the web instead of filling the market wallet.
        if "fee" not in {row[1] for row in self.db.execute("PRAGMA table_info(deposits)")}:
            try:
                self.db.execute("ALTER TABLE deposits ADD COLUMN fee INTEGER NOT NULL DEFAULT 0")
            except sqlite3.OperationalError as error:
                if "duplicate column" not in str(error):
                    raise
        # A hold on a product that lasts several months is paid out a share each month (done of months, paid so far).
        hold_columns = {row[1] for row in self.db.execute("PRAGMA table_info(holds)")}
        for column in ("months INTEGER NOT NULL DEFAULT 1", "done INTEGER NOT NULL DEFAULT 0", "paid INTEGER NOT NULL DEFAULT 0"):
            if column.split()[0] not in hold_columns:
                try:
                    self.db.execute(f"ALTER TABLE holds ADD COLUMN {column}")
                except sqlite3.OperationalError as error:
                    if "duplicate column" not in str(error):
                        raise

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

    def web_origin(self):
        """The address customers reach the web admin and its partner API at, or "" before the web saved it."""
        row = self.db.execute("SELECT value FROM settings WHERE key='web_origin'").fetchone()
        return row[0] if row else ""

    def set_web_origin(self, origin):
        with self.transaction():
            self.db.execute("INSERT INTO settings (key, value) VALUES ('web_origin', ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                            (origin,))

    def provider_key(self, kind):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", ("provider_key:" + kind,)).fetchone()
        return row[0] if row else ""

    def configure_provider(self, kind, key, seller):
        """Save the admin's API key for another source; an empty key forgets the key and what was read with it.
        The admin's account (seller) sells its goods, like the main source's."""
        with self.transaction():
            self.db.execute("INSERT INTO settings (key, value) VALUES ('source_seller', ?) ON CONFLICT (key) DO UPDATE "
                            "SET value=excluded.value WHERE value=''", (seller,))
            if key:
                self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                ("provider_key:" + kind, key))
            else:
                self.db.execute("DELETE FROM settings WHERE key=?", ("provider_key:" + kind,))
                self.db.execute("DELETE FROM provider_catalog WHERE kind=?", (kind,))

    def provider_state(self, kind):
        """What the last read of a source found; never its key."""
        row = self.db.execute("SELECT * FROM provider_catalog WHERE kind=?", (kind,)).fetchone()
        return {"key": bool(self.provider_key(kind)), "synced": row["synced"] if row else 0,
                "balance": row["balance"] if row else None, "error": row["error"] if row else "",
                "products": json.loads(row["products"]) if row else []}

    def provider_balance(self, kind):
        """The balance at a source now, in VND."""
        balance = fetch_provider_balance(kind, self.provider_key(kind))
        if balance is None:
            raise CatalogError(f"Không đọc được số dư {PROVIDERS[kind].name}.")
        return int(balance if PROVIDERS[kind].currency == "VND" else balance * self.deposit_settings()["rate"])

    def provider_products(self):
        """Every other source's products by "<kind>:<id>", priced in VND; none from a source whose money has no rate."""
        rate = self.deposit_settings()["rate"]
        synced = [tuple(row) for row in self.db.execute("SELECT kind, synced FROM provider_catalog ORDER BY kind")]
        if self.provider_cache[0] != (rate, synced):
            found = {}
            for row in self.db.execute("SELECT kind, products FROM provider_catalog").fetchall():
                for item in json.loads(row["products"]) if row["kind"] in PROVIDERS else ():
                    if price := vnd_price(item["price"], PROVIDERS[row["kind"]].currency, rate):
                        sku = f"{row['kind']}:{item['sku']}"
                        found[sku] = SupplierProduct(sku, item["name"], "account", str(price), "VND", item["stock"],
                                                     item.get("description", ""))
            self.provider_cache = ((rate, synced), found)
        return self.provider_cache[1]

    def sync_provider(self, kind):
        """Read a source's balance and catalog now and list it on the market. Keeps the last catalog and records why when the read fails
        (raises CatalogError); returns the product count."""
        try:
            balance, products = fetch_provider(kind, self.provider_key(kind))
        except CatalogError as error:
            with self.transaction():
                self.db.execute("INSERT INTO provider_catalog (kind, error) VALUES (?, ?) ON CONFLICT (kind) DO UPDATE SET error=excluded.error",
                                (kind, str(error)))
            raise
        rows = [{**product, "price": None if product["price"] is None else str(product["price"])} for product in products]
        with self.transaction():
            self.db.execute("""
                INSERT INTO provider_catalog (kind, synced, balance, error, products) VALUES (?, ?, ?, '', ?)
                ON CONFLICT (kind) DO UPDATE SET synced=excluded.synced, balance=excluded.balance, error='', products=excluded.products
            """, (kind, int(time()), None if balance is None else str(balance), json.dumps(rows, ensure_ascii=False)))
        self.provider_cache = (None, {})  # two reads can land in the same second
        self.list_source([product for sku, product in self.provider_products().items() if provider_kind(sku) == kind])
        return len(rows)

    def sync_providers(self):
        """Read every source the admin saved a key for; one that fails keeps its error and does not stop the rest."""
        for kind in PROVIDERS:
            if self.provider_key(kind):
                try:
                    self.sync_provider(kind)
                except CatalogError:
                    pass

    def source_products(self):
        """Every source's products by product id, read again only after a sync saved a new catalog."""
        fetched = self.source.db.execute("SELECT fetched_at FROM supplier_catalog").fetchone()
        if fetched != self.source_cache[0]:
            self.source_cache = (fetched, {product.product_id: product for product in self.source.load()[1]})
        return self.source_cache[1] | self.provider_products()

    def source_codes(self):
        """The source orders that already belong to an order of some shop."""
        return {row[0] for row in self.db.execute("SELECT provider_code FROM trades WHERE provider_code IS NOT NULL")}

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
        self.source_cache = (None, {})  # two reads can land in the same second
        self.list_source(products)
        with self.db:
            self.db.execute("INSERT INTO settings (key, value) VALUES ('source_synced', ?) ON CONFLICT (key) DO UPDATE "
                            "SET value=excluded.value", (str(int(time())),))
        return len(products)

    def list_source(self, products):
        """Put source products on the market as the admin's, writing only what changed."""
        settings, markups = self.source_settings(), self.markups()
        listed = {row["sku"]: row for row in self.db.execute("SELECT * FROM listings WHERE database=?", (SOURCE,))}
        for product in products:
            price, old = unit_price(product), listed.get(product.product_id)
            if price is not None:
                price = market_price(old, price, markups.get(provider_kind(product.product_id), 0))
            if price is None or (old and (old["seller"], old["name"], old["description"], old["price"])
                                 == (settings["seller"], product.name, product.description, price)):
                continue
            self.put(settings["seller"], "", SOURCE, {"sku": product.product_id, "name": product.name,
                                                      "description": product.description, "category": None}, price, price)

    def markups(self):
        """The admin's percentage over the source price by source kind (None: the main source), in hundredths of a percent."""
        return {key.partition(":")[2] or None: int(value)
                for key, value in self.db.execute("SELECT key, value FROM settings WHERE key LIKE 'markup:%'")}

    def set_source_markup(self, kind, markup):
        """Sell every product of a source at its price there plus a percentage, now and at each sync; products with a
        price or percentage of their own keep it."""
        with self.db:
            self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                            ("markup:" + (kind or ""), str(markup)))
        self.list_source([product for sku, product in self.source_products().items() if provider_kind(sku) == kind])

    def set_source_price(self, listing_id, price, markup=None):
        """The admin's fixed market price for a source product, or its own percentage over the source price (both None: its
        source's percentage). Resellers pay it, the admin keeps what it adds over the source price; it never sells under
        the source price. Returns the market price."""
        listing = self.listing(listing_id)
        if listing is None or listing["database"] != SOURCE:
            return None
        with self.db:
            self.db.execute("UPDATE listings SET own_price=?, own_markup=? WHERE id=?", (price, markup, listing_id))
        item = self.source_products().get(listing["sku"])
        if item is None or unit_price(item) is None:
            return price or listing["price"]
        self.list_source([item])
        return self.listing(listing_id)["price"]

    def hide_source(self, listing_id, hidden):
        """Take a source product off the market and out of every reseller's bot, or bring it back. Paid orders still go
        through."""
        with self.db:
            return self.db.execute("UPDATE listings SET hidden=? WHERE id=? AND database=?",
                                   (int(hidden), listing_id, SOURCE)).rowcount == 1

    def source_off(self):
        """Accounts the admin shows no source products: neither on the market nor in their bots."""
        return {row[0] for row in self.db.execute("SELECT account FROM source_off")}

    def show_source(self, account, shown):
        """Show one account every source product or none; its settings for those it resells stay. Paid orders still go
        through."""
        with self.db:
            if shown:
                self.db.execute("DELETE FROM source_off WHERE account=?", (account,))
            else:
                self.db.execute("INSERT INTO source_off VALUES (?) ON CONFLICT DO NOTHING", (account,))

    def source_listing(self, product_id):
        """The listing behind a market product id when it is one of the admin's source products."""
        number = product_id.removeprefix(MARKET_PREFIX)
        if not product_id.startswith(MARKET_PREFIX) or not number.isdigit():
            return None
        listing = self.listing(int(number))
        return listing if listing and listing["database"] == SOURCE else None

    def bought_at(self, kind):
        """Every market product id bought with the admin's balance at one source; kind None: the main source."""
        return {f"{MARKET_PREFIX}{row['id']}" for row in self.db.execute("SELECT id, sku FROM listings WHERE database=?", (SOURCE,))
                if provider_kind(row["sku"]) == kind}

    def settle_source(self, reseller, job, result):
        """Charge the reseller once the source took the admin's money for a paid order; give it back if the source
        then cancels. Safe to call again with the same result. False when another order already has this source order:
        two shops looking for a lost one at the same moment can find the same."""
        listing = self.source_listing(job["product_id"])
        charged = result.state in {"fulfilled", "supplier_pending"} or (result.state == "review" and result.provider_code)
        if listing is None or not (charged or result.state == "rejected"):
            return True
        reference, cost, now = f"{reseller}:{job['code']}", job["cost"], int(time())
        with self.transaction():
            trade = self.db.execute("SELECT state FROM trades WHERE reseller=? AND code=?", (reseller, job["code"])).fetchone()
            if charged and trade is None:
                if result.provider_code and self.db.execute("SELECT 1 FROM trades WHERE sku=? AND provider_code=?",
                                                            (listing["sku"], result.provider_code)).fetchone():
                    return False
                source_cost = result.cost
                if source_cost is None and (item := self.source_products().get(listing["sku"])) and (unit := unit_price(item)):
                    source_cost = unit * job["quantity"]
                self.db.execute("""
                    INSERT INTO trades (reseller, code, listing_id, seller, database, sku, name, quantity, cost, state, delivery, created,
                        email, source_cost, provider_code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'done', ?, ?, ?, ?, ?)
                """, (reseller, job["code"], listing["id"], listing["seller"], SOURCE, listing["sku"], listing["name"],
                      job["quantity"], cost, result.content, now, slot_email(job), source_cost, result.provider_code))
                self.db.executemany("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, ?, ?, ?, ?)",
                                    ((reseller, "purchase", reference, -cost, now), (listing["seller"], "sale", reference, cost, now)))
            elif result.state == "rejected" and trade and trade["state"] == "done":
                self.db.execute("UPDATE trades SET state='failed' WHERE reseller=? AND code=?", (reseller, job["code"]))
                self.db.executemany("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'refund', ?, ?, ?, ?)",
                                    ((reseller, reference, cost, "Nguồn hàng hủy đơn", now),
                                     (listing["seller"], f"{reference}:seller", -cost, "Nguồn hàng hủy đơn", now)))
        return True

    def listings(self):
        return self.db.execute("SELECT * FROM listings ORDER BY name COLLATE NOCASE, id").fetchall()

    def listing(self, listing_id):
        return self.db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()

    def put(self, seller, bot, database, product, price, min_price):
        """List or update one of the seller's own products; product is its ShopStore row.

        Resellers see the change at once; a change of name, price, description or guide is also logged for them to read.
        """
        guide = (product["guide"] or "") if "guide" in product.keys() else None
        with self.db:
            old = self.db.execute("SELECT * FROM listings WHERE seller=? AND sku=?", (seller, product["sku"])).fetchone()
            if old:
                detail = [(what, before, after) for what, before, after in (
                    ("Tên", old["name"], product["name"]),
                    ("Giá chợ", *(f"{value:,}".replace(",", ".") for value in (old["price"], price))),
                    ("Giá tối thiểu treo", *(f"{value:,}".replace(",", ".") for value in (old["min_price"], min_price))),
                    # a first description is not news: a source that starts sending them would log its whole catalog
                    ("Mô tả", old["description"], (product["description"] or "") if old["description"] else old["description"]),
                    ("Hướng dẫn sử dụng", old["seller_guide"], guide if old["seller_guide"] is not None else None),
                ) if before != after]
                if detail:
                    note = " · ".join(f"Đổi {what.lower()}" if what in {"Mô tả", "Hướng dẫn sử dụng"} else f"{what}: {before} → {after}"
                                      for what, before, after in detail)
                    self.db.execute("INSERT INTO changes (listing_id, note, created, detail) VALUES (?, ?, ?, ?)",
                                    (old["id"], note, int(time()), json.dumps(detail, ensure_ascii=False)))
            self.db.execute("""
                INSERT INTO listings (seller, bot, database, sku, name, description, category, price, min_price, updated, seller_guide)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(seller, sku) DO UPDATE SET bot=excluded.bot, database=excluded.database, name=excluded.name,
                    description=excluded.description, category=excluded.category, price=excluded.price,
                    min_price=excluded.min_price, updated=excluded.updated, seller_guide=excluded.seller_guide
            """, (seller, bot, str(database), product["sku"], product["name"], product["description"], product["category"],
                  price, min_price, int(time()), guide))

    def remove(self, seller, listing_id):
        with self.db:
            # every shop that resold it is told, by name: the listing and its resales go with the delete
            self.db.execute("""
                INSERT INTO changes (listing_id, note, created, kind, reseller, name, bot)
                SELECT l.id, '', ?, 'removed', r.reseller, l.name, l.bot FROM listings AS l JOIN resales AS r ON r.listing_id=l.id
                WHERE l.id=? AND l.seller=?
            """, (int(time()), listing_id, seller))
            return self.db.execute("DELETE FROM listings WHERE id=? AND seller=?", (listing_id, seller)).rowcount == 1

    def resellers(self):
        """Bots reselling each listing."""
        result = {}
        for row in self.db.execute("SELECT listing_id, bot FROM resales ORDER BY created"):
            result.setdefault(row["listing_id"], []).append(row["bot"])
        return result

    def resold(self, reseller):
        """What this account resells, without what the admin hid."""
        return self.db.execute("""
            SELECT l.*, r.name AS own_name, r.category AS own_category, r.description AS own_description, r.guide AS guide,
                r.trust
            FROM resales AS r JOIN listings AS l ON l.id=r.listing_id WHERE r.reseller=? AND NOT l.hidden
                AND NOT (l.database=? AND EXISTS(SELECT 1 FROM source_off WHERE account=r.reseller))
            ORDER BY l.name COLLATE NOCASE, l.id
        """, (reseller, SOURCE)).fetchall()

    def resell(self, listing_id, reseller, bot):
        with self.db:
            self.db.execute("INSERT INTO resales (listing_id, reseller, bot, created) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                            (listing_id, reseller, bot, int(time())))

    def rename(self, listing_id, reseller, name, category, description, guide):
        """The reseller's own name, brand, description and guide for a listing it resells; empty keeps the seller's, and so
        does a name or description left as the seller wrote it, or the seller's later edits would never show."""
        if listing := self.listing(listing_id):
            name, description = ("" if own.split() == listing[key].split() else own
                                 for own, key in ((name, "name"), (description, "description")))
        with self.db:
            return self.db.execute("""
                UPDATE resales SET name=?, category=?, description=?, guide=? WHERE listing_id=? AND reseller=?
            """, (name or None, category or None, description or None, guide or None, listing_id, reseller)).rowcount == 1

    def set_trust(self, listing_id, reseller, trust):
        with self.db:
            self.db.execute("UPDATE resales SET trust=? WHERE listing_id=? AND reseller=?", (int(bool(trust)), listing_id, reseller))

    def guide(self, listing_id, reseller):
        """The usage guide the reseller's buyer gets: the reseller's own, else the one the seller wrote."""
        row = self.db.execute("""
            SELECT r.guide, l.database, l.sku FROM resales AS r JOIN listings AS l ON l.id=r.listing_id
            WHERE r.listing_id=? AND r.reseller=?
        """, (listing_id, reseller)).fetchone()
        if row is None or row["guide"]:
            return row["guide"] if row else ""
        path = Path(row["database"])
        if row["database"] == SOURCE or not path.is_file():
            return ""
        with closing(ShopStore(path)) as store:
            product = store.product(row["sku"])
        return (product["guide"] or "") if product else ""

    def drop(self, listing_id, reseller):
        with self.db:
            self.db.execute("DELETE FROM resales WHERE listing_id=? AND reseller=?", (listing_id, reseller))

    def balance(self, account):
        return self.db.execute("SELECT coalesce(sum(delta), 0) FROM ledger WHERE account=?", (account,)).fetchone()[0]

    def history(self, account, limit=200):
        return self.db.execute("SELECT * FROM ledger WHERE account=? ORDER BY id DESC LIMIT ?", (account, limit)).fetchall()

    def changes(self, reseller, days=14, limit=50):
        """What sellers changed in listings since this account took them, and those they took off the market, newest first."""
        return self.db.execute("""
            SELECT c.id, c.listing_id, c.note, c.detail, c.created, c.kind, coalesce(c.name, l.name) AS name, coalesce(c.bot, l.bot) AS bot,
                   l.database
            FROM changes AS c LEFT JOIN listings AS l ON l.id=c.listing_id
            WHERE c.created>? AND NOT coalesce(l.hidden, 0)
                AND NOT (coalesce(l.database, '')=? AND EXISTS(SELECT 1 FROM source_off WHERE account=?)) AND (c.reseller=? OR (c.reseller IS NULL
                AND EXISTS(SELECT 1 FROM resales AS r WHERE r.listing_id=c.listing_id AND r.reseller=? AND r.created<=c.created)))
            ORDER BY c.id DESC LIMIT ?
        """, (int(time()) - days * 86400, SOURCE, reseller, reseller, reseller, limit)).fetchall()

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
        return self.db.execute("SELECT coalesce(sum(amount - paid), 0) FROM holds WHERE seller=? AND state='held'", (account,)).fetchone()[0]

    def holds(self, seller=None, limit=200):
        where, params = ("AND seller=?", (seller,)) if seller is not None else ("", ())
        return self.db.execute(f"""
            SELECT h.*, t.name, t.reseller, t.code FROM holds AS h
            LEFT JOIN trades AS t ON t.reseller || ':' || t.code = h.reference
            WHERE 1=1 {where} ORDER BY h.state <> 'held', h.release_at LIMIT ?
        """, (*params, limit)).fetchall()

    def release(self, reference=None, seller=None, *, due_only=False):
        """Pay held money to sellers: one hold, all of a seller's, or (due_only) every share whose time has come.
        A hold over several months pays one share a month; releasing it by hand pays all that is left."""
        now = int(time())
        with self.transaction():
            rows = self.db.execute("""
                SELECT * FROM holds WHERE state='held' AND (? IS NULL OR reference=?) AND (? IS NULL OR seller=?)
                AND (NOT ? OR release_at<=?)
            """, (reference, reference, seller, seller, due_only, now)).fetchall()
            for row in rows:
                done, release_at = row["done"], row["release_at"]
                while done < row["months"] and (not due_only or release_at <= now):
                    done += 1
                    release_at += MONTH
                paid = row["amount"] if done == row["months"] else row["amount"] * done // row["months"]
                self.db.execute("""
                    UPDATE holds SET done=?, paid=?, release_at=?, state=?, settled=? WHERE reference=?
                """, (done, paid, release_at, "released" if done == row["months"] else "held", now, row["reference"]))
                if paid > row["paid"]:
                    suffix = "" if row["months"] == 1 else f":{done}"
                    self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'sale', ?, ?, ?, ?)",
                                    (row["seller"], f"{row['reference']}:release{suffix}", paid - row["paid"],
                                     "Trả tiền giữ bảo hành" if row["months"] == 1 else f"Giải ngân tiền hold kỳ {done}/{row['months']}", now))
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
            left = row["amount"] - row["paid"]
            self.db.execute("INSERT INTO ledger (account, kind, reference, delta, note, created) VALUES (?, 'refund', ?, ?, ?, ?)",
                            (reseller, f"warranty:{reference}", left, "Hoàn từ tiền giữ bảo hành", now))
        return left

    def trades(self, account, limit=200):
        """This account's market purchases (as reseller) and sales (as seller), newest first."""
        return self.db.execute("""
            SELECT t.*, h.amount - h.paid AS held, h.state AS hold_state FROM trades AS t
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
                raise ValueError("Số dư ví chợ không đủ để trừ.")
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

    def fee(self, account):
        """{paid_until, due} of an account the admin charges for the web, else None."""
        row = self.db.execute("SELECT paid_until FROM fees WHERE account=? AND charged", (account,)).fetchone()
        return {"paid_until": row[0], "due": row[0] <= time()} if row else None

    def charge_fee(self, account, charged):
        with self.db:
            self.db.execute("INSERT INTO fees (account, charged) VALUES (?, ?) ON CONFLICT (account) DO UPDATE SET charged=excluded.charged",
                            (account, int(charged)))

    def extend_fee(self, account):
        """FEE_DAYS more, from the day the account is paid up to or from now; part of the caller's transaction."""
        self.db.execute("""
            INSERT INTO fees (account, charged, paid_until) VALUES (?, 0, ?)
            ON CONFLICT (account) DO UPDATE SET paid_until=max(paid_until, ?) + ?
        """, (account, int(time()) + FEE_DAYS * 86400, int(time()), FEE_DAYS * 86400))

    def fee_units(self):
        """The fee in USDT units, rounded up to a cent; None while the operator has no address or rate."""
        settings = self.deposit_settings()
        return -(-FEE * 100 // settings["rate"]) * (USDT_UNIT // 100) if settings["bep20"] and settings["rate"] else None

    def request_deposit(self, account, method, txid, usdt_units, *, fee=False):
        """A seller's word that they sent USDT; the wallet, or the days paid for with fee, only move when it is approved."""
        settings = self.deposit_settings()
        if method not in DEPOSIT_METHODS or not settings[method] or not settings["rate"]:
            raise ValueError("Phương thức nạp này chưa được mở.")
        amount = usdt_units * settings["rate"] // USDT_UNIT
        if amount <= 0:
            raise ValueError("Số USDT quá nhỏ.")
        try:
            with self.transaction():
                return self.db.execute("""
                    INSERT INTO deposits (account, method, txid, usdt_units, amount, created, fee) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (account, method, txid, usdt_units, FEE if fee else amount, int(time()), int(fee))).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError("TxID này đã được gửi xác nhận.") from None

    def deposits(self, account=None, limit=200):
        """Requests waiting for the operator first, then the newest."""
        where, params = ("WHERE account=?", (account,)) if account is not None else ("", ())
        return self.db.execute(f"SELECT * FROM deposits {where} ORDER BY state <> 'pending', id DESC LIMIT ?",
                               (*params, limit)).fetchall()

    def settle_deposit(self, deposit_id, approve, note=""):
        """Approve a pending deposit, crediting the wallet (or the days paid for) once, or reject it."""
        with self.transaction():
            row = self.db.execute("SELECT * FROM deposits WHERE id=?", (deposit_id,)).fetchone()
            if row is None or row["state"] != "pending":
                raise ValueError("Yêu cầu này không còn chờ duyệt.")
            now = int(time())
            self.db.execute("UPDATE deposits SET state=?, note=?, settled=? WHERE id=?",
                            ("approved" if approve else "rejected", note, now, deposit_id))
            if approve and row["fee"]:
                self.extend_fee(row["account"])
            elif approve:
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

    def supply(self, listing):
        """(kind, accounts the seller can still hand over): unsold, and not held by the seller's own paid orders; inf for
        a "manual" or "slot" product, which the seller hands over by hand."""
        if listing["database"] == SOURCE:
            product = self.source_products().get(listing["sku"])
            return ("manual" if product.not_ready else product.group, product.stock) if product else ("account", 0)
        path = Path(listing["database"])
        if not path.is_file():
            return "account", 0
        with closing(ShopStore(path)) as store:
            row = store.product(listing["sku"])
            if not row:
                return "account", 0
            if not row["active"]:
                return row["kind"], 0
            if row["kind"] in HANDMADE:
                return row["kind"], inf
            return row["kind"], max(0, row["stock"] - BankOrders(store).reserved(OWN_PREFIX + listing["sku"], ("paid", "sending")))

    def stocked(self, reseller):
        """({market product id: accounts in stock where the goods come from}, the ids among them of the admin's source) for
        what this account resells. Unpaid orders are not taken off, or their end would look like new stock. None is not
        known: no limit, handed over by hand, or not in the source's catalog now."""
        counts, source, found = {}, set(), self.source_products()
        for listing in self.resold(reseller):
            product_id, stock = MARKET_PREFIX + str(listing["id"]), None
            if listing["database"] == SOURCE:
                source.add(product_id)
                if item := found.get(listing["sku"]):
                    stock = item.available
            elif Path(listing["database"]).is_file():
                with closing(ShopStore(listing["database"])) as store:
                    row = store.product(listing["sku"])
                if row and row["kind"] not in HANDMADE:
                    stock = row["stock"]
            counts[product_id] = stock
        return counts, source

    def products(self, reseller, source=None):
        """What the reseller's bot lists: (product priced at the market price, listing).

        A source product keeps its kind, purchase fields and live price from the source catalog (source: its products,
        else the saved catalog); its market price and minimum follow that price.
        """
        found = self.provider_products()
        if self.source_settings()["key"]:  # without the admin's key the bot cannot buy at the main source
            found = ({product.product_id: product for product in source} | found) if source is not None else self.source_products()
        result, markups = [], self.markups()
        for listing in self.resold(reseller):
            product_id = MARKET_PREFIX + str(listing["id"])
            item = found.get(listing["sku"]) if listing["database"] == SOURCE else None
            listing = dict(listing) | {"name": listing["own_name"] or listing["name"],
                                       "description": listing["own_description"] or listing["description"],
                                       "category": listing["own_category"] or listing["category"]}
            if listing["database"] != SOURCE:
                kind, stock = self.supply(listing)
                product = SupplierProduct(product_id, listing["name"], "slot" if kind == "slot" else "account", str(listing["price"]), "VND",
                                          None if stock == inf else stock, listing["description"])
            elif item and (price := unit_price(item)):
                # the reseller's cost: the admin's price, never under the source's
                price = market_price(listing, price, markups.get(provider_kind(listing["sku"]), 0))
                product = replace(item, product_id=product_id, name=listing["own_name"] or item.name,
                                  description=listing["own_description"] or item.description, amount=str(price))
                listing |= {"price": price, "min_price": price}
            else:
                product = SupplierProduct(product_id, listing["name"], "account", str(listing["price"]), "VND", 0,
                                          listing["description"])
            result.append((product, listing))
        return result

    def deliver(self, reseller, job):
        """Buy a reseller's paid order from the seller.

        Returns the accounts handed over, or None when the order cannot be supplied; the reseller's wallet is then
        refunded. A "manual" or "slot" product returns WAITING until its seller hands it over (hand_over) or cancels it.
        Safe to call again for the same order after a crash or a locked database.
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
                manual = self.supply(listing)[1] == inf
                self.db.execute("""
                    INSERT INTO trades (reseller, code, listing_id, seller, database, sku, name, quantity, cost, state, created,
                        manual, email)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'taking', ?, ?, ?)
                """, (reseller, code, listing["id"], listing["seller"], listing["database"], listing["sku"], listing["name"],
                      quantity, cost, now, manual, slot_email(job)))
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'purchase', ?, ?, ?)",
                                (reseller, reference, -cost, now))
                trade = self.db.execute("SELECT * FROM trades WHERE reseller=? AND code=?", (reseller, code)).fetchone()
            elif trade["state"] != "taking":
                return trade["delivery"]
            if trade["manual"]:
                return WAITING
        delivery = take_accounts(trade, now)
        with self.transaction():
            self.settle(trade, delivery, now)
        return delivery

    def settle(self, trade, delivery, now):
        """Close a 'taking' trade inside a transaction: pay the seller for the delivery, or refund the reseller."""
        reference = f"{trade['reseller']}:{trade['code']}"
        if delivery is None:
            self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'refund', ?, ?, ?)",
                            (trade["reseller"], reference, trade["cost"], now))
        else:
            # Part of the sale is kept for the warranty period unless the operator or this reseller trusts the seller.
            hold = self.hold_settings()
            resale = self.db.execute("SELECT trust FROM resales WHERE listing_id=? AND reseller=?",
                                     (trade["listing_id"], trade["reseller"])).fetchone()
            trusted = trade["seller"] in self.trusted() or bool(resale and resale["trust"])
            held = 0 if trusted else trade["cost"] * hold["percent"] // 100
            if trade["cost"] - held:
                self.db.execute("INSERT INTO ledger (account, kind, reference, delta, created) VALUES (?, 'sale', ?, ?, ?)",
                                (trade["seller"], reference, trade["cost"] - held, now))
            if held:
                # A product that lasts several months pays its hold out a share a month; otherwise all after the hold days.
                months = term_months(trade["name"])
                self.db.execute("INSERT INTO holds (reference, seller, amount, release_at, months) VALUES (?, ?, ?, ?, ?)",
                                (reference, trade["seller"], held, now + (MONTH if months > 1 else hold["days"] * 86400), months))
        self.db.execute("UPDATE trades SET state=?, delivery=? WHERE reseller=? AND code=?",
                        ("failed" if delivery is None else "done", delivery, trade["reseller"], trade["code"]))

    def waiting(self, seller):
        """This seller's "manual" and "slot" orders from resellers, waiting to be handed over by hand, oldest first."""
        return self.db.execute("""
            SELECT * FROM trades WHERE seller=? AND state='taking' AND manual ORDER BY created, rowid
        """, (seller,)).fetchall()

    def new_waiting(self, seller):
        """The waiting orders the seller has not been told about yet, each returned once."""
        with self.transaction():
            rows = [row for row in self.waiting(seller) if not row["told"]]
            self.db.executemany("UPDATE trades SET told=1 WHERE reseller=? AND code=?", [(row["reseller"], row["code"]) for row in rows])
        return rows

    def ordered(self, reseller):
        """{order code: its seller} of this reseller's orders a seller still has to hand over: they can be cancelled."""
        return dict(self.db.execute("SELECT code, seller FROM trades WHERE reseller=? AND state='taking' AND manual", (reseller,)).fetchall())

    def wallet_news(self, account):
        """(ledger rows of money put into or taken from this wallet since the last call, balance now); each row comes
        once, and the first call only remembers where the ledger is."""
        key = "wallet_told:" + account
        with self.transaction():
            told = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            last = self.db.execute("SELECT coalesce(max(id), 0) FROM ledger").fetchone()[0]
            rows = self.db.execute("SELECT * FROM ledger WHERE id>? AND account=? AND kind IN ('deposit','withdrawal') ORDER BY id",
                                   (int(told[0]), account)).fetchall() if told else []
            if told is None or int(told[0]) != last:
                self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                                (key, str(last)))
            return rows, self.balance(account)

    def hand_over(self, seller, reseller, code, delivery):
        """The seller hands a waiting order over (delivery text), or cancels it (None: the reseller is
        refunded). The reseller's bot then finishes its customer's order. False when it no longer waits."""
        with self.transaction():
            trade = self.db.execute("""
                SELECT * FROM trades WHERE seller=? AND reseller=? AND code=? AND state='taking' AND manual
            """, (seller, reseller, code)).fetchone()
            if trade is None:
                return False
            self.settle(trade, delivery, int(time()))
        return True


def slot_email(job):
    """The email a slot order is for, or "" for any other order."""
    return json.loads(job.get("purchase_data") or "{}").get("customer_email", "")


def term_months(name):
    """How many months a product lasts, read from its name ("12 Tháng", "1 năm", "3 months"); 1 when it does not say."""
    match = re.search(r"(?<![\d-])(\d+)\s*(tháng|thang|months?|năm|nam|years?)\b", name or "", re.IGNORECASE)
    if not match:
        return 1
    count = int(match[1]) * (12 if match[2].lower() in ("năm", "nam", "year", "years") else 1)
    return min(max(count, 1), 36)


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
