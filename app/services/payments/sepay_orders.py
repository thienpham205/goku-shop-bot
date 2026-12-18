"""Đơn chuyển khoản SePay, xác nhận theo tài khoản nhận, mã và số tiền."""

import json
import re
from datetime import datetime, timedelta, timezone
from secrets import choice, token_hex
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.services.payments.binance import BINANCE_CHANNELS, USDT_UNIT
from app.services.payments.sepay import TOPUP_CODE, SepayError
from app.services.supplier import (
    AWAITING_SUPPLIER_FUNDS, MARKET_PREFIX, OWN_PREFIX, purchase_parameters, sale_cost, source_ref,
)

# A QR or crypto quote is cancelled after this; later transfers are still matched for review.
QUOTE_SECONDS = 5 * 60
RECONCILE_SECONDS = 3 * 86400
LATE_CHECK_SECONDS = 300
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


def shop_price(product, offer, quantity=None, ctv=False):
    """What the bot charges: the shop's price per unit when it set one (its CTV price for a CTV), else the source price."""
    price = sale_cost(product, quantity=quantity)
    unit = offer and (ctv and offer["ctv_price"] or offer["sale_price"])
    if price is None or not unit:
        return price
    return unit * (quantity or product.purchase_requirements.get("quantityFixed", 1))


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
    def __init__(self, store):
        self.db = store.db
        self.transaction = store.transaction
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
        """ + WALLET_LEDGER)
        with self.transaction():
            ledger_sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name='wallet_ledger'").fetchone()[0]
            if "'bonus'" not in ledger_sql:
                self.db.execute("ALTER TABLE wallet_ledger RENAME TO wallet_ledger_legacy")
                self.db.execute(WALLET_LEDGER)
                self.db.execute("INSERT INTO wallet_ledger SELECT * FROM wallet_ledger_legacy")
                self.db.execute("DROP TABLE wallet_ledger_legacy")
            self.db.execute("CREATE INDEX IF NOT EXISTS wallet_ledger_buyer ON wallet_ledger(buyer, id)")
            topup_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(wallet_topups)")}
            for column, definition in (("channel", "TEXT NOT NULL DEFAULT 'sepay'"), ("crypto_units", "INTEGER"),
                                       ("receiver", "TEXT"), ("vnd_per_usdt", "INTEGER")):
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
            offer_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(bank_offers)")}
            if "featured" not in offer_columns:
                # 0 is not featured; otherwise the time it was featured, which orders the featured list.
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN featured INTEGER NOT NULL DEFAULT 0")
            if "sale_price" not in offer_columns:
                # NULL sells at the source price; 'price' only ever recorded the source price when saved.
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN sale_price INTEGER CHECK(sale_price > 0)")
            if "ctv_price" not in offer_columns:
                self.db.execute("ALTER TABLE bank_offers ADD COLUMN ctv_price INTEGER CHECK(ctv_price > 0)")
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

    def offer(self, product_id):
        return self.db.execute("SELECT * FROM bank_offers WHERE product_id=?", (product_id,)).fetchone()

    def offers(self):
        return {row["product_id"]: row for row in self.db.execute("SELECT * FROM bank_offers")}

    def save_offer(self, product_id, price, stock_limit, featured=None, sale_price=None, ctv_price="keep"):
        """ctv_price stays as stored unless given (None clears it)."""
        now = int(time())
        keep = ctv_price == "keep"
        with self.db:
            self.db.execute("""
                INSERT INTO bank_offers(product_id, price, stock_limit, featured, sale_price, ctv_price) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id) DO UPDATE SET price=excluded.price, stock_limit=excluded.stock_limit,
                    sale_price=excluded.sale_price,
                    ctv_price=CASE WHEN ? THEN bank_offers.ctv_price ELSE excluded.ctv_price END,
                    featured=CASE WHEN ? IS NULL THEN bank_offers.featured WHEN ? = 0 THEN 0
                                  WHEN bank_offers.featured > 0 THEN bank_offers.featured ELSE ? END
            """, (product_id, price, stock_limit, now if featured else 0, sale_price, None if keep else ctv_price,
                  keep, featured, int(bool(featured)), now))

    def is_ctv(self, buyer):
        row = self.db.execute("SELECT ctv FROM bot_customers WHERE user_id=?", (buyer,)).fetchone()
        return bool(row and row[0])

    def price(self, product, quantity=None, buyer=None):
        return shop_price(product, self.offer(product.product_id), quantity, buyer is not None and self.is_ctv(buyer))

    def refer(self, buyer, referrer):
        """Remember who invited a customer who has not ordered yet; only the first inviter counts."""
        with self.db:
            return self.db.execute("""
                UPDATE bot_customers SET referrer=?, referred=? WHERE user_id=? AND referrer IS NULL AND user_id<>?
                AND EXISTS (SELECT 1 FROM bot_customers WHERE user_id=?)
                AND NOT EXISTS (SELECT 1 FROM bank_orders WHERE buyer=?)
            """, (referrer, int(time()), buyer, referrer, referrer, buyer)).rowcount == 1

    def reward_referrals(self, percent):
        """Credit inviters a share of each invited customer's first delivered order, once; returns what was paid."""
        if not percent:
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
                reward = row["amount"] * percent // 100
                if reward > 0:
                    self.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'bonus',?,?,?)",
                                    (row["referrer"], f"REF-{row['buyer']}", reward, now))
                    paid.append((row["referrer"], row["buyer"], reward))
        return paid

    def topup_bonus(self, credit, now):
        """Promotion on wallet top-ups: percent of the credit for top-ups of at least the minimum, until the end date."""
        values = dict(self.db.execute("SELECT key, value FROM shop_settings WHERE key GLOB 'topup_bonus_*'").fetchall())
        percent, minimum, until = (int(values.get(key) or 0) for key in ("topup_bonus_percent", "topup_bonus_min", "topup_bonus_until"))
        if percent and credit >= minimum and (not until or now <= until):
            return credit * percent // 100
        return 0

    def hold_for_shop(self, job):
        """A paid slot order waits for the shop to hand it over by hand."""
        with self.db:
            return self.db.execute("""
                UPDATE bank_orders SET state='manual', checked_after=0 WHERE code=? AND state='sending' AND attempts=?
            """, (job["code"], job["attempts"])).rowcount == 1

    def complete_manual(self, code, delivery):
        with self.db:
            return self.db.execute("""
                UPDATE bank_orders SET state='fulfilled', delivery=?, notified=0, checked_after=0 WHERE code=? AND state='manual'
            """, (delivery, code)).rowcount == 1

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
                SELECT o.code, o.buyer, o.state, coalesce(-l.delta, o.received_amount) AS paid FROM bank_orders AS o
                LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code
                WHERE o.cancel_requested=1 AND o.state IN ({CANCELLABLE_SQL})
            """).fetchall()
            for row in rows:
                if row["paid"]:
                    self.db.execute("""
                        UPDATE bank_orders SET state='refunded', notified=0, checked_after=0 WHERE code=?
                    """, (row["code"],))
                    self.db.execute("""
                        INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'refund',?,?,?)
                    """, (row["buyer"], row["code"], row["paid"], now))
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
                SELECT o.code, o.buyer, coalesce(-l.delta, o.received_amount) AS paid FROM warranty_requests AS w
                JOIN bank_orders AS o ON o.code=w.order_code
                LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code
                WHERE w.code=? AND w.state='open' AND o.state='fulfilled'
                AND NOT EXISTS (SELECT 1 FROM wallet_ledger WHERE kind='refund' AND reference=o.code)
            """, (code,)).fetchone()
            if row is None or not row["paid"]:
                return None
            # notified stays as it is: the warranty reply tells the buyer, not a second order notice
            self.db.execute("UPDATE bank_orders SET state='refunded' WHERE code=?", (row["code"],))
            self.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'refund',?,?,?)",
                            (row["buyer"], row["code"], row["paid"], now))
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

    def require_supplier_funds(self, balance, cost, now, *, market):
        if balance is None:
            return
        # Only orders paid from the same wallet reserve its funds. A direct
        # Canboso order retains its market product id for pricing and stock.
        reserved = self.db.execute("""
            SELECT coalesce(sum(cost), 0) FROM bank_orders
            WHERE (state IN ('paid','sending','awaiting_supplier_funds')
               OR (state='pending' AND created>?)
               OR (state='review' AND attempts>0 AND transaction_id IS NOT NULL AND provider_code IS NULL))
              AND (product_id LIKE ? AND json_extract(purchase_data, '$._direct') IS NULL) = ?
        """, (now - QUOTE_SECONDS, MARKET_PREFIX + "%", market)).fetchone()[0]
        if balance - reserved < cost:
            raise SupplierFundsUnavailable(balance, reserved, cost)

    def create(self, buyer, product, *, expected_price=None, checkout_message=None, inputs=None, quantity=None,
               supplier_balance=None, direct=None):
        now = int(time())
        cost = source_cost(product, quantity=quantity)
        params = purchase_parameters(product, inputs or {}, quantity=quantity)
        reference = source_ref(product.product_id)
        with self.transaction():
            chosen = self.order_for_checkout(buyer, checkout_message, reference)
            if chosen:
                return chosen
            offer = self.offer(product.product_id)
            amount = shop_price(product, offer, quantity, self.is_ctv(buyer))
            if params is None or amount is None or (expected_price is not None and amount != expected_price):
                return None
            if direct:
                params["_direct"] = direct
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
                self.require_supplier_funds(supplier_balance, cost, now,
                                            market=product.product_id.startswith(MARKET_PREFIX) and not direct)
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

    def balance(self, buyer):
        return self.db.execute("SELECT coalesce(sum(delta),0) FROM wallet_ledger WHERE buyer=?",
                               (buyer,)).fetchone()[0]

    def wallet_history(self, buyer):
        return self.db.execute("""
            SELECT kind, reference, delta FROM wallet_ledger WHERE buyer=? ORDER BY id DESC LIMIT 8
        """, (buyer,)).fetchall()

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

    def create_crypto_topup(self, buyer, requested_units, channel, receiver, rate):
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
                        and requested_units < row["crypto_units"] < upper):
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
                INSERT INTO wallet_topups (code,buyer,amount,created,channel,crypto_units,receiver,vnd_per_usdt)
                VALUES (?,?,?,?,?,?,?,?)
            """, (code, buyer, amount, now, channel, units, receiver, rate))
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
                            supplier_balance=None, direct=None):
        now = int(time())
        cost = source_cost(product, quantity=quantity)
        params = purchase_parameters(product, inputs or {}, quantity=quantity)
        reference = source_ref(product.product_id)
        with self.transaction():
            existing = self.order_for_checkout(buyer, checkout_message, reference)
            if existing:
                return ("existing", existing)
            offer = self.offer(product.product_id)
            if params is None or cost is None or price != shop_price(product, offer, quantity, self.is_ctv(buyer)):
                return ("price", None)
            if self.remaining(product, offer) < params["quantity"]:
                return ("stock", None)
            if self.balance(buyer) < price:
                return ("balance", None)
            if cost:
                self.require_supplier_funds(supplier_balance, cost, now,
                                            market=product.product_id.startswith(MARKET_PREFIX) and not direct)
            if direct:
                params["_direct"] = direct
            code = "TMS" + token_hex(6).upper()
            details = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            self.db.execute("""
                INSERT INTO bank_orders(code,buyer,product_id,title,amount,cost,created,state,paid_at,confirmed_at,quantity,purchase_data)
                VALUES (?,?,?,?,?,?,?,'paid',?,?,?,?)
            """, (code, buyer, product.product_id, product.name, price, cost, now, now, now, params["quantity"], details))
            self.db.execute("""
                INSERT INTO wallet_ledger(buyer,kind,reference,delta,created)
                VALUES (?,'purchase',?,?,?)
            """, (buyer,code,-price,now))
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
                       OR (state='expired' AND created>?)) AND checked_after<=?
                UNION ALL
                SELECT code, state, checked_after, created, 'topup' AS kind, state='expired' AS late FROM wallet_topups
                WHERE (state='pending' OR (state='expired' AND created>?)) AND checked_after<=?
                ORDER BY late, state, checked_after, created LIMIT 1
            """, (now - RECONCILE_SECONDS, now, now - RECONCILE_SECONDS, now)).fetchone()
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
                UPDATE wallet_topups SET state='credited', transaction_id=?, received_amount=?, checked_after=0
                WHERE code=? AND state IN ('pending','expired') AND channel=? RETURNING buyer, amount, channel
            """, (transaction_id,amount,code,channel)).fetchone()
            if row:
                credit = amount if row["channel"] == "sepay" else row["amount"]
                now = int(time())
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'topup',?,?,?)
                """, (row["buyer"],code,credit,now))
                if bonus := self.topup_bonus(credit, now):
                    self.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'bonus',?,?,?)",
                                    (row["buyer"], f"{code}-BONUS", bonus, now))

    def finish(self, job, result):
        state = {"rejected": "review", "queued": "paid"}.get(result.state, result.state)
        current = job["state"] if job["state"] in {"supplier_pending", AWAITING_SUPPLIER_FUNDS} else "sending"
        with self.transaction():
            refund = None
            if result.state == "rejected":
                # Refund what the buyer actually paid, from the wallet or by bank transfer.
                paid = self.db.execute("""
                    SELECT o.buyer, coalesce(-l.delta, o.received_amount) AS amount FROM bank_orders AS o
                    LEFT JOIN wallet_ledger AS l ON l.kind='purchase' AND l.reference=o.code WHERE o.code=?
                """, (job["code"],)).fetchone()
                if paid and paid["amount"]:
                    refund = paid
                    state = "refunded"
            changed = self.db.execute("""
                UPDATE bank_orders SET state=?, delivery=?, provider_code=?, checked_after=?,
                    attempts=CASE WHEN ?='paid' THEN attempts-1 ELSE attempts END
                WHERE code=? AND state=? AND attempts=?
            """, (state, result.content, result.provider_code, int(time()) + result.delay,
                  state, job["code"], current, job["attempts"])).rowcount
            if changed and refund:
                self.db.execute("""
                    INSERT INTO wallet_ledger(buyer,kind,reference,delta,created) VALUES (?,'refund',?,?,?)
                """, (refund["buyer"],job["code"],refund["amount"],int(time())))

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
                UPDATE bank_orders SET state='fulfilled', delivery=?, checked_after=0
                WHERE code=? AND state='sending' AND attempts=?
            """, ("\n".join(item["content"] for item in items), job["code"], job["attempts"])).rowcount
            if changed:
                # The inventory counts an account as sold once an order row holds it.
                self.db.executemany("""
                    INSERT INTO orders (id, buyer, sku, name, price, created, item_id) VALUES (?, ?, ?, ?, ?, ?, ?)
                """, [(f"{job['code']}-{index}", job["buyer"], sku, job["title"], job["amount"] // job["quantity"],
                       int(time()), item["id"]) for index, item in enumerate(items, 1)])
        return True

    def topup_notice(self):
        return self.db.execute("""
            SELECT * FROM wallet_topups WHERE state IN ('credited','review') AND notified=0 AND checked_after<=?
            ORDER BY created LIMIT 1
        """, (int(time()),)).fetchone()

    def topup_notified(self, code, sent):
        with self.db:
            self.db.execute("UPDATE wallet_topups SET notified=?, checked_after=? WHERE code=?",
                            (sent,0 if sent else int(time())+60,code))

    def notice(self):
        return self.db.execute("""
            SELECT * FROM bank_orders WHERE state IN ('fulfilled','review','refunded') AND notified=0 AND checked_after<=?
            ORDER BY created LIMIT 1
        """, (int(time()),)).fetchone()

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


def qr_details(account, bank, prefix, order=None):
    code = order["code"] if order else "KIEMTRA"
    content = " ".join(filter(None, (prefix, code)))
    params = {"acc": account, "bank": bank, "des": content, "template": "compact"}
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
