"""Đơn chuyển khoản SePay, xác nhận theo tài khoản nhận, mã và số tiền."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from secrets import choice, token_hex
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.services.payments.binance import BINANCE_CHANNELS, USDT_UNIT
from app.services.payments.sepay import TOPUP_CODE, SepayError
from app.services.supplier import (
    AWAITING_SUPPLIER_FUNDS, MARKET_PREFIX, OWN_PREFIX, purchase_fields, purchase_parameters, sale_cost, source_ref,
)

# A QR or crypto quote is cancelled after this; later transfers are still matched for review.
QUOTE_SECONDS = 5 * 60
RECONCILE_SECONDS = 3 * 86400
LATE_CHECK_SECONDS = 300
# USDT sent in time can take minutes to arrive; a direct payment arriving later than this only fills the wallet.
DIRECT_SECONDS = 30 * 60
# Paid orders keep retrying the supplier this long before an operator must look at them.
FULFILL_GIVE_UP_SECONDS = 2 * 3600
MAX_TOPUP = 100_000_000
WITHDRAWAL_CODE = re.compile(r"TMSR[0-9A-F]{12}")
PAYOUT_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _./-]{0,79}")
WITHDRAWAL_STATES = {"pending": "Chờ xử lý", "processing": "Đang xử lý",
                     "paid": "Đã chuyển tiền", "rejected": "Đã hoàn vào ví"}
TOPUP_STATES = {"pending": "Chờ chuyển khoản", "credited": "Đã cộng ví",
                "review": "Cần đối soát", "expired": "Đã hết hạn"}
VN_TIME = timezone(timedelta(hours=7))
STATES = {
    "pending": "Chờ chuyển khoản", "paid": "Đã nhận tiền · chờ giao",
    "sending": "Đang giao hàng", "fulfilled": "Đã giao",
    "supplier_pending": "Đơn đang được xử lý",
    AWAITING_SUPPLIER_FUNDS: "Đã nhận tiền · chờ cửa hàng giao",
    "review": "Cần đối soát", "expired": "Đã hết hạn", "refunded": "Đã hoàn ví",
    "manual": "Đã nhận tiền · chờ shop xử lý",
}


# Never 'sending' or 'supplier_pending': a supplier purchase may already be under way.
CANCELLABLE = ("pending", "paid", AWAITING_SUPPLIER_FUNDS, "review", "manual")
CANCELLABLE_SQL = ",".join(f"'{state}'" for state in CANCELLABLE)


class SupplierFundsUnavailable(Exception):
    pass


def promotions(offer):
    """The shop's quantity promotions of a product: {"kind": "bonus"|"percent"|"price", "min": units, ...}."""
    try:
        tiers = json.loads(offer["promotions"] or "[]") if offer else []
    except (KeyError, IndexError, ValueError):
        return []
    return tiers if isinstance(tiers, list) else []


def best_tier(tiers, kind, quantity):
    """Of one kind of promotion only the tier with the highest minimum the quantity reaches applies."""
    eligible = [tier for tier in tiers if tier.get("kind") == kind and tier.get("min", 0) <= quantity]
    return max(eligible, key=lambda tier: tier["min"], default=None)


def discounted(tiers, quantity, total, tier_total):
    """The lowest of the price, its percent discount and its price per unit tier; tier_total prices a price tier."""
    if tier := best_tier(tiers, "percent", quantity):
        total = min(total, -(-total * (100 - tier["percent"]) // 100))
    if tier := best_tier(tiers, "price", quantity):
        total = min(total, tier_total(tier))
    return total


def margin_price(margin, cost, minimum):
    """The bot price of a market product sold at a margin over its market price: "percent:<hundredths of a percent>" or
    "amount:<VND>". Rounded up to 1 đ, never under the seller's minimum."""
    kind, value = margin.split(":")
    return max(minimum, cost + (-(-cost * int(value) // 10_000) if kind == "percent" else int(value)))


def shop_price(product, offer, quantity=None, ctv=False):
    """What the bot charges: the shop's price per unit when it set one (its CTV price for a CTV), else the source price,
    lowered by the shop's quantity promotions."""
    price = sale_cost(product, quantity=quantity)
    if price is None:
        return None
    count = quantity or product.purchase_requirements.get("quantityFixed", 1)
    unit = offer and (ctv and offer["ctv_price"] or offer["sale_price"])
    total = discounted(promotions(offer), count, unit * count if unit else price, lambda tier: tier["price"] * count)
    # a price that follows the market stays on sale when the seller raises it, but a CTV price and promotions do not move
    return max(total, price) if offer and offer["margin"] else total


def usdt_cents(amount, rate):
    """A VND amount in USDT cents at the shop's rate, rounded up so the shop never sells below its VND price."""
    return -(-amount * 100 // rate) if amount is not None and rate > 0 else None


def source_cost(product, quantity=None):
    """What handing the order over costs the shop: the source price, or nothing for its own stock."""
    cost = sale_cost(product, quantity=quantity)
    return 0 if cost is not None and product.product_id.startswith(OWN_PREFIX) else cost


WALLET_LEDGER = """
    CREATE TABLE IF NOT EXISTS wallet_ledger (
        id INTEGER PRIMARY KEY,
        buyer INTEGER NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('topup','purchase','refund','withdrawal','withdrawal_return','bonus')),
        reference TEXT NOT NULL,
        delta INTEGER NOT NULL CHECK(delta <> 0),
        created INTEGER NOT NULL,
        UNIQUE(kind, reference)
    );
"""


class BankOrders:
    def __init__(self, store, currency="vnd", rate=0):
        """currency is what this bot sells in: "vnd", or "usdt" (in cents, bought at `rate` VND per USDT)."""
        self.db = store.db
        self.transaction = store.transaction
        self.currency = currency
        self.rate = rate
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS bank_offers (
                product_id TEXT PRIMARY KEY,
                price INTEGER NOT NULL CHECK(price >= 0),
                stock_limit INTEGER CHECK(stock_limit >= 0)
            );
            CREATE TABLE IF NOT EXISTS bank_orders (
                code TEXT PRIMARY KEY,
                buyer INTEGER NOT NULL,
                product_id TEXT NOT NULL,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL,
                cost INTEGER NOT NULL,
                created INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                checked_after INTEGER NOT NULL DEFAULT 0,
                transaction_id TEXT UNIQUE,
                paid_at INTEGER,
                confirmed_at INTEGER,
                attempts INTEGER NOT NULL DEFAULT 0,
                delivery TEXT,
                provider_code TEXT,
                notified INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS bank_orders_buyer ON bank_orders(buyer, created);
            CREATE INDEX IF NOT EXISTS bank_orders_work ON bank_orders(state, checked_after);
            CREATE TABLE IF NOT EXISTS wallet_topups (
                code TEXT PRIMARY KEY,
                buyer INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                created INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                checked_after INTEGER NOT NULL DEFAULT 0,
                transaction_id TEXT UNIQUE,
                received_amount INTEGER,
                notified INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS wallet_topups_work ON wallet_topups(state, checked_after);
            CREATE INDEX IF NOT EXISTS wallet_topups_buyer ON wallet_topups(buyer, created);
            CREATE TABLE IF NOT EXISTS wallet_withdrawals (
                code TEXT PRIMARY KEY,
                buyer INTEGER NOT NULL,
                request_message INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                bank TEXT NOT NULL,
                account TEXT NOT NULL,
                holder TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','processing','paid','rejected')),
                created INTEGER NOT NULL,
                updated INTEGER NOT NULL,
                payout_reference TEXT UNIQUE COLLATE NOCASE,
                notice_after INTEGER NOT NULL DEFAULT 0,
                notified INTEGER NOT NULL DEFAULT 0,
                UNIQUE(buyer, request_message)
            );
            CREATE INDEX IF NOT EXISTS wallet_withdrawals_buyer ON wallet_withdrawals(buyer, created);
            CREATE TABLE IF NOT EXISTS api_orders (
                buyer INTEGER NOT NULL,
                currency TEXT NOT NULL,
                reference TEXT NOT NULL,
                request TEXT NOT NULL,
                order_code TEXT NOT NULL UNIQUE REFERENCES bank_orders(code),
                PRIMARY KEY(buyer, currency, reference)
            );
        """ + WALLET_LEDGER)
        with self.transaction():
            ledger_sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name='wallet_ledger'").fetchone()[0]
            if "'bonus'" not in ledger_sql:
                self.db.execute("ALTER TABLE wallet_ledger RENAME TO wallet_ledger_legacy")
                self.db.execute(WALLET_LEDGER)
                self.db.execute("INSERT INTO wallet_ledger SELECT * FROM wallet_ledger_legacy")
                self.db.execute("DROP TABLE wallet_ledger_legacy")
            self.db.execute("CREATE INDEX IF NOT EXISTS wallet_ledger_buyer ON wallet_ledger(buyer, id)")
            # A Global bot keeps its customers' wallets in USDT cents, beside the VND wallets of the same shop.
            if "currency" not in {row["name"] for row in self.db.execute("PRAGMA table_info(wallet_ledger)")}:
                self.db.execute("ALTER TABLE wallet_ledger ADD COLUMN currency TEXT NOT NULL DEFAULT 'vnd'")
            topup_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(wallet_topups)")}
            for column, definition in (("channel", "TEXT NOT NULL DEFAULT 'sepay'"), ("crypto_units", "INTEGER"),
                                       ("receiver", "TEXT"), ("vnd_per_usdt", "INTEGER"),
                                       ("currency", "TEXT NOT NULL DEFAULT 'vnd'"), ("reference", "TEXT"),
                                       ("purchase", "TEXT")):  # JSON of the order this top-up pays for
                if column not in topup_columns:
                    self.db.execute(f"ALTER TABLE wallet_topups ADD COLUMN {column} {definition}")
            self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS wallet_topups_crypto_quote
                                ON wallet_topups(channel,receiver,crypto_units) WHERE crypto_units IS NOT NULL""")
            order_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(bank_orders)")}
            if "quantity" not in order_columns:
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")
            if "purchase_data" not in order_columns:
                self.db.execute("""ALTER TABLE bank_orders ADD COLUMN purchase_data TEXT NOT NULL DEFAULT '{"quantity":1}'""")
            if "cancel_requested" not in order_columns:
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0")
            if "currency" not in order_columns:
                # amount stays in VND for the shop's books; charged is what the buyer paid in the order's currency.
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'vnd'")
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN charged INTEGER")
            offer_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(bank_offers)")}
            if "featured" not in offer_columns:
                # 0 is not featured; otherwise the time it was featured, which orders the featured list.
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN featured INTEGER NOT NULL DEFAULT 0")
            if "sale_price" not in offer_columns:
                # NULL sells at the source price; 'price' only ever recorded the source price when saved.
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN sale_price INTEGER CHECK(sale_price > 0)")
            if "ctv_price" not in offer_columns:
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN ctv_price INTEGER CHECK(ctv_price > 0)")
            if "usdt_price" not in offer_columns:
                # USDT cents per unit on the Global bot; NULL converts the VND price at the shop's rate.
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN usdt_price INTEGER CHECK(usdt_price > 0)")
            if "promotions" not in offer_columns:
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN promotions TEXT")  # JSON, see promotions()
            if "margin" not in offer_columns:
                # sale_price follows the market price at this margin, see margin_price(); NULL: the shop's fixed price
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN margin TEXT")
            if "delivered_at" not in order_columns:
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN delivered_at INTEGER")  # when it became fulfilled
            if "received_amount" not in order_columns:
                self.db.execute("ALTER TABLE bank_orders ADD COLUMN received_amount INTEGER")
                self.db.execute("""
                    UPDATE bank_orders SET received_amount=amount
                    WHERE transaction_id IS NOT NULL AND state IN
                        ('paid','sending','fulfilled','supplier_pending','awaiting_supplier_funds','refunded')
                """)
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(bank_checkouts)")}
            legacy = bool(columns) and "product_ref" not in columns
            if legacy:
                self.db.execute("ALTER TABLE bank_checkouts RENAME TO bank_checkouts_legacy")
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS bank_checkouts (
                    buyer INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    product_ref TEXT NOT NULL,
                    order_code TEXT NOT NULL REFERENCES bank_orders(code),
                    PRIMARY KEY(buyer, message_id, product_ref)
                )
            """)
            if legacy:
                rows = self.db.execute("""
                    SELECT c.buyer, c.message_id, c.order_code, o.product_id
                    FROM bank_checkouts_legacy AS c JOIN bank_orders AS o ON o.code=c.order_code
                """).fetchall()
                self.db.executemany("INSERT INTO bank_checkouts VALUES (?, ?, ?, ?)", (
                    (row["buyer"], row["message_id"], source_ref(row["product_id"]), row["order_code"]) for row in rows
                ))
                self.db.execute("DROP TABLE bank_checkouts_legacy")

    def offer(self, product_id, buyer=None):
        """The shop's terms for a product; for a buyer the shop took off its promotions, without them."""
        offer = self.db.execute("SELECT * FROM bank_offers WHERE product_id=?", (product_id,)).fetchone()
        if offer is not None and buyer is not None and self.db.execute(
                "SELECT 1 FROM bot_customers WHERE user_id=? AND NOT promo", (buyer,)).fetchone():
            return dict(zip(offer.keys(), offer)) | {"promotions": None}
        return offer

    def offers(self):
        return {row["product_id"]: row for row in self.db.execute("SELECT * FROM bank_offers")}

    def follow_market(self, resold):
        """Move the prices sold at a margin with the market's; resold: Market.products(). Returns whether one moved."""
        margins = {row["product_id"]: row for row in self.db.execute(
            "SELECT product_id, sale_price, margin FROM bank_offers WHERE margin IS NOT NULL")}
        moved = [(price, product.product_id, offer["margin"]) for product, listing in resold
                 if (offer := margins.get(product.product_id))
                 and (price := margin_price(offer["margin"], listing["price"], listing["min_price"])) != offer["sale_price"]]
        if moved:
            with self.db:
                self.db.executemany("UPDATE bank_offers SET sale_price=? WHERE product_id=? AND margin=?", moved)
        return bool(moved)

    def save_offer(self, product_id, price, stock_limit, featured=None, sale_price=None, ctv_price="keep", usdt_price="keep",
                   margin="keep"):
        """ctv_price, usdt_price (USDT cents) and margin stay as stored unless given (None clears them)."""
        now = int(time())
        keep, keep_usdt, keep_margin = ctv_price == "keep", usdt_price == "keep", margin == "keep"
        with self.db:
            self.db.execute("""
                INSERT INTO bank_offers(product_id, price, stock_limit, featured, sale_price, ctv_price, usdt_price, margin)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET price=excluded.price, stock_limit=excluded.stock_limit,
                    sale_price=excluded.sale_price,
                    ctv_price=CASE WHEN ? THEN bank_offers.ctv_price ELSE excluded.ctv_price END,
                    usdt_price=CASE WHEN ? THEN bank_offers.usdt_price ELSE excluded.usdt_price END,
                    margin=CASE WHEN ? THEN bank_offers.margin ELSE excluded.margin END,
                    featured=CASE WHEN ? IS NULL THEN bank_offers.featured WHEN ? = 0 THEN 0
                                  WHEN bank_offers.featured > 0 THEN bank_offers.featured ELSE ? END
            """, (product_id, price, stock_limit, now if featured else 0, sale_price, None if keep else ctv_price,
                  None if keep_usdt else usdt_price, None if keep_margin else margin, keep, keep_usdt, keep_margin,
                  featured, int(bool(featured)), now))

    def save_promotions(self, product_id, price, tiers):
        """Replace a product's quantity promotions; price records the source price when the product has no offer yet."""
        with self.db:
            self.db.execute("""
                INSERT INTO bank_offers(product_id, price, promotions) VALUES (?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET promotions=excluded.promotions
            """, (product_id, price, json.dumps(tiers, separators=(",", ":")) if tiers else None))

    def bonus(self, product, quantity, offer):
        """Extra units a bonus promotion gives for a quantity, as many as the stock still covers."""
        quantity = quantity or product.purchase_requirements.get("quantityFixed", 1)
        tier = best_tier(promotions(offer), "bonus", quantity)
        if not tier or "customer_accounts" in purchase_fields(product):
            return 0
        extra = min(tier["bonus"], self.remaining(product, offer) - quantity)
        cost = sale_cost(product, quantity=quantity + extra) if extra > 0 else None
        if cost is None or offer["margin"] and shop_price(product, offer, quantity, ctv=True) < cost:
            return 0  # the market price rose since: free units would be given at a loss
        return extra

    def is_ctv(self, buyer):
        row = self.db.execute("SELECT ctv FROM bot_customers WHERE user_id=?", (buyer,)).fetchone()
        return bool(row and row[0])

    def price(self, product, quantity=None, buyer=None):
        """What this bot charges, in its currency."""
        offer = self.offer(product.product_id, buyer)
        ctv = buyer is not None and self.is_ctv(buyer)
        amount = shop_price(product, offer, quantity, ctv)
        if self.currency == "vnd" or amount is None:
            return amount
        if self.rate <= 0:
            return None  # without a rate the shop's books could not count the sale
        if offer and offer["usdt_price"] and not (ctv and offer["ctv_price"]):
            count = quantity or product.purchase_requirements.get("quantityFixed", 1)
            return discounted(promotions(offer), count, offer["usdt_price"] * count,
                              lambda tier: tier["usdt"] * count if tier.get("usdt") else usdt_cents(tier["price"] * count, self.rate))
        return usdt_cents(amount, self.rate)

    def in_vnd(self, amount):
        """An amount of this bot's currency in VND, for the shop's books."""
        return amount if self.currency == "vnd" else amount * self.rate // 100

    def refer(self, buyer, referrer):
        """Remember who invited a customer who has not ordered yet; only the first inviter counts."""
        with self.db:
            return self.db.execute("""
                UPDATE bot_customers SET referrer=?, referred=? WHERE user_id=? AND referrer IS NULL AND user_id<>?
                AND EXISTS (SELECT 1 FROM bot_customers WHERE user_id=?)
                AND NOT EXISTS (SELECT 1 FROM bank_orders WHERE buyer=?)
            """, (referrer, int(time()), buyer, referrer, referrer, buyer)).rowcount == 1

    def reward_referrals(self, percent, amount=0):
        """Credit inviters a fixed amount (VND) or a share of each invited customer's first delivered order, once;
        returns what was paid."""
        if not percent and not amount:
            return []
        now = int(time())
        paid = []
        with self.transaction():
            rows = self.db.execute("""
                SELECT c.user_id AS buyer, c.referrer, o.code, o.amount FROM bot_customers AS c
                JOIN bank_orders AS o ON o.code=(SELECT code FROM bank_orders WHERE buyer=c.user_id AND state='fulfilled'
                                                 ORDER BY created LIMIT 1)
                WHERE c.referrer IS NOT NULL AND o.created>=c.referred
                AND NOT EXISTS (SELECT 1 FROM wallet_ledger WHERE kind='bonus' AND reference='REF-'||c.user_id)
            """).fetchall()
            for row in rows:
                reward = amount or row["amount"] * percent // 100
                if reward > 0:
                    self.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'bonus',?,?,?)",
                                    (row["referrer"], f"REF-{row['buyer']}", reward, now))
                    paid.append((row["referrer"], row["buyer"], reward))
        return paid

    def topup_bonus(self, credit, now, worth=None):
        """Promotion on wallet top-ups: percent of the credit for top-ups worth at least the minimum (VND), until the end date."""
        values = dict(self.db.execute("SELECT key, value FROM shop_settings WHERE key GLOB 'topup_bonus_*'").fetchall())
        percent, minimum, until = (int(values.get(key) or 0) for key in ("topup_bonus_percent", "topup_bonus_min", "topup_bonus_until"))
        if percent and (credit if worth is None else worth) >= minimum and (not until or now <= until):
            return credit * percent // 100
        return 0

    def source_codes(self):
        """The source orders that already belong to an order of this shop."""
        return {row[0] for row in self.db.execute("SELECT provider_code FROM bank_orders WHERE provider_code IS NOT NULL")}

    def hold_for_shop(self, job):
        """A paid slot order waits for the shop to hand it over by hand."""
        with self.db:
            return self.db.execute("""
                UPDATE bank_orders SET state='manual', checked_after=0 WHERE code=? AND state='sending' AND attempts=?
            """, (job["code"], job["attempts"])).rowcount == 1

    def complete_manual(self, code, delivery):
        """The shop hands over a slot order, or a review one (e.g. the source delivered its accounts outside the API)."""
        with self.db:
            return self.db.execute("""
                UPDATE bank_orders SET state='fulfilled', delivery=?, notified=0, checked_after=0, delivered_at=?
                WHERE code=? AND state IN ('manual','review')
            """, (delivery, int(time()), code)).rowcount == 1

    def featured(self):
        return [row[0] for row in self.db.execute(
            "SELECT product_id FROM bank_offers WHERE featured>0 ORDER BY featured, product_id")]

    def request_cancel(self, code):
        with self.db:
            return self.db.execute(f"""
                UPDATE bank_orders SET cancel_requested=1 WHERE code=? AND state IN ({CANCELLABLE_SQL})
            """, (code,)).rowcount == 1

    def apply_cancellations(self):
        """Cancel what the shop asked to cancel; only called while no supplier job is in flight."""
        now = int(time())
        with self.transaction():
            rows = self.db.execute(f"""
                SELECT o.code, o.buyer, o.state, coalesce(-l.delta, o.received_amount) AS paid,
                    coalesce(l.currency, 'vnd') AS currency FROM bank_orders AS o
                LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code
                WHERE o.cancel_requested=1 AND o.state IN ({CANCELLABLE_SQL})
            """).fetchall()
            for row in rows:
                if row["paid"]:
                    self.db.execute("""
                        UPDATE bank_orders SET state='refunded', notified=0, checked_after=0 WHERE code=?
                    """, (row["code"],))
                    self.db.execute("""
                        INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (?,'refund',?,?,?,?)
                    """, (row["buyer"], row["code"], row["paid"], now, row["currency"]))
                else:
                    # Unpaid: expire it, so a transfer that still arrives is refunded to the wallet.
                    self.db.execute("UPDATE bank_orders SET state='expired', checked_after=? WHERE code=?",
                                    (now + LATE_CHECK_SECONDS, row["code"]))
            self.db.execute("UPDATE bank_orders SET cancel_requested=0 WHERE cancel_requested=1")
        return len(rows)

    def refund_warranty(self, code, reply):
        """Close an open warranty request by refunding what its delivered order cost to the buyer's wallet.

        Returns the amount refunded, or None when the request is closed, the order was not delivered or was refunded.
        """
        now = int(time())
        with self.transaction():
            row = self.db.execute("""
                SELECT o.code, o.buyer, coalesce(-l.delta, o.received_amount) AS paid, coalesce(l.currency, 'vnd') AS currency
                FROM warranty_requests AS w
                JOIN bank_orders AS o ON o.code=w.order_code
                LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code
                WHERE w.code=? AND w.state='open' AND o.state='fulfilled'
                AND NOT EXISTS (SELECT 1 FROM wallet_ledger WHERE kind='refund' AND reference=o.code)
            """, (code,)).fetchone()
            if row is None or not row["paid"]:
                return None
            # notified stays as it is: the warranty reply tells the buyer, not a second order notice
            self.db.execute("UPDATE bank_orders SET state='refunded' WHERE code=?", (row["code"],))
            self.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (?,'refund',?,?,?,?)",
                            (row["buyer"], row["code"], row["paid"], now, row["currency"]))
            self.db.execute("""
                UPDATE warranty_requests SET state='resolved', outcome='refunded', reply=?, resolved=?, notified=0 WHERE code=?
            """, (reply, now, code))
        return row["paid"]

    def replace_warranty(self, code, reply, accounts=""):
        """Close an open warranty request with a new account: the one given, or the next free one of the shop's own stock.

        Returns the account handed over, or None when the request is closed or the stock has none to spare.
        """
        now = int(time())
        with self.transaction():
            order = self.db.execute("""
                SELECT o.* FROM warranty_requests AS w JOIN bank_orders AS o ON o.code=w.order_code
                WHERE w.code=? AND w.state='open'
            """, (code,)).fetchone()
            if order is None:
                return None
            if not accounts:
                if not order["product_id"].startswith(OWN_PREFIX):
                    return None
                sku = order["product_id"].removeprefix(OWN_PREFIX)
                # paid orders still waiting for delivery hold their accounts
                held = self.reserved(order["product_id"], ("paid", "sending"))
                free = self.db.execute("""
                    SELECT i.id, i.content FROM inventory AS i LEFT JOIN orders AS o ON o.item_id=i.id
                    WHERE i.sku=? AND o.id IS NULL ORDER BY i.id LIMIT ?
                """, (sku, held + 1)).fetchall()
                if len(free) <= held:
                    return None
                self.db.execute("""
                    INSERT INTO orders (id, buyer, sku, name, price, created, item_id) VALUES (?, ?, ?, ?, 0, ?, ?)
                """, (f"{code}-1", order["buyer"], sku, order["title"], now, free[0]["id"]))
                accounts = free[0]["content"]
            self.db.execute("UPDATE bank_orders SET delivery=? WHERE code=?",
                            (f"{order['delivery'] or ''}\n\nCấp bù {code}:\n{accounts}".strip(), order["code"]))
            self.db.execute("""
                UPDATE warranty_requests SET state='resolved', outcome='replaced', reply=?, resolved=?, notified=0 WHERE code=?
            """, (f"{reply}\n\n{accounts}".strip(), now, code))
        return accounts

    def reserved(self, product_id, states):
        marks = ",".join("?" * len(states))
        return self.db.execute(f"""
            SELECT coalesce(sum(quantity), 0) FROM bank_orders WHERE product_id=?
            AND (state IN ({marks}) OR (state='pending' AND created>?))
        """, (product_id, *states, int(time()) - QUOTE_SECONDS)).fetchone()[0]

    def remaining(self, product, offer):
        count = product.stock
        if product.product_id.startswith((OWN_PREFIX, MARKET_PREFIX)):
            # Own and market accounts leave the inventory only on delivery, so paid orders still hold theirs.
            count = max(0, count - self.reserved(product.product_id, ("paid", "sending")))
        if offer and offer["stock_limit"] is not None:
            reserved = self.reserved(product.product_id, ("paid", "sending", "supplier_pending",
                                                          AWAITING_SUPPLIER_FUNDS, "fulfilled", "review"))
            count = min(count, max(0, offer["stock_limit"] - reserved))
        return count

    def require_supplier_funds(self, balances, cost, now):
        """balances: the VND that pays for the order, or a list of (VND, the product ids it pays for, None for all) when
        several must each cover it: an open order holds money only where it will be bought."""
        if balances is None:
            return
        held = self.db.execute("""
            SELECT product_id, cost FROM bank_orders
            WHERE state IN ('paid','sending','awaiting_supplier_funds')
               OR (state='pending' AND created>?)
               OR (state='review' AND attempts>0 AND transaction_id IS NOT NULL AND provider_code IS NULL)
        """, (now - QUOTE_SECONDS,)).fetchall()
        for balance, products in balances if isinstance(balances, list) else [(balances, None)]:
            if balance - sum(row["cost"] or 0 for row in held if products is None or row["product_id"] in products) < cost:
                raise SupplierFundsUnavailable

    def create(self, buyer, product, *, expected_price=None, checkout_message=None, inputs=None, quantity=None,
               supplier_balance=None):
        now = int(time())
        cost = source_cost(product, quantity=quantity)
        params = purchase_parameters(product, inputs or {}, quantity=quantity)
        reference = source_ref(product.product_id)
        with self.transaction():
            chosen = self.order_for_checkout(buyer, checkout_message, reference)
            if chosen:
                return chosen
            offer = self.offer(product.product_id, buyer)
            amount = shop_price(product, offer, quantity, self.is_ctv(buyer))
            if params is None or amount is None or (expected_price is not None and amount != expected_price):
                return None
            if extra := self.bonus(product, quantity, offer):
                params["quantity"] += extra
                cost = source_cost(product, quantity=params["quantity"])
            details = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            existing = self.db.execute("""
                SELECT * FROM bank_orders WHERE buyer=? AND product_id=? AND state='pending' AND created>?
                AND amount=? AND purchase_data=?
                ORDER BY created DESC LIMIT 1
            """, (buyer, product.product_id, now - QUOTE_SECONDS, amount, details)).fetchone()
            if existing:
                self.link_checkout(buyer, checkout_message, reference, existing["code"])
                return existing
            if self.remaining(product, offer) < params["quantity"]:
                return None
            pending = self.db.execute("""
                SELECT count(*) FROM bank_orders WHERE buyer=? AND state='pending' AND created>?
            """, (buyer, now - QUOTE_SECONDS)).fetchone()[0]
            if pending >= 5:
                return None
            if cost:
                self.require_supplier_funds(supplier_balance, cost, now)
            code = "TMS" + token_hex(6).upper()
            self.db.execute("""
                INSERT INTO bank_orders (code, buyer, product_id, title, amount, cost, created, quantity, purchase_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (code, buyer, product.product_id, product.name, amount, cost, now, params["quantity"], details))
            self.link_checkout(buyer, checkout_message, reference, code)
            return self.get(code, buyer)

    def get(self, code, buyer):
        return self.db.execute("SELECT * FROM bank_orders WHERE code=? AND buyer=?", (code, buyer)).fetchone()

    def history(self, buyer=None):
        if buyer is None:
            return self.db.execute("""
                SELECT o.*, EXISTS(SELECT 1 FROM wallet_ledger AS l WHERE l.kind='purchase' AND l.reference=o.code)
                AS from_wallet FROM bank_orders AS o ORDER BY o.created DESC LIMIT 60
            """).fetchall()
        return self.db.execute("""
            SELECT * FROM bank_orders WHERE buyer=? ORDER BY created DESC LIMIT 12
        """, (buyer,)).fetchall()

    def delivered(self, buyer):
        return self.db.execute("SELECT * FROM bank_orders WHERE buyer=? AND state='fulfilled' ORDER BY created DESC, rowid DESC",
                               (buyer,)).fetchall()

    def spent(self, buyer):
        """What the buyer paid for orders not refunded, in this bot's currency."""
        return self.db.execute(f"""
            SELECT coalesce(sum(coalesce(charged, amount)), 0) FROM bank_orders WHERE buyer=? AND currency=?
            AND state IN ('paid','sending','fulfilled','supplier_pending','{AWAITING_SUPPLIER_FUNDS}','manual')
        """, (buyer, self.currency)).fetchone()[0]

    def sold(self, product_id):
        """How many units of a product this shop has sold."""
        return self.db.execute(f"""
            SELECT coalesce(sum(quantity), 0) FROM bank_orders WHERE product_id=?
            AND state IN ('paid','sending','fulfilled','supplier_pending','{AWAITING_SUPPLIER_FUNDS}','manual')
        """, (product_id,)).fetchone()[0]

    def activity(self, buyer, limit=-1):
        """The buyer's orders and credited top-ups, newest first; a top-up has no title. Amounts are in their currency."""
        return self.db.execute("""
            SELECT code, title, quantity, coalesce(charged, amount) AS paid, currency, state, created, delivery
            FROM bank_orders WHERE buyer=? AND state<>'expired'
            UNION ALL
            SELECT code, NULL, 1, CASE WHEN currency='usdt' THEN crypto_units * 100 / ? WHEN channel='sepay'
                   THEN coalesce(received_amount, amount) ELSE amount END, currency, state, created, NULL
            FROM wallet_topups WHERE buyer=? AND state='credited'
            ORDER BY created DESC LIMIT ?
        """, (buyer, USDT_UNIT, buyer, limit)).fetchall()

    def balance(self, buyer):
        return self.db.execute("SELECT coalesce(sum(delta),0) FROM wallet_ledger WHERE buyer=? AND currency=?",
                               (buyer, self.currency)).fetchone()[0]

    def wallet_history(self, buyer):
        return self.db.execute("""
            SELECT kind, reference, delta FROM wallet_ledger WHERE buyer=? AND currency=? ORDER BY id DESC LIMIT 8
        """, (buyer, self.currency)).fetchall()

    def withdrawal(self, code, buyer):
        return self.db.execute("SELECT * FROM wallet_withdrawals WHERE code=? AND buyer=?", (code, buyer)).fetchone()

    def resolve_withdrawal(self, code, state, reference="", *, not_sent=False):
        if state not in {"processing", "paid", "rejected"}:
            raise ValueError("Thao tác không hợp lệ.")
        if state == "paid" and not PAYOUT_REFERENCE.fullmatch(reference):
            raise ValueError("Nhập mã giao dịch ngân hàng hợp lệ.")
        now = int(time())
        with self.transaction():
            row = self.db.execute("SELECT * FROM wallet_withdrawals WHERE code=?", (code,)).fetchone()
            expected = {"processing": "pending", "paid": "processing",
                        "rejected": "processing" if not_sent else "pending"}
            if not row or row["state"] != expected[state]:
                return False
            if state == "paid" and self.db.execute(
                "SELECT 1 FROM wallet_withdrawals WHERE payout_reference=?", (reference,)
            ).fetchone():
                raise ValueError("Mã giao dịch ngân hàng đã dùng cho yêu cầu khác.")
            self.db.execute("""
                UPDATE wallet_withdrawals SET state=?, updated=?, payout_reference=?, notified=0, notice_after=0
                WHERE code=?
            """, (state, now, reference if state == "paid" else None, code))
            if state == "rejected":
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'withdrawal_return',?,?,?)
                """, (row["buyer"], code, row["amount"], now))
            return True

    def topups(self, buyer=None):
        if buyer is None:
            return self.db.execute("SELECT * FROM wallet_topups ORDER BY created DESC, rowid DESC LIMIT 60").fetchall()
        return self.db.execute("""
            SELECT * FROM wallet_topups WHERE buyer=? ORDER BY created DESC, rowid DESC LIMIT 5
        """, (buyer,)).fetchall()

    def topup(self, code, buyer):
        return self.db.execute("SELECT * FROM wallet_topups WHERE code=? AND buyer=?", (code,buyer)).fetchone()

    def pending_topups(self, buyer, now):
        return self.db.execute("""
            SELECT * FROM wallet_topups WHERE buyer=? AND state='pending' AND created>?
            ORDER BY created DESC, rowid DESC
        """, (buyer, now - QUOTE_SECONDS)).fetchall()

    def create_topup(self, buyer, amount):
        if type(amount) is not int or not 1 <= amount <= MAX_TOPUP:
            raise ValueError("Số tiền nạp không hợp lệ.")
        now = int(time())
        with self.transaction():
            pending = self.pending_topups(buyer, now)
            for row in pending:
                if row["channel"] == "sepay" and row["amount"] == amount:
                    return row
            if len(pending) >= 5:
                return None
            code = "TMSW" + token_hex(6).upper()
            self.db.execute("INSERT INTO wallet_topups (code,buyer,amount,created) VALUES (?,?,?,?)",
                            (code,buyer,amount,now))
            return self.topup(code,buyer)

    def set_topup_reference(self, code, buyer, reference):
        """The Binance order ID or TxID a buyer gives for their crypto top-up: the next check looks for it at once."""
        with self.transaction():
            return self.db.execute("""
                UPDATE wallet_topups SET reference=?, checked_after=0
                WHERE code=? AND buyer=? AND state IN ('pending','expired') AND channel<>'sepay'
            """, (reference, code, buyer)).rowcount

    def create_crypto_topup(self, buyer, requested_units, channel, receiver, rate, purchase=None):
        cent = USDT_UNIT // 100
        if (channel not in BINANCE_CHANNELS or not receiver or type(rate) is not int or rate < 1
                or type(requested_units) is not int or requested_units < cent or requested_units % cent):
            raise ValueError("Yêu cầu nạp USDT không hợp lệ.")
        upper = min(requested_units + cent, ((MAX_TOPUP + 1) * USDT_UNIT - 1) // rate + 1)
        if upper <= requested_units + 1:
            return None
        now = int(time())
        with self.transaction():
            pending = self.pending_topups(buyer, now)
            for row in pending:
                if (row["channel"] == channel and row["receiver"] == receiver and row["vnd_per_usdt"] == rate
                        and requested_units < row["crypto_units"] < upper and row["purchase"] == purchase):
                    return row
            if len(pending) >= 5:
                return None
            used = {row[0] for row in self.db.execute("""
                SELECT crypto_units FROM wallet_topups WHERE channel=? AND receiver=? AND crypto_units>? AND crypto_units<?
            """, (channel, receiver, requested_units, upper))}
            amounts = [units for units in range(requested_units + 1, upper) if units not in used]
            if not amounts:
                return None
            units = choice(amounts)
            amount = units * rate // USDT_UNIT
            if amount < 1:
                return None
            code = "TMSW" + token_hex(6).upper()
            self.db.execute("""
                INSERT INTO wallet_topups (code,buyer,amount,created,channel,crypto_units,receiver,vnd_per_usdt,currency,purchase)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (code, buyer, amount, now, channel, units, receiver, rate, self.currency, purchase))
            return self.topup(code, buyer)

    def order_for_checkout(self, buyer, checkout_message, reference):
        if checkout_message is None:
            return None
        return self.db.execute("""
            SELECT o.* FROM bank_checkouts AS c JOIN bank_orders AS o ON o.code=c.order_code
            WHERE c.buyer=? AND c.message_id=? AND c.product_ref=?
        """, (buyer, checkout_message, reference)).fetchone()

    def link_checkout(self, buyer, checkout_message, reference, code):
        if checkout_message is not None:
            self.db.execute("INSERT INTO bank_checkouts(buyer,message_id,product_ref,order_code) VALUES (?,?,?,?)",
                            (buyer, checkout_message, reference, code))

    def create_wallet_order(self, buyer, product, price, checkout_message, *, inputs=None, quantity=None,
                            supplier_balance=None, api_request=None):
        """api_request: the (reference, request) of a purchase through the partner API, which buys once per reference."""
        with self.transaction():
            if api_request and (known := self.api_order(buyer, *api_request)):
                return known
            status, order = self.add_wallet_order(buyer, product, price, checkout_message, inputs, quantity, supplier_balance)
            if api_request and status == "created":
                self.db.execute("INSERT INTO api_orders(buyer,currency,reference,request,order_code) VALUES (?,?,?,?,?)",
                                (buyer, self.currency, *api_request, order["code"]))
            return status, order

    def api_order(self, buyer, reference, request):
        """("existing", order) for a reference this customer already bought with, ("conflict", order) when it was for
        something else, else None."""
        row = self.db.execute("SELECT * FROM api_orders WHERE buyer=? AND currency=? AND reference=?",
                              (buyer, self.currency, reference)).fetchone()
        return row and ("existing" if row["request"] == request else "conflict", self.get(row["order_code"], buyer))

    def create_slot_orders(self, buyer, product, price, checkout_message, emails, supplier_balance=None):
        """One order per email at `price` each, all of them or none. Returns (status, orders)."""
        with self.transaction():
            existing = self.order_for_checkout(buyer, checkout_message, source_ref(product.product_id))
            if existing:
                return "existing", [existing]
            self.db.execute("SAVEPOINT slots")
            orders = []
            for email in emails:
                status, order = self.add_wallet_order(buyer, product, price, None if orders else checkout_message,
                                                      {"customer_email": email}, 1, supplier_balance)
                if status != "created":
                    self.db.execute("ROLLBACK TO slots")
                    return status, []
                orders.append(order)
            return "created", orders

    def can_order(self, buyer, product, price, inputs, quantity, orders, supplier_balance):
        """Whether this many orders could be made now for a buyer who pays from outside the wallet. Nothing is held."""
        # shortcut: two buyers can be quoted the last unit, the later one's money stays in the wallet;
        # count these quotes in reserved() if that happens often.
        with self.transaction():
            return self.add_wallet_order(buyer, product, price, None, inputs, quantity, supplier_balance, only_check=orders)[0] == "ready"

    def add_wallet_order(self, buyer, product, price, checkout_message, inputs, quantity, supplier_balance, only_check=0):
        """create_wallet_order inside the caller's transaction; only_check: see can_order."""
        now = int(time())
        if product.product_id.startswith(OWN_PREFIX) and product.available is not None:
            # counted anew: the web sells through the partner API while the bot delivers other orders
            product = replace(product, available=self.db.execute("""
                SELECT count(*) FROM inventory AS i LEFT JOIN orders AS o ON o.item_id=i.id WHERE i.sku=? AND o.id IS NULL
            """, (product.product_id.removeprefix(OWN_PREFIX),)).fetchone()[0])
        cost = source_cost(product, quantity=quantity)
        params = purchase_parameters(product, inputs or {}, quantity=quantity)
        reference = source_ref(product.product_id)
        existing = self.order_for_checkout(buyer, checkout_message, reference)
        if existing:
            return ("existing", existing)
        offer = self.offer(product.product_id, buyer)
        if product.stock < (quantity or 1):
            return ("stock", None)
        if params is None or cost is None or price != self.price(product, quantity, buyer):
            return ("price", None)
        if extra := self.bonus(product, quantity, offer):
            params["quantity"] += extra
            cost = source_cost(product, quantity=params["quantity"])
        if self.remaining(product, offer) < params["quantity"] * max(1, only_check):
            return ("stock", None)
        if not only_check and self.balance(buyer) < price:
            return ("balance", None)
        if cost:
            self.require_supplier_funds(supplier_balance, cost * max(1, only_check), now)
        if only_check:
            return ("ready", None)
        code = "TMS" + token_hex(6).upper()
        details = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.db.execute("""
            INSERT INTO bank_orders(code,buyer,product_id,title,amount,cost,created,state,paid_at,confirmed_at,quantity,
                                    purchase_data,currency,charged)
            VALUES (?,?,?,?,?,?,?,'paid',?,?,?,?,?,?)
        """, (code, buyer, product.product_id, product.name, self.in_vnd(price), cost, now, now, now, params["quantity"],
              details, self.currency, price))
        self.db.execute("""
            INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency)
            VALUES (?,'purchase',?,?,?,?)
        """, (buyer,code,-price,now,self.currency))
        self.link_checkout(buyer, checkout_message, reference, code)
        return ("created", self.get(code,buyer))

    def next_job(self):
        now = int(time())
        with self.transaction():
            self.db.execute("""
                UPDATE bank_orders SET state='expired', checked_after=?
                WHERE state='pending' AND created<=?
            """, (now + LATE_CHECK_SECONDS, now - QUOTE_SECONDS))
            self.db.execute("""
                UPDATE bank_orders SET state='review',notified=0
                WHERE state IN ('paid','sending') AND confirmed_at<=? AND checked_after<=?
            """, (now - FULFILL_GIVE_UP_SECONDS, now))
            self.db.execute("""
                UPDATE wallet_topups SET state='expired', checked_after=? WHERE state='pending' AND created<=?
            """, (now + LATE_CHECK_SECONDS, now - QUOTE_SECONDS))
            # Expired quotes are only watched for late transfers, after every live job.
            due = self.db.execute("""
                SELECT code, state, checked_after, created, 'order' AS kind, state='expired' AS late FROM bank_orders
                WHERE (state IN ('pending','paid','sending','supplier_pending','awaiting_supplier_funds')
                       OR (state='expired' AND created>?)) AND checked_after<=? AND currency=?
                UNION ALL
                SELECT code, state, checked_after, created, 'topup' AS kind, state='expired' AS late FROM wallet_topups
                WHERE (state='pending' OR (state='expired' AND created>?)) AND checked_after<=? AND currency=?
                ORDER BY late, state, checked_after, created LIMIT 1
            """, (now - RECONCILE_SECONDS, now, self.currency, now - RECONCILE_SECONDS, now, self.currency)).fetchone()
            if not due:
                return None
            if due["kind"] == "topup":
                row = self.db.execute("SELECT * FROM wallet_topups WHERE code=?", (due["code"],)).fetchone()
                interval = 20 if row["state"] == "pending" else LATE_CHECK_SECONDS
                self.db.execute("UPDATE wallet_topups SET checked_after=? WHERE code=?", (now + interval, row["code"]))
                return dict(row) | {"kind":"topup"}
            row = self.db.execute("SELECT *, code AS order_id FROM bank_orders WHERE code=?", (due["code"],)).fetchone()
            if row["state"] in {"pending", "expired"}:
                interval = 20 if row["state"] == "pending" else LATE_CHECK_SECONDS
                self.db.execute("UPDATE bank_orders SET checked_after=? WHERE code=?", (now + interval, row["code"]))
                return dict(row)
            if row["state"] in {"supplier_pending", AWAITING_SUPPLIER_FUNDS}:
                delay = 120 if row["state"] == AWAITING_SUPPLIER_FUNDS else 300
                self.db.execute("UPDATE bank_orders SET checked_after=? WHERE code=?", (now + delay, row["code"]))
                return dict(row)
            self.db.execute("""
                UPDATE bank_orders SET state='sending', attempts=attempts+1, checked_after=? WHERE code=?
            """, (now + 65, row["code"]))
            return dict(row) | {"attempts": row["attempts"] + 1}

    def transfer_used(self, transaction_id):
        return self.db.execute("""
            SELECT 1 FROM bank_orders WHERE transaction_id=?
            UNION ALL SELECT 1 FROM wallet_topups WHERE transaction_id=? LIMIT 1
        """, (transaction_id,transaction_id)).fetchone() is not None

    def queue_verified_bank_order(self, code, transfer):
        if transfer is None:
            return False
        transaction_id, amount, paid_at = transfer
        with self.transaction():
            changed = self.db.execute("""
                UPDATE bank_orders SET state=?, notified=0, checked_after=0, received_amount=amount
                WHERE code=? AND state='review' AND attempts>0 AND provider_code IS NULL AND delivery IS NULL
                  AND transaction_id=? AND amount=? AND paid_at=? AND paid_at>=created-60 AND paid_at<created+?
            """, (AWAITING_SUPPLIER_FUNDS, code, transaction_id, amount, paid_at, QUOTE_SECONDS)).rowcount
        return bool(changed)

    def record_transfer(self, code, transfer):
        if transfer is None:
            return
        transaction_id, amount, paid_at = transfer
        now = int(time())
        with self.transaction():
            if self.transfer_used(transaction_id):
                return
            # A wrong amount or a transfer after the quote cannot buy the item, so the money goes to the wallet.
            row = self.db.execute("""
                UPDATE bank_orders SET state=CASE WHEN amount=? AND ?>=created-60
                    AND ?<created+? THEN 'paid' ELSE 'refunded' END,
                    transaction_id=?, paid_at=?, confirmed_at=?, received_amount=?, checked_after=0
                WHERE code=? AND state IN ('pending','expired') RETURNING buyer, state
            """, (amount, paid_at, paid_at, QUOTE_SECONDS, transaction_id, paid_at, now, amount, code)).fetchone()
            if row and row["state"] == "refunded":
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'refund',?,?,?)
                """, (row["buyer"], code, amount, now))

    def record_topup(self, code, transfer, *, channel="sepay"):
        if transfer is None:
            return
        transaction_id, amount, paid_at = transfer
        with self.transaction():
            if self.transfer_used(transaction_id):
                return
            # Money that reached the shop for a top-up always lands in the wallet: a bank transfer by the
            # amount received, a crypto transfer (matched by its exact amount) by its quoted VND value.
            row = self.db.execute("""
                UPDATE wallet_topups SET state='credited', transaction_id=?, received_amount=?, checked_after=0,
                    purchase=CASE WHEN ?<created+? THEN purchase END
                WHERE code=? AND state IN ('pending','expired') AND channel=?
                RETURNING buyer, amount, channel, currency, crypto_units, purchase
            """, (transaction_id,amount,paid_at,DIRECT_SECONDS,code,channel)).fetchone()
            if row:
                credit = amount if row["channel"] == "sepay" else row["amount"]
                worth = credit
                if row["currency"] == "usdt":
                    # A Global wallet gets the USDT sent, not its VND value; the quote's VND value counts for the bonus.
                    credit, worth = row["crypto_units"] * 100 // USDT_UNIT, row["amount"]
                now = int(time())
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (?,'topup',?,?,?,?)
                """, (row["buyer"],code,credit,now,row["currency"]))
                if not row["purchase"] and (bonus := self.topup_bonus(credit, now, worth)):
                    self.db.execute("""
                        INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (?,'bonus',?,?,?,?)
                    """, (row["buyer"], f"{code}-BONUS", bonus, now, row["currency"]))

    def finish(self, job, result):
        state = {"rejected": "review", "queued": "paid"}.get(result.state, result.state)
        current = job["state"] if job["state"] in {"supplier_pending", AWAITING_SUPPLIER_FUNDS} else "sending"
        with self.transaction():
            refund, delay = None, result.delay
            if state == "supplier_pending":
                # The source answers 30 lookups a minute per key, shared by every bot: ask for at most 10 from this one.
                waiting = self.db.execute("SELECT count(*) FROM bank_orders WHERE state='supplier_pending'").fetchone()[0]
                delay = max(delay, 6 * waiting)
            if result.state == "rejected":
                # Refund what the buyer actually paid, from the wallet or by bank transfer.
                paid = self.db.execute("""
                    SELECT o.buyer, coalesce(-l.delta, o.received_amount) AS amount, coalesce(l.currency, 'vnd') AS currency
                    FROM bank_orders AS o
                    LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code WHERE o.code=?
                """, (job["code"],)).fetchone()
                if paid and paid["amount"]:
                    refund = paid
                    state = "refunded"
            changed = self.db.execute("""
                UPDATE bank_orders SET state=?, delivery=?, provider_code=?, checked_after=?,
                    attempts=CASE WHEN ?='paid' THEN attempts-1 ELSE attempts END,
                    delivered_at=CASE WHEN ?='fulfilled' THEN ? ELSE delivered_at END
                WHERE code=? AND state=? AND attempts=?
            """, (state, result.content, result.provider_code, int(time()) + delay,
                  state, state, int(time()), job["code"], current, job["attempts"])).rowcount
            if changed and refund:
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (?,'refund',?,?,?,?)
                """, (refund["buyer"],job["code"],refund["amount"],int(time()),refund["currency"]))

    def deliver_stock(self, job):
        """Hand the shop's own accounts to an order in 'sending'; False when too few are left."""
        sku = job["product_id"].removeprefix(OWN_PREFIX)
        with self.transaction():
            items = self.db.execute("""
                SELECT i.id, i.content FROM inventory AS i LEFT JOIN orders AS o ON o.item_id=i.id
                WHERE i.sku=? AND o.id IS NULL ORDER BY i.id LIMIT ?
            """, (sku, job["quantity"])).fetchall()
            if len(items) < job["quantity"]:
                return False
            changed = self.db.execute("""
                UPDATE bank_orders SET state='fulfilled', delivery=?, checked_after=0, delivered_at=?
                WHERE code=? AND state='sending' AND attempts=?
            """, ("\n".join(item["content"] for item in items), int(time()), job["code"], job["attempts"])).rowcount
            if changed:
                # The inventory counts an account as sold once an order row holds it.
                self.db.executemany("""
                    INSERT INTO orders (id, buyer, sku, name, price, created, item_id) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, [(f"{job['code']}-{index}", job["buyer"], sku, job["title"], job["amount"] // job["quantity"],
                       int(time()), item["id"]) for index, item in enumerate(items, 1)])
        return True

    def topup_notice(self):
        return self.db.execute("""
            SELECT * FROM wallet_topups WHERE state IN ('credited','review') AND notified=0 AND checked_after<=? AND currency=?
            ORDER BY created LIMIT 1
        """, (int(time()), self.currency)).fetchone()

    def topup_notified(self, code, sent):
        with self.db:
            self.db.execute("UPDATE wallet_topups SET notified=?, checked_after=? WHERE code=?",
                            (sent,0 if sent else int(time())+60,code))

    def wallet_notice(self):
        """The oldest wallet change the shop made by hand that its customer was not told about, in this bot's currency;
        the first call only remembers where the ledger is, so old changes are not announced."""
        key = "wallet_told_" + self.currency
        told = self.db.execute("SELECT value FROM shop_settings WHERE key=?", (key,)).fetchone()
        if told is None:
            self.wallet_told(self.db.execute("SELECT coalesce(max(id), 0) FROM wallet_ledger").fetchone()[0])
            return None
        return self.db.execute("""
            SELECT * FROM wallet_ledger WHERE id>? AND currency=? AND kind IN ('topup','withdrawal') AND reference GLOB 'ADMIN-*'
            ORDER BY id LIMIT 1
        """, (int(told[0]), self.currency)).fetchone()

    def wallet_told(self, ledger_id):
        with self.db:
            self.db.execute("INSERT INTO shop_settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            ("wallet_told_" + self.currency, str(ledger_id)))

    def notice(self):
        return self.db.execute("""
            SELECT * FROM bank_orders WHERE state IN ('fulfilled','review','refunded') AND notified=0 AND checked_after<=?
            AND currency=? ORDER BY created LIMIT 1
        """, (int(time()), self.currency)).fetchone()

    def notified(self, code, sent):
        with self.db:
            self.db.execute("UPDATE bank_orders SET notified=?, checked_after=? WHERE code=?",
                            (sent, 0 if sent else int(time()) + 60, code))


def transfer_for(sepay, order):
    try:
        items = sepay.transactions(q=order["code"], per_page=15,
            fields="id,amount_in,transfer_type,bank_account_id,transaction_date,transaction_content,code")
    except SepayError:
        return None
    candidates = []
    for row in items:
        codes = {value.upper() for field in ("code", "transaction_content")
                 for value in TOPUP_CODE.findall(str(row.get(field) or ""))}
        if codes != {order["code"]}:
            continue
        transaction_id = row.get("id")
        amount = row.get("amount_in")
        if not isinstance(transaction_id, str) or not transaction_id or type(amount) is not int or amount <= 0:
            continue
        try:
            moment = datetime.fromisoformat(row["transaction_date"])
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=VN_TIME)
            paid_at = int(moment.timestamp())
        except (ValueError, TypeError, KeyError):
            continue
        candidates.append((transaction_id, amount, paid_at))
    return min(candidates, key=lambda tx: (
        not order["created"] - 60 <= tx[2] < order["created"] + QUOTE_SECONDS,
        tx[1] != order["amount"], tx[2],
    )) if candidates else None


QR_TEMPLATES = {"compact": "Khung VietQR kèm logo ngân hàng", "qr_only": "Chỉ mã QR"}


def qr_details(account, bank, prefix, order=None, template="compact"):
    code = order["code"] if order else "KIEMTRA"
    content = " ".join(filter(None, (prefix, code)))
    params = {"acc": account, "bank": bank, "des": content, "template": template if template in QR_TEMPLATES else "compact"}
    if order:
        params["amount"] = order["amount"]
    return "https://vietqr.app/img?" + urlencode(params), content


def fetch_qr_image(url):
    request = Request(url, headers={"Accept": "image/png,image/*", "User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=5) as response:
            data = response.read(1_000_001)
            if response.headers.get_content_type() == "image/png" and len(data) <= 1_000_000:
                if data.startswith(b"\x89PNG\r\n\x1a\n"):
                    return data
    except OSError:
        pass
    raise SepayError("Chưa tải được ảnh VietQR.")
