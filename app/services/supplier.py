import json
import logging
import sqlite3
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from math import inf
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from app.bot.i18n import translator


LOG = logging.getLogger("shop")
PRODUCTS_URL = "https://canboso.com/api/v2/telegram-buyer/products"
GROUPS = {"account": "Tài khoản", "slot": "Suất đăng ký", "upgrade_account": "Nâng cấp", "other": "Khác"}
GGPAY_PRODUCT_ID = "6b152c43cae46527e0d696c8"
AWAITING_SUPPLIER_FUNDS = "awaiting_supplier_funds"
# Product ids of the shop's own stock, sold next to the source catalog and delivered from inventory.
OWN_PREFIX = "own:"
# Product ids of other sellers' stock taken from the market, bought from them on delivery.
MARKET_PREFIX = "mkt:"
# Supplier outcomes after which the shop cancels the order and refunds the buyer.
SUPPLIER_CANCELLED = {"cancelled", "canceled", "failed", "refunded"}


def format_stock(count):
    return "∞" if count == inf else str(count)


def source_ref(product_id):
    return sha256(product_id.encode()).hexdigest()[:24]


class CatalogError(Exception):
    def __init__(self, message, *, retry_after=0, credentials_invalid=False):
        super().__init__(message)
        self.retry_after = retry_after
        self.credentials_invalid = credentials_invalid


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class SupplierProduct:
    product_id: str
    name: str
    group: str
    amount: str
    currency: str
    available: int | None
    description: str
    sold: int | None = None
    promotions: list[dict] = field(default_factory=list)
    purchase_requirements: dict = field(default_factory=dict)

    def price_label(self):
        return self.money_label(self.amount)

    def compact_price(self):
        amount = Decimal(self.amount)
        if self.currency == "VND" and amount >= 1000 and amount % 1000 == 0:
            return f"{int(amount / 1000):,}k".replace(",", ".")
        return self.price_label()

    def money_label(self, amount):
        number = format(Decimal(amount), ",f").translate(str.maketrans({",": ".", ".": ","}))
        return f"{number} đ" if self.currency == "VND" else f"{number} USD"

    @property
    def stock(self):
        # Preserve explicit JSON null in the cache, use infinity only for comparisons.
        return inf if self.available is None else self.available

    @property
    def not_ready(self):
        """"Tài khoản không có sẵn": an account without a stock count, handed over by a person after it is paid."""
        return self.group == "account" and self.available is None

    def stock_label(self):
        return format_stock(self.stock)

    def promotion_labels(self, *, language="vi"):
        t = translator(language)
        labels = []
        price_field = "unitPrice" if self.currency == "VND" else "unitUsdPrice"
        for promotion in self.promotions:
            details = []
            if "percent" in promotion:
                percent = promotion["percent"].replace(".", ",") if language == "vi" else promotion["percent"]
                details.append(t("promotion_percent", percent=percent))
            if promotion.get("bonusQty"):
                details.append(t("promotion_bonus", quantity=promotion["bonusQty"]))
            if price_field in promotion:
                details.append(t("promotion_price", price=self.money_label(promotion[price_field])))
            if details:
                quantity = promotion.get("minQty")
                prefix = t("promotion_minimum", quantity=quantity) if quantity else ""
                labels.append(prefix + " · ".join(details))
        return labels

    def requirement_labels(self, *, language="vi"):
        t = translator(language)
        requirements = self.purchase_requirements
        labels = []
        if requirements.get("customerEmail"):
            labels.append(t("require_email"))
        if requirements.get("customerAccounts"):
            labels.append(t("require_accounts"))
        if requirements.get("quantityFixed"):
            labels.append(t("fixed_quantity", quantity=requirements["quantityFixed"]))
        if requirements.get("allowedMonths"):
            terms = ", ".join(map(str, requirements["allowedMonths"]))
            labels.append(t("allowed_terms", terms=terms))
        elif requirements.get("slotMonths"):
            labels.append(t("monthly_term"))
        return labels


def decimal_text(value, maximum=10**15):
    if type(value) in {int, Decimal} and Decimal(value).is_finite() and 0 <= value <= maximum:
        return format(Decimal(value).normalize(), "f")
    return None


def count_value(value):
    if type(value) in {int, Decimal} and 0 <= value <= 10**15 and int(value) == value:
        return int(value)
    return None


def parse_promotions(raw):
    if not isinstance(raw, list):
        return []
    promotions = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        promotion = {
            "type": item.get("type") if isinstance(item.get("type"), str) else None,
            "minQty": count_value(item.get("minQty")),
            "bonusQty": count_value(item.get("bonusQty")),
            "percent": decimal_text(item.get("percent"), maximum=100),
            "unitPrice": decimal_text(item.get("unitPrice")),
            "unitUsdPrice": decimal_text(item.get("unitUsdPrice")),
        }
        promotions.append({key: value for key, value in promotion.items() if value is not None})
    return promotions


def parse_requirements(raw):
    if not isinstance(raw, dict):
        return {}
    requirements = {key: raw[key] for key in ("customerEmail", "customerAccounts", "slotMonths")
                    if isinstance(raw.get(key), bool)}
    quantity = count_value(raw.get("quantityFixed"))
    if quantity:
        requirements["quantityFixed"] = quantity
    months = raw.get("allowedMonths")
    if isinstance(months, list):
        requirements["allowedMonths"] = sorted({month for value in months if (month := count_value(value))})
    return requirements


def parse_products(data):
    if not isinstance(data, dict) or data.get("success") is not True or not isinstance(data.get("products"), list):
        raise CatalogError("API không trả về danh mục hợp lệ.")
    products = {}
    try:
        for item in data["products"]:
            product_id = item["productId"].strip()
            name = " ".join(item["name"].split())
            price = item["price"]
            amount = decimal_text(price["amount"])
            currency = price["currency"]
            stock = item["availability"]
            available = count_value(stock["available"])
            if (not product_id or not name or product_id in products or len(product_id) > 200
                    or currency not in {"VND", "USD"} or amount is None):
                raise ValueError("invalid product")
            if stock["available"] is not None and available is None:
                raise ValueError("invalid availability")
            group = item["productType"]
            group = group if group in GROUPS else "other"
            description = (item.get("description") or "").strip()
            products[product_id] = SupplierProduct(
                product_id, name[:180], group, amount, currency, available, description[:1800],
                sold=count_value(stock.get("sold")), promotions=parse_promotions(item.get("promotions")),
                purchase_requirements=parse_requirements(item.get("purchaseRequirements")),
            )
    except (KeyError, AttributeError, TypeError, ArithmeticError, ValueError):
        raise CatalogError("Dữ liệu sản phẩm không đúng định dạng. Danh mục đã lưu vẫn dùng được.") from None
    return sorted(products.values(), key=lambda product: (product.name.casefold(), product.product_id))


def fetch_products(key):
    if not key:
        raise CatalogError("Điền khóa API danh mục trong .env.", credentials_invalid=True)
    request = Request(f"{PRODUCTS_URL}?{urlencode({'key': key})}", headers={"Accept": "application/json"})
    opener = build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            data = json.load(response, parse_float=Decimal)
    except HTTPError as error:
        with error:
            if error.code in {400, 401, 403}:
                raise CatalogError(f"API danh mục từ chối khóa (HTTP {error.code}).", credentials_invalid=True) from None
            retry_after = error.headers.get("Retry-After", "")
            delay = int(retry_after) if retry_after.isascii() and retry_after.isdigit() else 0
            raise CatalogError(f"API danh mục trả về HTTP {error.code}.", retry_after=delay) from None
    except (URLError, OSError, ValueError):
        raise CatalogError("Không đọc được phản hồi API danh mục.") from None
    return parse_products(data)


def fetch_balance(key):
    url = PRODUCTS_URL.removesuffix("/products") + "/balance?" + urlencode({"key": key})
    request = Request(url, headers={"Accept": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            data = json.load(response, parse_float=Decimal)
    except HTTPError as error:
        with error:
            retry = error.headers.get("Retry-After", "")
            raise CatalogError("Không đọc được số dư nhập hàng.",
                               retry_after=int(retry) if re.fullmatch(r"[0-9]{1,8}", retry) else 0) from None
    except (URLError, OSError, ValueError):
        raise CatalogError("Không đọc được số dư nhập hàng.") from None
    if isinstance(data, dict) and data.get("success") is True and data.get("currency") == "VND":
        balance = count_value(data.get("balance"))
        if balance is not None:
            return balance
    raise CatalogError("Số dư nhập hàng chưa xác định bằng VND.")


class SupplierCatalog:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=2)
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS supplier_catalog (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    fetched_at INTEGER NOT NULL,
                    products TEXT NOT NULL
                )
            """)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS catalog_events (
                    id INTEGER PRIMARY KEY,
                    created INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    seen INTEGER NOT NULL DEFAULT 0
                )
            """)

    def close(self):
        self.db.close()

    def changes(self, old, new):
        before = {product.product_id: product for product in old}
        events = []
        for product in new:
            previous = before.pop(product.product_id, None)
            if previous is None:
                events.append(("added", product, f"Sản phẩm mới · {product.price_label()}"))
                continue
            if previous.name != product.name:
                events.append(("renamed", product, f"Tên đổi từ “{previous.name}” thành “{product.name}”"))
            if (previous.amount, previous.currency) != (product.amount, product.currency):
                events.append(("price", product, f"Giá đổi từ {previous.price_label()} thành {product.price_label()}"))
            if previous.stock > 0 and product.stock == 0:
                events.append(("soldout", product, "Hết hàng"))
            elif previous.stock == 0 and product.stock > 0:
                events.append(("restock", product, f"Có hàng lại · {format_stock(product.stock)}"))
        events.extend(("removed", product, "Ngừng bán tại nguồn hàng") for product in before.values())
        return events

    def save(self, products):
        _, old = self.load()
        now = int(time())
        with self.db:
            if old:  # the first snapshot is not news
                self.db.executemany("""
                    INSERT INTO catalog_events(created, kind, product_id, title, detail) VALUES (?, ?, ?, ?, ?)
                """, ((now, kind, product.product_id, product.name, detail)
                      for kind, product, detail in self.changes(old, products)))
                self.db.execute("DELETE FROM catalog_events WHERE created<?", (now - 30 * 86400,))
            self.db.execute("""
                INSERT INTO supplier_catalog (singleton, fetched_at, products) VALUES (1, ?, ?)
                ON CONFLICT(singleton) DO UPDATE SET fetched_at=excluded.fetched_at, products=excluded.products
            """, (int(time()), json.dumps([asdict(product) for product in products], ensure_ascii=False)))

    def load(self):
        row = self.db.execute("SELECT fetched_at, products FROM supplier_catalog WHERE singleton=1").fetchone()
        if row is None:
            return None, []
        return row[0], [SupplierProduct(**item) for item in json.loads(row[1])]

    def events(self, limit=200):
        return self.db.execute("""
            SELECT id, created, kind, product_id, title, detail, seen FROM catalog_events ORDER BY id DESC LIMIT ?
        """, (limit,)).fetchall()

    def unseen(self):
        return self.db.execute("SELECT count(*) FROM catalog_events WHERE seen=0").fetchone()[0]

    def mark_seen(self):
        with self.db:
            self.db.execute("UPDATE catalog_events SET seen=1 WHERE seen=0")


def accepts_quantity(product):
    """Accounts sell any number at once, unless the source fixes the number or asks for a term; a product the shop
    hands over by hand sells one by one."""
    rules = product.purchase_requirements
    by_hand = product.product_id.startswith(OWN_PREFIX) and product.available is None
    return (product.group == "account" and not by_hand and not purchase_fields(product)
            and not any(rules.get(rule) for rule in ("quantityFixed", "allowedMonths", "slotMonths")))


def sale_cost(product, *, quantity=None):
    if not product or product.group == "other" or product.currency != "VND":
        return None
    rules = product.purchase_requirements
    fixed = rules.get("quantityFixed", 1)
    quantity = fixed if quantity is None else quantity
    if type(quantity) is not int or quantity < 1 or (quantity != fixed and not accepts_quantity(product)):
        return None
    # The listing has no prices by duration for the separate Business Slot flow.
    if (rules.get("slotMonths") or product.product_id == "slot_chatgpt_business"
            or product.stock < quantity or (product.group == "slot" and quantity != 1)):
        return None
    amount = Decimal(product.amount) * quantity
    return int(amount) if 0 < amount <= 2**63 - 1 and amount == amount.to_integral_value() else None


def purchase_fields(product):
    rules = product.purchase_requirements
    fields = []
    if product.group == "slot" or rules.get("customerEmail"):
        fields.append("customer_email")
    if product.group == "upgrade_account" or rules.get("customerAccounts"):
        fields.append("customer_accounts")
    return fields


def valid_purchase_input(field, value, quantity):
    if field == "customer_email":
        return (isinstance(value, str) and len(value) <= 254 and value.isprintable()
                and bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value)))
    return (field == "customer_accounts" and isinstance(value, list) and len(value) == quantity
            and all(isinstance(item, str) and 1 <= len(item) <= 500 and item.isprintable() for item in value)
            and len(set(value)) == quantity)


def purchase_parameters(product, inputs, *, quantity=None):
    if sale_cost(product, quantity=quantity) is None or set(inputs) != set(purchase_fields(product)):
        return None
    if quantity is None:
        quantity = product.purchase_requirements.get("quantityFixed", 1)
    if not all(valid_purchase_input(field, value, quantity) for field, value in inputs.items()):
        return None
    return {"quantity": quantity, **inputs}


@dataclass(frozen=True)
class Fulfillment:
    state: str
    content: str | None = None
    provider_code: str | None = None
    delay: int = 0
    cost: int | None = None  # VND the source asked for the whole order, when it was read right before buying


# How soon an order a source still works on is asked about again; BankOrders.finish spaces them out when many wait.
PENDING_CHECK_SECONDS = 30


def fulfill_order(key, order, test=False):
    if test:
        return Fulfillment("fulfilled", "Đơn thử nghiệm.")
    if not key:
        return Fulfillment("review")
    if order["state"] == "supplier_pending":
        return check_supplier_order(key, order["provider_code"])
    waiting_for_funds = order["state"] == AWAITING_SUPPLIER_FUNDS
    if waiting_for_funds:
        try:
            if fetch_balance(key) < order["cost"]:
                return Fulfillment(AWAITING_SUPPLIER_FUNDS, delay=120)
        except CatalogError as error:
            return Fulfillment(AWAITING_SUPPLIER_FUNDS, delay=max(120, error.retry_after))
    stored = json.loads(order.get("purchase_data", "{}")) or {"quantity": 1}
    quantity = stored["quantity"]
    inputs = {key: stored[key] for key in ("customer_email", "customer_accounts") if key in stored}
    first_attempt = order["attempts"] == 1
    if first_attempt or waiting_for_funds:
        try:
            fresh = fetch_products(key)
        except CatalogError as error:
            if waiting_for_funds:
                return Fulfillment(AWAITING_SUPPLIER_FUNDS, delay=max(120, error.retry_after))
            return Fulfillment("queued", delay=45)
        offer = next((item for item in fresh if item.product_id == order["product_id"]), None)
        if sale_cost(offer, quantity=quantity) != order["cost"] or purchase_parameters(offer, inputs, quantity=quantity) != stored:
            return Fulfillment("rejected")
    payload = {"key": key, "product_id": order["product_id"], **stored}
    request = Request(PRODUCTS_URL.removesuffix("/products") + "/purchase",
                      data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json", "Accept": "application/json",
                               "Idempotency-Key": order["order_id"]})
    result, unanswered = None, Fulfillment("sending", delay=45)
    try:
        with build_opener(NoRedirect()).open(request, timeout=60) as response:
            result = json.loads(response.read(192_000))
    except HTTPError as error:
        with error:
            try:
                answer = json.loads(error.read(16_384))
                refused = answer.get("success") is False
                reason = f"{answer.get('code') or ''} {answer.get('message') or ''}".strip()
            except (OSError, ValueError, AttributeError):
                refused, reason = False, ""
            LOG.warning("Nguồn trả HTTP %s cho lệnh mua %s lần %s: %s", error.code, order["order_id"], order["attempts"],
                        re.sub(r"\S+@\S+", "<email>", reason)[:200])
            delay = error.headers.get("Retry-After", "")
            if (first_attempt or waiting_for_funds) and error.code in {400, 401, 404} and refused:
                unanswered = Fulfillment("rejected")
            elif re.fullmatch(r"[0-9]{1,8}", delay):
                unanswered = Fulfillment("sending", delay=max(30, int(delay)))
    except (URLError, ValueError, OSError) as error:
        LOG.warning("Nguồn không trả lời lệnh mua %s lần %s (%s)", order["order_id"], order["attempts"], type(error).__name__)
    if not isinstance(result, dict) or result.get("success") is not True or not isinstance(result.get("order"), dict):
        # By the third try every other shop's purchase of that minute has its code on record. Goods sent back as
        # accounts are not in the order list, so only an order made for the buyer's own email or account is looked for.
        return inputs and order["attempts"] > 2 and find_lost_order(key, order, quantity, unanswered.delay) or unanswered
    purchased = result["order"]
    code = purchased.get("orderCode")
    code = code if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", code) else None
    if purchased.get("status") in SUPPLIER_CANCELLED:
        return Fulfillment("rejected", provider_code=code)
    if purchased.get("status") == "paid" and inputs and code:
        return Fulfillment("supplier_pending", provider_code=code, delay=PENDING_CHECK_SECONDS)
    if purchased.get("status") == "completed" and inputs and not result.get("delivery"):
        return Fulfillment("fulfilled", provider_code=code)
    delivery = result.get("delivery")
    accounts = delivery.get("accounts") if isinstance(delivery, dict) else None
    if (purchased.get("status") != "completed" or not isinstance(accounts, list) or len(accounts) < quantity
            or not all(isinstance(account, dict) for account in accounts)):
        return Fulfillment("review", provider_code=code)
    labels = {"user": "Tài khoản / mã", "password": "Mật khẩu", "verifyEmail": "Email xác minh",
              "expiryText": "Hạn dùng", "otherInfo": "Thông tin giao hàng"}
    reports = ["\n".join(label + ": " + value.strip() for field, label in labels.items()
                         if isinstance(value := account.get(field), str) and value.strip()) for account in accounts]
    reports = [report for report in reports if report]
    if len(reports) < quantity:
        return Fulfillment("review", provider_code=code)
    return Fulfillment("fulfilled", "\n\n".join(reports), code)


def find_lost_order(key, order, quantity, delay):
    """The outcome of an order whose purchase the source took without its answer reaching us, found in the source's list
    of latest orders; None when the source has no such order. Taken only when a single order fits that no other shop
    order has (order["taken"]: their codes); in doubt the order stays as it is, and a person checks it in the end."""
    unsure, since = Fulfillment("sending", delay=max(60, delay)), order["confirmed_at"] - 60
    request = Request(PRODUCTS_URL.removesuffix("/products") + "/orders", headers={"Accept": "application/json", "x-buyer-key": key})
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            result = json.loads(response.read(400_000))
        rows = [(datetime.fromisoformat(row["createdAt"].replace("Z", "+00:00")).timestamp(), row) for row in result["orders"]]
        found = [(row["orderCode"], row["quantity"], row["payment"]["amount"]) for created, row in rows
                 if created >= since and row["productName"] == order["source_name"] and row["orderCode"] not in order["taken"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return unsure
    if len(found) == 1 and found[0][1:] == (quantity, order["cost"]):
        LOG.warning("Tìm lại được đơn nguồn %s cho %s", found[0][0], order["order_id"])
        return Fulfillment("supplier_pending", provider_code=found[0][0])
    # an empty search says "no order" only when the list reaches back to the purchase
    return None if not found and any(created < since for created, _ in rows) else unsure


def check_supplier_order(key, code):
    url = PRODUCTS_URL.removesuffix("/products") + "/orders?" + urlencode({"orderCode": code})
    request = Request(url, headers={"Accept": "application/json", "x-buyer-key": key})
    delay = PENDING_CHECK_SECONDS
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            result = json.loads(response.read(80_000))
    except HTTPError as error:
        with error:
            retry = error.headers.get("Retry-After", "")
            if re.fullmatch(r"[0-9]{1,8}", retry):
                delay = max(delay, int(retry))
        return Fulfillment("supplier_pending", provider_code=code, delay=delay)
    except (URLError, OSError, ValueError):
        return Fulfillment("supplier_pending", provider_code=code, delay=delay)
    orders = result.get("orders") if isinstance(result, dict) and result.get("success") is True else None
    if isinstance(orders, list) and len(orders) == 1 and isinstance(row := orders[0], dict) and row.get("orderCode") == code:
        if row.get("status") == "completed":
            return Fulfillment("fulfilled", provider_code=code)
        if row.get("status") in SUPPLIER_CANCELLED:
            return Fulfillment("rejected", provider_code=code)
    return Fulfillment("supplier_pending", provider_code=code, delay=delay)
