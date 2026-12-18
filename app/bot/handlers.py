import json
import logging
import re
import sqlite3
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from html import escape
from http.client import HTTPException, HTTPSConnection, RemoteDisconnected
import threading
from time import monotonic, sleep, time
from uuid import uuid4

from app.bot.i18n import EN_ORDER_STATES, EN_TOPUP_STATES, LANGUAGES, MESSAGES, translator
from app.bot.navigation import (
    BRAND_KEYS, BRAND_MARKERS, BRANDS, brand_sort_key, gemini_button, listing_brands, listing_label, product_brand,
    search_text,
)
from app.config import APP_DIR
from app.services.market import Market
from app.services.payments.binance import (
    BINANCE_CHANNELS, USDT_UNIT, BinanceError, binance_transfer_for, usdt_label, usdt_units,
)
from app.services.payments.sepay import SepayError
from app.services.payments.sepay_orders import (
    MAX_TOPUP, QUOTE_SECONDS, STATES, TOPUP_STATES, VN_TIME,
    SupplierFundsUnavailable, fetch_qr_image, qr_details, shop_price, source_cost, transfer_for,
)
from app.services.supplier import (
    GROUPS, MARKET_PREFIX, OWN_PREFIX, CatalogError, Fulfillment, SupplierProduct, accepts_quantity, fetch_balance, fetch_products,
    format_stock, fulfill_order, purchase_fields, purchase_parameters, source_ref, valid_purchase_input,
)


BRAND_ICON_FILE = APP_DIR / "assets" / "brand-icons.json"
SKU = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ORDER_ID = re.compile(r"[a-f0-9]{32}")
LOG = logging.getLogger("shop")
TOPUP_ID = re.compile(r"TMSW[0-9A-F]{12}")
PAYMENT_CHOICE = re.compile(r"([a-f0-9]{24}):([1-9][0-9]{0,18})(?::([1-9][0-9]{0,9}))?")
SOURCE_PAGE = re.compile(r"[0-9]{1,6}")
SEARCH_TERM = re.compile(r"[a-z0-9][a-z0-9 ]{0,39}")
CATALOG_BUTTON_LIMIT = 100
CATALOG_MARKUP_BUDGET = 6000
CATALOG_SEND_INTERVAL = 1.05
CATALOG_FRESH_SECONDS = 60
ADMIN_HELP = (
    "/sync — Đồng bộ danh mục\n"
    "/sepay — Đối soát tiền vào SePay\n"
    "/sepay qr — Xem QR tài khoản nhận tiền đã liên kết"
)
STARS_ADMIN_HELP = (
    "/product SKU | Giá Stars | Tên sản phẩm | Nhóm — Tạo hoặc cập nhật, nhóm có thể bỏ trống\n"
    "/restock SKU — Nhập kho, mỗi mã ở một dòng bên dưới lệnh\n"
    "/announce SKU — Đăng sản phẩm lên kênh\n"
    "/hide SKU — Ẩn sản phẩm\n"
    "/refund MA_DON — Yêu cầu hoàn Stars cho một đơn\n"
)
STARS_COMMANDS = {"/product", "/restock", "/announce", "/hide", "/refund"}


class TelegramError(Exception):
    def __init__(self, code, description, retry_after=0):
        self.code = code
        self.description = description
        self.retry_after = retry_after
        super().__init__(f"Telegram API ({code})")


class Telegram:
    def __init__(self, settings):
        environment = "test/" if settings.test else ""
        self.path = f"/bot{settings.token}/{environment}"
        # One kept-alive connection per thread: a new TLS handshake to Telegram costs most of a call.
        self.local = threading.local()

    def post(self, method, content, content_type, timeout):
        for attempt in range(2):
            connection = getattr(self.local, "connection", None)
            reused = connection is not None
            if connection is None:
                connection = self.local.connection = HTTPSConnection("api.telegram.org", timeout=timeout)
            elif connection.sock is not None:
                connection.sock.settimeout(timeout)
            connection.timeout = timeout
            try:
                connection.request("POST", self.path + method, content, {"Content-Type": content_type})
                response = connection.getresponse()
                return response.status, response.read()
            except (HTTPException, OSError) as error:
                connection.close()
                self.local.connection = None
                # Only an idle connection the server already closed is safe to resend on.
                stale = isinstance(error, (RemoteDisconnected, BrokenPipeError, ConnectionResetError))
                if not (reused and stale and attempt == 0):
                    raise TelegramError(0, "Mất kết nối với Telegram") from None

    def call(self, method, *, request_timeout=5, **params):
        attachment = next((key for key in ("photo", "document") if isinstance(params.get(key), bytes)), None)
        if attachment:
            boundary = "tms_" + uuid4().hex
            chunks = []
            for key, value in params.items():
                header = f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"'
                if key == attachment:
                    header += ('; filename="vietqr.png"\r\nContent-Type: image/png' if key == "photo"
                               else '; filename="thong-tin-giao-hang.txt"\r\nContent-Type: text/plain; charset=utf-8')
                    data = value
                else:
                    data = (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).encode("utf-8")
                chunks.extend((header.encode(), b"\r\n\r\n", data, b"\r\n"))
            chunks.append(f"--{boundary}--\r\n".encode())
            content = b"".join(chunks)
            content_type = f"multipart/form-data; boundary={boundary}"
        else:
            content = json.dumps(params, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        status, body = self.post(method, content, content_type, request_timeout)
        try:
            result = json.loads(body)
        except ValueError:
            raise TelegramError(status if status != 200 else 0, "Phản hồi HTTP không hợp lệ") from None
        if not result.get("ok"):
            raise TelegramError(result.get("error_code", 0), result.get("description", ""),
                                result.get("parameters", {}).get("retry_after", 0))
        return result["result"]


def vnd(amount):
    return f"{amount:,}".replace(",", ".") + " ₫"


def keyboard(*rows):
    return {"inline_keyboard": list(rows)}


def button(text, action, *, icon=None):
    entry = {"text": text, "callback_data": action}
    if icon:
        entry["icon_custom_emoji_id"] = icon
    return entry


def load_icon_ids(section, *, keys=None):
    try:
        config = json.loads(BRAND_ICON_FILE.read_text(encoding="utf-8"))
        return {key: icon for key, icon in config.get(section, {}).items()
                if (keys is None or key in keys) and isinstance(icon, str) and re.fullmatch(r"[0-9]{1,20}", icon)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        LOG.warning("Không đọc được cấu hình emoji.")
        return {}


def can_use_button_logos(api, identity, admins):
    if len(identity.get("active_usernames") or []) > 1:
        return True
    if len(admins) != 1:
        return False
    admin, = admins
    try:
        member = api.call("getChatMember", chat_id=admin, user_id=admin)
        return member.get("user", {}).get("is_premium", False)
    except TelegramError:
        return False


def parse_source_listing(value):
    parts = value.split(":", 3)
    if len(parts) != 4:
        return None
    view, page, stock, key = parts
    if not SOURCE_PAGE.fullmatch(page) or stock not in {"0", "1"}:
        return None
    valid = ((view == "b" and key in BRANDS) or (view == "t" and (key in GROUPS or key == "all"))
             or (view == "f" and key == "all") or (view == "q" and SEARCH_TERM.fullmatch(key)))
    return (view, key) if valid else None


@dataclass
class CatalogDelivery:
    messages: deque
    next_at: float


@dataclass
class PurchaseDraft:
    token: str
    product: SupplierProduct
    price: int
    method: str | None
    checkout_message: int | None
    expires: float
    inputs: dict
    prompt_id: int | None = None
    quantity: int | None = None


@dataclass
class CatalogMessage:
    heading: str
    rows: list
    footer: list
    offset: int
    total: int
    message_id: int | None = None

    def text(self):
        count = sum(map(len, self.rows))
        if count == self.total:
            return self.heading
        return f"{self.heading}\n{self.offset + 1}–{self.offset + count} / {self.total}"

    def split(self):
        middle = len(self.rows) // 2
        first, second = self.rows[:middle], self.rows[middle:]
        next_offset = self.offset + sum(map(len, first))
        return (
            CatalogMessage(self.heading, first, self.footer, self.offset, self.total, self.message_id),
            CatalogMessage(self.heading, second, self.footer, next_offset, self.total),
        )


def catalog_row_size(row):
    return 12 + sum(16 + len(part["text"].encode()) + len(part["callback_data"].encode())
                    + (25 + len(part["icon_custom_emoji_id"]) if "icon_custom_emoji_id" in part else 0)
                    for part in row)


def catalog_markup_too_long(error, message):
    return error.code == 400 and "reply markup is too long" in error.description.lower() and len(message.rows) > 1


class CatalogSync:
    def __init__(self, catalog, executor, key, seconds):
        self.catalog = catalog
        self.executor = executor
        self.configure(key, seconds)

    def configure(self, key, seconds):
        self.key = key
        self.seconds = seconds
        self.future = None
        self.next_run = 0
        self.retry_until = 0
        self.refresh_after = 0
        self.notify_chat = None
        self.paused = False

    def request(self, chat):
        if not self.key:
            return "Điền khóa API danh mục rồi khởi động lại bot để đồng bộ."
        if self.future is not None:
            self.notify_chat = chat
            return "Danh mục đang được đồng bộ."
        if monotonic() < self.retry_until:
            return "API đang giới hạn lượt gọi. Giữ nguyên danh mục hiện tại trong thời gian chờ."
        self.notify_chat = chat
        self.future = self.executor.submit(fetch_products, self.key)
        return "Đang đồng bộ danh mục…"

    def tick(self):
        if self.future is None:
            if self.key and self.seconds and not self.paused and monotonic() >= self.next_run:
                self.request(None)
            return None
        if not self.future.done():
            return None
        try:
            products = self.future.result()
            self.catalog.save(products)
            status = f"Đã cập nhật {len(products)} sản phẩm."
            self.paused = False
        except CatalogError as error:
            status = str(error)
            self.retry_until = monotonic() + error.retry_after
            self.paused = error.credentials_invalid
            LOG.warning("Lỗi đồng bộ danh mục: %s", status)
        self.next_run = max(monotonic() + self.seconds, self.retry_until)
        chat = self.notify_chat
        self.future = None
        self.notify_chat = None
        return (chat, status) if chat is not None else None

    def request_refresh(self):
        if self.future is not None:
            return True
        now = monotonic()
        if not self.key or self.paused or now < max(self.retry_until, self.refresh_after):
            return False
        self.refresh_after = now + 10
        self.request(None)
        return True

    def checkout_snapshot(self):
        fetched, products = self.catalog.load()
        if fetched and time() - fetched <= CATALOG_FRESH_SECONDS:
            return fetched, products
        if self.future is not None or self.paused or monotonic() < self.retry_until:
            raise CatalogError("Chưa thể cập nhật danh mục để kiểm tra giá.")
        try:
            products = fetch_products(self.key)
        except CatalogError as error:
            self.retry_until = monotonic() + max(10, error.retry_after)
            self.paused = error.credentials_invalid
            raise
        self.catalog.save(products)
        self.next_run = monotonic() + self.seconds
        return int(time()), products


class ShopBot:
    def __init__(self, api, store, settings, username, sync=None, *,
                 brand_icons=None, menu_icons=None, executor=None, bank_orders=None):
        self.api = api
        self.store = store
        self.settings = settings
        self.username = username
        self.sync = sync
        self.brand_icons = brand_icons or {}
        self.own_brands = {}  # own or market product id -> brand key its seller chose, refreshed by source_stock
        self.market = Market(settings.market_db) if settings.market_db and settings.market_account else None
        self.menu_icons = menu_icons or {}
        self.catalog_deliveries = {}
        self.catalog_refreshes = {}
        self.executor = executor
        self.sepay_lookup = None
        self.bank_orders = bank_orders
        self.bank_job = None
        self.topup_prompts = {}
        self.crypto_topup_prompts = {}
        self.purchase_drafts = {}
        self.balance_retry_after = 0
        self.warranty_prompts = {}
        self.broadcast_retry_at = 0
        self.extras_at = 0

    def send(self, chat, text, **params):
        return self.api.call("sendMessage", chat_id=chat, text=text,
                             link_preview_options={"is_disabled": True}, **params)

    def notify_admins(self, text, photo=None):
        for admin in self.settings.admin_ids:
            try:
                if photo:
                    self.api.call("sendPhoto", chat_id=admin, photo=photo, caption=text[:1024])
                else:
                    self.send(admin, text)
            except TelegramError as error:
                LOG.warning("Chưa báo được cho quản trị viên (%s)", error.code)

    def show(self, chat, text, rows, message_id=None, **params):
        if message_id is None:
            self.send(chat, text, reply_markup=keyboard(*rows), **params)
            return
        try:
            self.api.call("editMessageText", chat_id=chat, message_id=message_id, text=text,
                          reply_markup=keyboard(*rows), link_preview_options={"is_disabled": True}, **params)
        except TelegramError as error:
            if "message is not modified" not in error.description.lower():
                raise

    def language_menu(self, chat, message_id=None):
        current = self.store.language(chat)
        t = translator(current)
        rows = [[button(f"{'✓ ' if code == current else ''}{label}", f"lang:{code}")]
                for code, label in LANGUAGES.items()]
        rows.append([button(t("menu"), "home")])
        self.show(chat, f"<b>{t('select_language')}</b>", rows, message_id, parse_mode="HTML")

    def home(self, chat, message_id=None, *, language_changed=False):
        t = translator(self.store.language(chat))

        def menu_button(key, action=None, *, url=None):
            text = t(key)
            icon = self.menu_icons.get(key)
            label = text.partition(" ")[2] if icon else text
            if url:
                entry = {"text": label, "url": url}
                if icon:
                    entry["icon_custom_emoji_id"] = icon
                return entry
            return button(label, action, icon=icon)

        help_buttons = [menu_button("warranty", "warranty")]
        if self.settings.support_username:
            help_buttons.insert(0, menu_button("support", url=f"https://t.me/{self.settings.support_username}"))
        rows = [
            [menu_button("shop", "shop:0")],
            [menu_button("profile", "profile"), menu_button("orders", "orders")],
            help_buttons,
            [menu_button("language", "lang")],
        ]
        if self.bank_orders:
            rows.insert(1, [menu_button("wallet", "wallet")])
        if chat in self.settings.admin_ids:
            rows.append([menu_button("sepay_admin", "sepay")])
        text = f"{self.menu_emoji('shop', '🛍')} <b>{escape(self.settings.shop_name)}</b>"
        if self.settings.welcome:
            text += "\n\n" + escape(self.settings.welcome)
        if language_changed:
            text += f"\n\n{t('language_saved')}"
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def menu_emoji(self, key, fallback):
        icon = self.menu_icons.get(key)
        return f'<tg-emoji emoji-id="{icon}">{fallback}</tg-emoji>' if icon else fallback

    def show_catalog_message(self, chat, message):
        footer = [
            [{**entry, "callback_data": entry["callback_data"].replace(":0:0:", f":{message.offset}:0:", 1)}
             if entry["callback_data"].startswith("rs:") else entry for entry in row]
            for row in message.footer
        ]
        self.show(chat, message.text(), message.rows + footer, message.message_id, parse_mode="HTML")

    def deliver_catalog(self, chat, text, rows, footer, message_id=None, *, split_on_size=True, refresh_offset=None):
        limit = CATALOG_BUTTON_LIMIT - sum(map(len, footer))
        budget = CATALOG_MARKUP_BUDGET - sum(map(catalog_row_size, footer)) if split_on_size else float("inf")
        batches = [[]]
        count = 0
        size = 0
        for row in rows:
            row_size = catalog_row_size(row)
            if batches[-1] and (count + len(row) > limit or size + row_size > budget):
                batches.append([])
                count = 0
                size = 0
            batches[-1].append(row)
            count += len(row)
            size += row_size
        messages = deque()
        sent_count = 0
        total = sum(map(len, rows))
        for batch in batches:
            messages.append(CatalogMessage(text, batch, footer, sent_count, total))
            sent_count += sum(map(len, batch))
        if refresh_offset is not None:
            selected = next(message for message in reversed(messages) if message.offset <= refresh_offset)
            messages = deque([selected])
        delay = CATALOG_SEND_INTERVAL
        first = replace(messages.popleft(), message_id=message_id)
        try:
            self.show_catalog_message(chat, first)
        except TelegramError as error:
            if catalog_markup_too_long(error, first):
                messages.extendleft(reversed(first.split()))
            elif error.code == 429:
                messages.appendleft(first)
                delay = max(delay, error.retry_after)
            else:
                raise
        if messages:
            if chat in self.catalog_deliveries:
                self.catalog_deliveries[chat].messages.extend(messages)
            else:
                self.catalog_deliveries[chat] = CatalogDelivery(messages, monotonic() + delay)

    def process_catalog_work(self):
        if not self.catalog_deliveries:
            return False
        chat, delivery = min(self.catalog_deliveries.items(), key=lambda item: item[1].next_at)
        if monotonic() < delivery.next_at:
            return True
        message = delivery.messages[0]
        try:
            self.show_catalog_message(chat, message)
        except TelegramError as error:
            if catalog_markup_too_long(error, message):
                delivery.messages.popleft()
                delivery.messages.extendleft(reversed(message.split()))
                delivery.next_at = monotonic()
            elif error.code == 429 or not error.code or error.code >= 500:
                delivery.next_at = monotonic() + max(2, error.retry_after)
            else:
                LOG.warning("Không gửi được danh mục (%s)", error.code)
                del self.catalog_deliveries[chat]
        else:
            delivery.messages.popleft()
            delivery.next_at = monotonic() + CATALOG_SEND_INTERVAL
            if not delivery.messages:
                del self.catalog_deliveries[chat]
        return bool(self.catalog_deliveries)

    def refresh_source_listing(self, chat, message_id, listing, offset):
        if self.sync is None:
            return
        fetched, _ = self.sync.catalog.load()
        if fetched and time() - fetched <= CATALOG_FRESH_SECONDS:
            self.source_listing(chat, *listing, message_id=message_id, refresh_offset=offset)
        elif self.sync.request_refresh():
            self.catalog_refreshes[chat, message_id] = (listing, offset, fetched)
        else:
            self.source_listing(chat, *listing, message_id=message_id, refresh_offset=offset, refresh_failed=True)

    def process_catalog_sync(self):
        if self.sync is None:
            return
        notice = self.sync.tick()
        if notice:
            self.send(*notice)
        if self.sync.future is not None or not self.catalog_refreshes:
            return
        fetched, _ = self.sync.catalog.load()
        refreshes, self.catalog_refreshes = self.catalog_refreshes, {}
        for (chat, message_id), (listing, offset, previous) in refreshes.items():
            try:
                self.source_listing(chat, *listing, message_id=message_id,
                                    refresh_offset=offset, refresh_failed=fetched == previous)
            except TelegramError as error:
                LOG.warning("Không cập nhật được tin nhắn danh mục (%s)", error.code)

    def catalog_groups(self, chat, message_id=None):
        local = self.store.products(limit=-1, in_stock=True)
        if self.sync and (not local or self.bank_orders):
            self.source_catalog(chat, message_id)
            return
        category_ids = {product["category_id"] for product in local}
        categories = [row for row in self.store.categories() if row["id"] in category_ids]
        if not categories:
            self.catalog(chat, message_id=message_id)
            return
        t = translator(self.store.language(chat))
        buttons = [button(row["name"], f"category:{row['id']}:0") for row in categories]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        footer = [[button(t("local_all"), "all:0")]]
        if self.sync:
            footer.append([button(t("supplier_products"), "sourceopen")])
        footer.append([button(t("menu"), "home")])
        self.deliver_catalog(chat, t("local_groups"), rows, footer, message_id)

    def catalog(self, chat, message_id=None, category_id=None):
        t = translator(self.store.language(chat))
        products = self.store.products(category_id=category_id, limit=-1, in_stock=True)
        rows = []
        for product in products:
            icon = self.brand_icons.get(product_brand(product["name"]))
            label = f"{product['name']} · {product['price']} ⭐ · 📦 {product['stock']}"
            rows.append([button(label, f"item:{product['sku']}", icon=icon)])
        footer = []
        if self.store.categories():
            footer.append([button(t("groups_back"), "shop:0")])
        elif self.sync:
            footer.append([button(t("supplier_products"), "sourceopen")])
        footer.append([button(t("menu"), "home")])
        text = t("choose_product" if products else "empty_category")
        self.deliver_catalog(chat, text, rows, footer, message_id)

    def source_stock(self, snapshot=None):
        fetched, catalog = self.sync.catalog.load() if snapshot is None else snapshot
        # With a market, only show source products explicitly selected by this shop.
        products = [] if self.market else catalog
        offers = self.bank_orders.offers() if self.bank_orders else {}
        if self.bank_orders:
            # The shop's own stock sells the same way as the source catalog, priced in VND.
            own = self.store.products(limit=-1, in_stock=True)
            # A slot product has no inventory: the buyer leaves an email and the shop hands it over by hand.
            products = products + [SupplierProduct(OWN_PREFIX + row["sku"], row["name"], row["kind"], str(row["price"]),
                                                   "VND", None if row["kind"] == "slot" else row["stock"], row["description"])
                                   for row in own]
            self.own_brands = {OWN_PREFIX + row["sku"]: BRAND_KEYS[row["category"]]
                               for row in own if row["category"] in BRAND_KEYS}
            if self.market:
                # Other sellers' stock taken from the market: the price is what the market charges this shop.
                # A shop price under the seller's minimum keeps the product out of the bot.
                listings = self.market.products(self.settings.market_account, catalog, direct=self.settings.canboso_direct)
                market = [(product, listing) for product, listing in listings
                          if (offer := offers.get(product.product_id)) and (offer["sale_price"] or 0) >= listing["min_price"]]
                products = products + [product for product, _ in market]
                self.own_brands |= {product.product_id: BRAND_KEYS[listing["category"]]
                                    for product, listing in market if listing["category"] in BRAND_KEYS}
        available = []
        for product in products:
            count = product.stock
            offer = offers.get(product.product_id)
            if count > 0 and (offer or product.product_id.startswith(OWN_PREFIX)):
                count = self.bank_orders.remaining(product, offer)
            if count >= product.purchase_requirements.get("quantityFixed", 1):
                available.append((product, count))
        return fetched, available

    def item_brands(self, item):
        """Brand keys a product is listed under: the shop's chosen category, else guessed from the name."""
        brand = self.own_brands.get(item.product_id)
        return (brand,) if brand else listing_brands(item.name)

    def source_catalog(self, chat, message_id=None, *, by_type=False):
        if self.sync is None:
            return
        t = translator(self.store.language(chat))
        self.catalog_deliveries.pop(chat, None)
        fetched, stock = self.source_stock()
        products = [product for product, _ in stock]
        if by_type:
            kinds = {product.group for product in products}
            rows = [[button(t(f"group_{key}"), f"sl:t:0:0:{key}")] for key in GROUPS if key in kinds]
            if products:
                rows.append([button(t("all_products"), "sl:t:0:0:all")])
            rows.append([button(t("by_brand"), "source")])
            self.show(chat, f"<b>{t('product_types')}</b>", rows, message_id, parse_mode="HTML")
            return
        # The shop's folder order from the web admin comes first; brands it did not place follow in the usual order.
        order = (self.store.settings().get("brand_order") or "").split(",")
        brands = sorted({brand for product in products for brand in self.item_brands(product)},
                        key=lambda key: (order.index(key) if key in order else len(order), brand_sort_key(key)))
        brand_buttons = []
        for key in brands:
            title = t("group_other") if key == "other" else BRANDS[key]
            icon = self.brand_icons.get(key)
            if not icon:
                title = f"{BRAND_MARKERS.get(key, '🔹')} {title}"
            brand_buttons.append(button(title, f"b:{key}", icon=icon))
        rows = [brand_buttons[index:index + 3] for index in range(0, len(brand_buttons), 3)]
        footer = []
        if products:
            footer.append([button(t("search"), "sourcefind"), button(t("by_type"), "sourcetypes")])
        if not self.bank_orders and self.store.products(limit=1, in_stock=True):
            footer.append([button(t("local_stock"), "shop:0")])
        final_row = [button(t("menu"), "home")]
        if chat in self.settings.admin_ids:
            final_row.append(button(t("sync"), "sync"))
        footer.append(final_row)
        # Featured products sit under the brands, one button each.
        featured = self.featured_stock(stock)
        offers = self.bank_orders.offers() if featured else {}
        # A catalog split over several messages cannot be edited in place, so the detail then opens a new one.
        back = ":source" if sum(map(len, rows + footer)) + len(featured) <= CATALOG_BUTTON_LIMIT else ""
        rows += [[self.product_button(item, count, offers.get(item.product_id), f"si:{source_ref(item.product_id)}{back}")]
                 for item, count in featured]
        if fetched is None:
            text = t("catalog_empty")
        else:
            updated = datetime.fromtimestamp(fetched, timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M")
            text = t("catalog_summary", count=len(products), brands=len(brands), updated=updated)
        self.deliver_catalog(chat, text, rows, footer, message_id, split_on_size=False)

    def featured_stock(self, stock):
        """The featured entries of the stock, in the order the shop set."""
        position = {product_id: index for index, product_id in enumerate(self.bank_orders.featured())} if self.bank_orders else {}
        return sorted((entry for entry in stock if entry[0].product_id in position), key=lambda entry: position[entry[0].product_id])

    def product_button(self, item, count, offer, callback, *, gemini=False):
        """A product in a catalog list: its name, the unit price the buyer pays and the stock left."""
        # A shop price replaces the source amount only when one is set, so multi-unit packs keep their unit price.
        custom = offer["sale_price"] if offer and shop_price(item, offer) is not None else None
        label = replace(item, amount=str(custom)).compact_price() if custom else item.compact_price()
        return button(f"{listing_label(item.name, gemini=gemini)} | {label} | 📦 {format_stock(count)}", callback,
                      icon=self.brand_icons.get(self.item_brands(item)[0]))

    def source_listing(self, chat, view, key, message_id=None, *, refresh_offset=None, refresh_failed=False):
        if self.sync is None:
            return
        t = translator(self.store.language(chat))
        if refresh_offset is None:
            self.catalog_deliveries.pop(chat, None)
        _, stock = self.source_stock()
        if view == "b":
            results = [entry for entry in stock if key in self.item_brands(entry[0])]
            if key == "gemini":
                results.sort(key=lambda entry: gemini_button(entry[0].name)[0])
            heading, back = (t("group_other") if key == "other" else BRANDS[key]), "source"
        elif view == "t":
            results = stock if key == "all" else [entry for entry in stock if entry[0].group == key]
            heading = t("all_products" if key == "all" else f"group_{key}")
            back = "source" if key == "all" else "sourcetypes"
        elif view == "f":
            results = self.featured_stock(stock)
            heading, back = t("featured"), "source"
        else:
            terms = key.split()
            results = []
            for item, count in stock:
                haystack = search_text(f"{item.name} {BRANDS[self.item_brands(item)[0]]}")
                if all(term in haystack for term in terms):
                    results.append((item, count))
            heading, back = t("search_results", query=key), "source"
        footer = [button(t("catalog_back"), back)]
        if view == "q":
            footer.append(button(t("search_again"), "sourcefind"))
        refresh_icon = self.menu_icons.get("refresh")
        refresh = button(t("refresh_products") if refresh_icon else f"🔄 {t('refresh_products')}",
                         f"rs:{view}:0:0:{key}", icon=refresh_icon)
        footer_rows = [footer, [refresh]]
        offers = self.bank_orders.offers() if self.bank_orders else {}
        rows = []
        for item, count in results:
            detail = f"si:{source_ref(item.product_id)}"
            return_path = f"sl:{view}:0:0:{key}"
            if len(f"{detail}:{return_path}") <= 64:
                detail = f"{detail}:{return_path}"
            rows.append([self.product_button(item, count, offers.get(item.product_id), detail,
                                             gemini=view == "b" and key == "gemini")])
        multi_message = (len(rows) + sum(map(len, footer_rows)) > CATALOG_BUTTON_LIMIT
                         or sum(map(catalog_row_size, rows + footer_rows)) > CATALOG_MARKUP_BUDGET)
        if multi_message:
            footer[0] = button(t("catalog_back"), f"{back}new")
            for row in rows:
                row[0]["callback_data"] = row[0]["callback_data"].split(":sl:", 1)[0]
        stock_icon = self.menu_emoji("stock", "📊") + " " if self.menu_icons.get("stock") else ""
        text = f"<b>{escape(heading)}</b>\n{stock_icon}{t('items_in_stock', count=len(results))}"
        if not results:
            text += f"\n\n{t('no_results')}"
        if refresh_failed:
            text += f"\n{t('refresh_products_unavailable')}"
        self.deliver_catalog(chat, text, rows, footer_rows, message_id, refresh_offset=refresh_offset)

    def source_detail(self, chat, reference, back="source", message_id=None, *, expanded=False, prompt_quantity=True):
        if self.sync is None:
            return
        language = self.store.language(chat)
        t = translator(language)
        _, stock = self.source_stock()
        rows = [[button(t("back"), back)]]
        selected = next((entry for entry in stock if source_ref(entry[0].product_id) == reference), None)
        if selected is None:
            self.show(chat, t("sold_out"), rows, message_id)
            return
        product, count = selected
        price = self.bank_orders.price(product, buyer=chat) if self.bank_orders else None
        choose_quantity = price is not None and accepts_quantity(product)
        stock_text = format_stock(count)
        detail = (t("price_stock", price=vnd(price), stock=stock_text) if price is not None else
                  t("supplier_price_stock", price=product.price_label(), stock=stock_text))
        text = f"<b>{escape(product.name)}</b>\n{t(f'group_{product.group}')}\n\n{detail}"
        promotions = product.promotion_labels(language=language)
        if promotions:
            text += f"\n\n<b>{t('promotions')}</b>\n" + "\n".join(f"• {escape(label)}" for label in promotions[:8])
        requirements = product.requirement_labels(language=language)
        if requirements:
            text += f"\n\n<b>{t('requirements')}</b>\n" + "\n".join(f"• {escape(label)}" for label in requirements)
        description = product.description
        if len(description) > 240:
            action = "sx" if expanded else "sd"
            label = t("collapse_description" if expanded else "full_description")
            rows.insert(0, [button(label, f"{action}:{reference}:{back}")])
            if not expanded:
                description = description[:239].rstrip() + "…"
        if description:
            text += f"\n\n{escape(description)}"
        if choose_quantity:
            rows.insert(0, [button(t("buy_quantity"), f"sq:{reference}")])
        elif price is not None:
            rows[:0] = [[button(f"{t('buy_now')} · {vnd(price)}", f"qp:{reference}:{price}")],
                        [button(t("buy_wallet"), f"wc:{reference}:{price}")]]
        elif self.bank_orders:
            rows.insert(0, [button(t("buy_now"), f"sc:{reference}")])
        self.show(chat, text, rows, message_id, parse_mode="HTML")
        if choose_quantity and prompt_quantity and not expanded:
            draft = self.start_purchase_draft(chat, product, price)
            self.prompt_purchase_quantity(chat, draft, count)

    def prompt_purchase_quantity(self, chat, draft, stock, *, invalid=False):
        t = translator(self.store.language(chat))
        stock = format_stock(stock)
        text = t("quantity_prompt", name=draft.product.name, price=vnd(draft.price), stock=stock)
        if invalid:
            text = f"{t('quantity_invalid', stock=stock)}\n\n{text}"
        result = self.send(chat, text, reply_markup={"force_reply": True, "input_field_placeholder": t("quantity")})
        draft.prompt_id = result["message_id"]

    def market_shortfall(self, chat, product, quantity, t):
        # Don't invite a customer to top up when only the seller can resolve the shortage.
        # The final checkout still checks fresh balances and pending reservations.
        if not product.product_id.startswith(MARKET_PREFIX):
            return False
        if self.settings.canboso_direct and self.market and self.market.source_listing(product.product_id):
            return False
        cost = source_cost(product, quantity)
        balance = self.market.balance(self.settings.market_account) if self.market else 0
        if cost is None or balance >= cost:
            return False
        if chat in self.settings.admin_ids:
            self.send(chat, t("market_short_admin", balance=vnd(balance), cost=vnd(cost), gap=vnd(cost - balance)),
                      protect_content=True)
        else:
            self.send(chat, t("market_short_customer"))
        return True

    def accept_purchase_quantity(self, chat, draft, text):
        t = translator(self.store.language(chat))
        reference = source_ref(draft.product.product_id)
        _, stock = self.source_stock()
        selected = next((entry for entry in stock if entry[0].product_id == draft.product.product_id), None)
        if selected is None:
            self.purchase_drafts.pop(chat, None)
            self.send(chat, t("sold_out"))
            return
        product, count = selected
        unit_price = self.bank_orders.price(product, buyer=chat)
        if unit_price is None or not accepts_quantity(product):
            self.purchase_drafts.pop(chat, None)
            self.send(chat, t("purchase_input_changed"))
            return
        draft.product = product
        draft.price = unit_price
        quantity = int(text) if re.fullmatch(r"[0-9]{1,16}", text) else 0
        if not 1 <= quantity <= count:
            self.prompt_purchase_quantity(chat, draft, count, invalid=True)
            return
        total = self.bank_orders.price(product, quantity, buyer=chat)
        if total is None:
            self.send(chat, t("purchase_input_changed"))
            return
        draft.quantity = quantity
        draft.price = total
        draft.checkout_message = draft.prompt_id
        draft.prompt_id = None
        balance = self.bank_orders.balance(chat)
        summary = t("quantity_summary", quantity=quantity, price=vnd(unit_price), total=vnd(total))
        text = f"<b>{escape(product.name)}</b>\n{summary}\n{t('wallet_balance')} {vnd(balance)}"
        rows = [[button(t("bank_transfer"), f"pb:{draft.token}")],
                [button(t("wallet_confirm_total", total=vnd(total)), f"pw:{draft.token}")],
                [button(t("change_quantity"), f"sq:{reference}")]]
        self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_purchase_input(self, chat, draft, field, *, invalid=False):
        t = translator(self.store.language(chat))
        quantity = draft.product.purchase_requirements.get("quantityFixed", 1)
        is_email = field == "customer_email"
        prompt = t("purchase_email_prompt" if is_email else "purchase_accounts_prompt",
                   name=draft.product.name, quantity=quantity)
        if invalid:
            error = t("purchase_invalid_email" if is_email else "purchase_invalid_accounts", quantity=quantity)
            prompt = f"{error}\n\n{prompt}"
        result = self.send(chat, prompt, protect_content=True, reply_markup={"force_reply": True})
        draft.prompt_id = result["message_id"]

    def start_purchase_draft(self, chat, product, price, method=None, checkout_message=None):
        now = monotonic()
        self.purchase_drafts = {user: draft for user, draft in self.purchase_drafts.items() if draft.expires > now}
        if method is None:
            self.topup_prompts.pop(chat, None)
        draft = PurchaseDraft(uuid4().hex, product, price, method, checkout_message, now + 900, {})
        self.purchase_drafts[chat] = draft
        return draft

    def accept_purchase_input(self, chat, draft, text):
        t = translator(self.store.language(chat))
        if draft.expires <= monotonic():
            self.purchase_drafts.pop(chat, None)
            self.send(chat, t("purchase_expired"))
            return
        if draft.method is None:
            self.accept_purchase_quantity(chat, draft, text)
            return
        pending = [field for field in purchase_fields(draft.product) if field not in draft.inputs]
        field = pending[0]
        quantity = draft.product.purchase_requirements.get("quantityFixed", 1)
        value = text if field == "customer_email" else [line.strip() for line in text.splitlines() if line.strip()]
        if not valid_purchase_input(field, value, quantity):
            self.prompt_purchase_input(chat, draft, field, invalid=True)
            return
        draft.inputs[field] = value
        if len(pending) > 1:
            self.prompt_purchase_input(chat, draft, pending[1])
            return
        if self.market_shortfall(chat, draft.product, None, t):
            self.purchase_drafts.pop(chat, None)
            return
        draft.prompt_id = None
        lines = [f"<b>{escape(draft.product.name)}</b>", f"{t('total')} <b>{vnd(draft.price)}</b>"]
        if email := draft.inputs.get("customer_email"):
            lines.append(f"{t('purchase_email_label')} <code>{escape(email)}</code>")
        if accounts := draft.inputs.get("customer_accounts"):
            lines.extend(f"{t('purchase_accounts_label')} <code>{escape(account)}</code>" for account in accounts)
        wallet = draft.method == "wallet"
        rows = [[button(t("confirm_payment" if wallet else "create_order_qr"), f"pc:{draft.token}")]]
        if wallet:
            balance = self.bank_orders.balance(chat)
            lines.append(f"{t('wallet_balance')} {vnd(balance)}")
            if balance < draft.price:
                lines.append(t("topup_difference", amount=vnd(draft.price - balance)))
                rows.append([button(t("topup"), "topup")])
        self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def source_invoice(self, chat, reference, *, method=None, price=None, checkout_message=None, inputs=None, quantity=None):
        t = translator(self.store.language(chat))
        settings = self.settings
        key = self.catalog_source()[0]
        # A market bot also sells its own and other sellers' stock while the admin has no source key.
        if not self.bank_orders or not self.sync or not (key or self.market):
            self.send(chat, t("checkout_unavailable"))
            return
        existing = self.bank_orders.order_for_checkout(chat, checkout_message, reference)
        if existing:
            if method == "bank" and existing["state"] == "pending" and self.sepay_ready() \
                    and existing["created"] + QUOTE_SECONDS > time():
                self.send_bank_qr(chat, existing)
            else:
                self.bank_order_status(chat, existing["code"])
            return
        if method == "bank" and not self.sepay_ready():
            self.send(chat, t("bank_unavailable"))
            return
        snapshot = None
        if method in {"bank", "wallet"} and not settings.test and key:
            try:
                snapshot = self.sync.checkout_snapshot()
            except CatalogError:
                self.send(chat, t("price_unavailable"))
                return
        _, stock = self.source_stock(snapshot)
        selected = next((entry for entry in stock if source_ref(entry[0].product_id) == reference), None)
        if selected is None:
            self.send(chat, t("sold_out"))
            return
        product, count = selected
        if quantity is not None and quantity > count:
            self.send(chat, t("quantity_changed_stock", stock=format_stock(count)),
                      reply_markup=keyboard([button(t("change_quantity"), f"sq:{reference}")]))
            return
        if quantity is None and accepts_quantity(product) and (unit_price := self.bank_orders.price(product, buyer=chat)) is not None:
            draft = self.start_purchase_draft(chat, product, unit_price)
            self.prompt_purchase_quantity(chat, draft, count)
            return
        current = self.bank_orders.price(product, quantity, buyer=chat)
        if current is None:
            self.send(chat, t("checkout_unquoted"))
            return
        if count < product.purchase_requirements.get("quantityFixed", 1):
            self.send(chat, t("sold_out"))
            return
        if self.market_shortfall(chat, product, quantity, t):
            return
        choice = f"{reference}:{current}" + (f":{checkout_message}" if checkout_message is not None else "")
        if method is None:
            self.send(chat, f"<b>{escape(product.name)}</b>\n{t('total')} <b>{vnd(current)}</b>"
                      f"\n{t('wallet_balance')} {vnd(self.bank_orders.balance(chat))}",
                      parse_mode="HTML", protect_content=True, reply_markup=keyboard(
                          [button(f"👛 {t('pay_wallet')}", f"wc:{choice}")],
                          [button(t("bank_transfer"), f"qp:{choice}")],
                          [button(t("topup"), "topup"), button(t("catalog_back"), "shop:0")]))
            return
        if price != current:
            self.send(chat, t("price_changed"))
            return
        if purchase_fields(product) and inputs is None:
            draft = self.start_purchase_draft(chat, product, current, "bank" if method == "bank" else "wallet", checkout_message)
            self.prompt_purchase_input(chat, draft, purchase_fields(product)[0])
            return
        if purchase_parameters(product, inputs or {}, quantity=quantity) is None:
            self.send(chat, t("purchase_input_changed"))
            return
        if method == "wallet_preview":
            balance = self.bank_orders.balance(chat)
            rows = [[button(t("topup"), "topup")]]
            text = (f"<b>{escape(product.name)}</b>\n{t('pay_wallet')} <b>{vnd(current)}</b>"
                    f"\n{t('wallet_balance')} {vnd(balance)}")
            if balance >= current:
                rows.insert(0, [button(t("confirm_payment"), f"wp:{choice}")])
            else:
                text += f"\n{t('topup_difference', amount=vnd(current - balance))}"
            self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))
            return
        try:
            balance = None
            direct = None
            needs_source = not product.product_id.startswith(OWN_PREFIX)
            if product.product_id.startswith(MARKET_PREFIX):
                listing = self.market.source_listing(product.product_id) if self.market else None
                needs_source = listing is not None
                if needs_source and settings.canboso_direct:
                    # Pin the source SKU and key fingerprint across restarts, never the secret.
                    direct = {"sku": listing["sku"], "key_id": source_ref(key)}
                else:
                    balance = self.market.balance(settings.market_account) if self.market else 0
            if needs_source and not settings.test:
                if monotonic() < self.balance_retry_after:
                    self.send(chat, t("balance_unavailable"))
                    return
                source_balance = fetch_balance(key)
                balance = source_balance if balance is None else min(balance, source_balance)
            if method == "wallet":
                status, order = self.bank_orders.create_wallet_order(chat, product, price, checkout_message, inputs=inputs,
                                                                    quantity=quantity, supplier_balance=balance, direct=direct)
            else:
                order = self.bank_orders.create(chat, product, expected_price=price, checkout_message=checkout_message,
                                                inputs=inputs, quantity=quantity, supplier_balance=balance, direct=direct)
        except CatalogError as error:
            self.balance_retry_after = monotonic() + max(10, error.retry_after)
            LOG.warning("Canboso balance unavailable, invalid credentials=%s, retry in %ss",
                        error.credentials_invalid, max(10, error.retry_after))
            self.send(chat, t("balance_unavailable"))
            return
        except SupplierFundsUnavailable as error:
            LOG.warning("Checkout blocked for %s, direct=%s, balance/reserved/cost=%s",
                        product.product_id, bool(direct), error.args)
            self.send(chat, t("supplier_funds_unavailable"))
            return
        if method == "wallet":
            if status == "created":
                self.send(chat, t("wallet_paid", amount=vnd(price), balance=vnd(self.bank_orders.balance(chat))),
                          protect_content=True)
                self.bank_order_status(chat, order["code"])
            elif status == "existing":
                self.bank_order_status(chat, order["code"])
            elif status == "balance":
                difference = vnd(max(0, price - self.bank_orders.balance(chat)))
                self.send(chat, t("wallet_insufficient", amount=difference), protect_content=True,
                          reply_markup=keyboard([button(t("topup"), "topup")]))
            else:
                self.send(chat, t("price_stock_changed"))
            return
        if order is None:
            self.send(chat, t("bank_order_unavailable"))
            return
        if order["state"] == "pending":
            self.send_bank_qr(chat, order)
        else:
            self.bank_order_status(chat, order["code"])

    def sepay_ready(self):
        settings = self.settings
        return bool(settings.sepay and settings.sepay.ready and settings.qr_account and settings.qr_bank)

    def wallet(self, chat, message_id=None):
        language = self.store.language(chat)
        t = translator(language)
        states = EN_TOPUP_STATES if language == "en" else TOPUP_STATES
        if not self.bank_orders:
            self.send(chat, t("wallet_unavailable"))
            return
        lines = [f"👛 {t('wallet_balance')} <b>{vnd(self.bank_orders.balance(chat))}</b>"]
        promo = self.store.settings()
        percent, until = int(promo.get("topup_bonus_percent") or 0), int(promo.get("topup_bonus_until") or 0)
        if percent and (not until or time() <= until):
            ends = f" ({datetime.fromtimestamp(until, timezone(timedelta(hours=7))):%d/%m/%Y})" if until else ""
            lines.append("\n" + t("topup_bonus", minimum=vnd(int(promo.get("topup_bonus_min") or 0)), percent=percent, until=ends))
        history = self.bank_orders.wallet_history(chat)
        if history:
            lines.append(f"\n<b>{t('recent_activity')}</b>")
            for row in history:
                sign = "+" if row["delta"] > 0 else "−"
                action = t(f"wallet_{row['kind']}")
                lines.append(f"{action} · {sign}{vnd(abs(row['delta']))} · <code>{row['reference']}</code>")
        rows = [[button(t("add_to_wallet"), "topup")]]
        binance = self.settings.binance
        crypto_channels = [channel for channel in BINANCE_CHANNELS
                           if (binance and binance.ready(channel)) or chat in self.settings.admin_ids]
        rows.extend([button(t(channel), f"bt:{channel}")] for channel in crypto_channels)
        for row in self.bank_orders.topups(chat):
            if row["state"] in {"pending", "review"}:
                expired = row["state"] == "pending" and row["created"] + QUOTE_SECONDS <= time()
                state = t("expired") if expired else states[row["state"]]
                amount = usdt_label(row["crypto_units"]) if row["channel"] in BINANCE_CHANNELS else vnd(row["amount"])
                rows.append([button(f"{row['code']} · {amount} · {state}", f"wt:{row['code']}")])
        rows.append([button(t("wallet_refresh"), "walletrefresh"), button(t("menu"), "home")])
        if type(message_id) is int:
            self.show(chat, "\n".join(lines), rows, message_id, parse_mode="HTML")
        else:
            self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_topup(self, chat):
        t = translator(self.store.language(chat))
        if not self.bank_orders or not self.sepay_ready():
            self.send(chat, t("topup_unavailable"))
            return
        self.crypto_topup_prompts.pop(chat, None)
        self.send(chat, t("topup_prompt"), reply_markup={"force_reply": True, "input_field_placeholder": t("amount_placeholder")})
        now = monotonic()
        self.topup_prompts = {key: expiry for key, expiry in self.topup_prompts.items() if expiry > now}
        self.topup_prompts[chat] = now + 600

    def create_topup(self, chat, text):
        t = translator(self.store.language(chat))
        if not self.bank_orders or not self.sepay_ready():
            self.send(chat, t("topup_unavailable"))
            return
        text = text.strip()
        if re.fullmatch(r"[0-9]{1,9}|[0-9]{1,3}([., ])[0-9]{3}(?:\1[0-9]{3})?", text):
            amount = int(re.sub(r"[., ]", "", text))
        else:
            amount = 0
        if not 1 <= amount <= MAX_TOPUP:
            self.send(chat, t("invalid_topup", max=vnd(MAX_TOPUP)))
            return
        self.topup_prompts.pop(chat, None)
        topup = self.bank_orders.create_topup(chat, amount)
        if not topup:
            self.send(chat, t("topup_limit"))
            return
        self.send_topup_qr(chat, topup)

    def prompt_crypto_topup(self, chat, channel):
        t = translator(self.store.language(chat))
        binance = self.settings.binance
        if not self.bank_orders or not binance or not binance.ready(channel):
            self.send(chat, t("binance_unavailable"))
            return
        now = monotonic()
        result = self.send(chat, t("usdt_prompt", method=BINANCE_CHANNELS[channel], rate=vnd(binance.rate)),
                           reply_markup={"force_reply": True, "input_field_placeholder": t("usdt_placeholder")})
        self.topup_prompts.pop(chat, None)
        self.crypto_topup_prompts = {user: prompt for user, prompt in self.crypto_topup_prompts.items() if prompt[1] > now}
        self.crypto_topup_prompts[chat] = (channel, now + 600, result["message_id"])

    def create_crypto_topup(self, chat, channel, text):
        t = translator(self.store.language(chat))
        binance = self.settings.binance
        if not self.bank_orders or not binance or not binance.ready(channel):
            self.send(chat, t("binance_unavailable"))
            return
        units = usdt_units(text.replace(",", ".")) if re.fullmatch(r"[0-9]{1,6}(?:[.,][0-9]{1,2})?", text) else None
        if not units or units * binance.rate // USDT_UNIT > MAX_TOPUP:
            self.send(chat, t("usdt_invalid", max=vnd(MAX_TOPUP)))
            return
        try:
            receiver, minimum = binance.destination(channel)
        except BinanceError:
            self.send(chat, t("binance_unavailable"))
            return
        if units < minimum:
            self.send(chat, t("usdt_below_minimum", minimum=usdt_label(minimum)))
            return
        topup = self.bank_orders.create_crypto_topup(chat, units, channel, receiver, binance.rate)
        if not topup:
            self.send(chat, t("crypto_quote_unavailable"))
            return
        self.crypto_topup_prompts.pop(chat, None)
        self.send_crypto_topup(chat, topup)

    def send_crypto_topup(self, chat, row):
        t = translator(self.store.language(chat))
        expires = datetime.fromtimestamp(row["created"] + QUOTE_SECONDS, VN_TIME).strftime("%H:%M %d/%m")
        receiver_label = t("binance_pay_recipient" if row["channel"] == "binance_pay" else "binance_bep20_recipient")
        amount = usdt_label(row["crypto_units"])
        text = t("crypto_quote", method=BINANCE_CHANNELS[row["channel"]], code=row["code"], amount=amount,
                 credit=vnd(row["amount"]), rate=vnd(row["vnd_per_usdt"]), label=receiver_label,
                 receiver=escape(row["receiver"]), expires=expires)
        rows = [[{"text": t("copy_crypto_receiver"), "copy_text": {"text": row["receiver"]}},
                 {"text": t("copy_crypto_amount"), "copy_text": {"text": amount.split()[0]}}],
                [button(t("check_topup"), f"wt:{row['code']}"), button(t("your_wallet"), "wallet")]]
        self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def send_topup_qr(self, chat, row):
        t = translator(self.store.language(chat))
        memo_caption = f"<b>{t('topup_title')}</b>"
        instructions = t("topup_instructions")
        rows = [[button(t("check_topup"), f"wt:{row['code']}")], [button(t("your_wallet"), "wallet")]]
        self.send_payment_qr(chat, row, memo_caption, instructions, rows)

    def topup_status(self, chat, code, *, resend=False):
        language = self.store.language(chat)
        t = translator(language)
        row = self.bank_orders.topup(code, chat) if self.bank_orders else None
        if not row:
            self.send(chat, t("topup_not_found"))
            return
        status = (EN_TOPUP_STATES if language == "en" else TOPUP_STATES)[row["state"]]
        rows = [[button(t("your_wallet"), "wallet")]]
        if row["state"] == "pending":
            if row["created"] + QUOTE_SECONDS <= time():
                status = t("transfer_expired")
            elif row["channel"] in BINANCE_CHANNELS:
                if resend:
                    self.send_crypto_topup(chat, row)
                    return
                rows.insert(0, [button(t("binance_show_details"), f"wr:{code}")])
            elif resend and self.sepay_ready():
                self.send_topup_qr(chat, row)
                return
            else:
                rows.insert(0, [button(t("show_qr"), f"wr:{code}")])
        received = row["received_amount"] if row["state"] == "credited" and row["channel"] == "sepay" else None
        payment = (f"{usdt_label(row['crypto_units'])} → {vnd(row['amount'])}"
                   if row["channel"] in BINANCE_CHANNELS else vnd(received or row["amount"]))
        text = f"{code} · {payment}\n{status}"
        if row["state"] == "credited":
            text += f"\n{t('wallet_balance')} {vnd(self.bank_orders.balance(chat))}."
        self.send(chat, text, protect_content=True, reply_markup=keyboard(*rows))

    def send_receiver_qr(self, chat):
        settings = self.settings
        if not settings.sepay or not settings.sepay.ready or not settings.qr_account or not settings.qr_bank:
            self.send(chat, "Chưa cấu hình tài khoản nhận tiền SePay.")
            return
        qr_url, _ = qr_details(settings.qr_account, settings.qr_bank, settings.qr_prefix)
        caption = f"<b>QR nhận tiền {escape(settings.qr_bank)} · SePay</b>"
        caption += "\n\nMã tài khoản thật dành cho quản trị. Chưa gắn với đơn hàng. Chỉ quét để kiểm tra thông tin nhận tiền."
        try:
            self.api.call("sendPhoto", chat_id=chat, photo=fetch_qr_image(qr_url), caption=caption,
                          parse_mode="HTML", protect_content=True)
        except (SepayError, TelegramError):
            LOG.warning("Chưa gửi được ảnh VietQR nhận tiền")
            self.send(chat, "Chưa gửi được ảnh QR. Bạn có thể thử lại bằng /sepay qr.")

    def send_bank_qr(self, chat, order):
        t = translator(self.store.language(chat))
        title = f"<b>{escape(order['title'])}</b>"
        if order["quantity"] > 1:
            title += f"\n{t('quantity')} <b>{order['quantity']}</b>"
        instructions = t("order_instructions")
        rows = [[button(t("check_order"), f"bo:{order['code']}")], [button(t("catalog_back"), "shop:0")]]
        self.send_payment_qr(chat, order, title, instructions, rows)

    def send_payment_qr(self, chat, entry, title, instructions, rows):
        t = translator(self.store.language(chat))
        qr_url, memo = qr_details(self.settings.qr_account, self.settings.qr_bank, self.settings.qr_prefix, entry)
        expires = datetime.fromtimestamp(entry["created"] + QUOTE_SECONDS, VN_TIME).strftime("%H:%M %d/%m")
        details = t("qr_details", amount=vnd(entry["amount"]), memo=escape(memo), expires=expires)
        caption = f"{title}\n{details} {instructions}"
        markup = keyboard(*rows)
        try:
            self.api.call("sendPhoto", chat_id=chat, photo=fetch_qr_image(qr_url), caption=caption,
                          parse_mode="HTML", reply_markup=markup, protect_content=True)
        except (SepayError, TelegramError):
            self.send(chat, f"{caption}\n\n{escape(self.settings.qr_bank)} · "
                      f"<code>{escape(self.settings.qr_account)}</code>",
                      parse_mode="HTML", reply_markup=markup, protect_content=True)

    def bank_order_status(self, chat, code):
        language = self.store.language(chat)
        t = translator(language)
        order = self.bank_orders.get(code, chat) if self.bank_orders else None
        if not order:
            self.send(chat, t("order_not_found"))
            return
        if order["state"] == "fulfilled" and order["delivery"]:
            self.delivery(chat, {"name":order["title"],"order_id":order["code"],"content":order["delivery"]})
            own = order["product_id"].startswith(OWN_PREFIX) and self.store.product(order["product_id"].removeprefix(OWN_PREFIX))
            if own and own["guide"]:
                self.send(chat, f"<b>{t('usage_guide')}</b>\n{escape(own['guide'])}", parse_mode="HTML")
            return
        status = (EN_ORDER_STATES if language == "en" else STATES).get(order["state"], order["state"])
        if order["state"] == "pending" and order["created"] + QUOTE_SECONDS <= int(time()):
            status = t("transfer_expired")
        text = f"{code} · {status}"
        if order["state"] == "review" and order["attempts"] > 0 and order["transaction_id"]:
            text += f"\n{t('bank_payment_review', amount=vnd(order['amount']))}"
        self.send(chat, text)

    def source_search(self, chat, query=""):
        key = search_text(query)[:40].strip()
        if key:
            self.source_listing(chat, "q", key)
        else:
            t = translator(self.store.language(chat))
            self.send(chat, t("search_prompt"), reply_markup={"force_reply": True, "input_field_placeholder": t("product_placeholder")})

    def product_text(self, product, added=None, *, language="vi"):
        t = translator(language)
        lines = [f"📦 {product['name']}"]
        if added is not None:
            lines.append(f"➕ Thêm: {added}")
        lines.extend([f"📊 {t('stock')}: {product['stock']}", f"💰 {t('price')}: {product['price']} ⭐"])
        return "\n".join(lines)

    def show_product(self, chat, sku):
        language = self.store.language(chat)
        t = translator(language)
        product = self.store.product(sku)
        if not product or not product["active"] or not product["stock"]:
            self.send(chat, t("sold_out"), reply_markup=keyboard([button(t("catalog"), "shop:0")]))
            return
        rows = [[button(t("catalog_back"), "shop:0")]]
        if product["stock"] and not self.bank_orders:
            rows.insert(0, [button(t("buy_now"), f"buy:{sku}")])
        text = self.product_text(product, language=language)
        self.send(chat, text, reply_markup=keyboard(*rows))

    def invoice(self, chat, sku):
        t = translator(self.store.language(chat))
        if self.bank_orders:
            self.send(chat, t("sepay_only"))
            return
        if not self.settings.admin_ids:
            self.send(chat, t("checkout_unavailable"))
            return
        order = self.store.create_order(sku, chat)
        if not order:
            self.show_product(chat, sku)
            return
        try:
            self.api.call(
                "sendInvoice", chat_id=chat, title=order["name"],
                description=t("invoice_description"),
                payload=order["id"], provider_token="", currency="XTR",
                prices=[{"label": order["name"], "amount": order["price"]}],
                start_parameter=f"item_{sku}",
            )
        except TelegramError as error:
            LOG.warning("Lỗi gửi hóa đơn (%s)", error.code)
            self.send(chat, t("invoice_error"))

    def announce(self, product, added=None):
        url = f"https://t.me/{self.username}?start=buy_{product['sku']}"
        self.send(self.settings.announce_chat, self.product_text(product, added),
                  reply_markup=keyboard([{"text": "🛒 Mua ngay", "url": url}]))

    def start_sepay_lookup(self, chat):
        sepay = self.settings.sepay
        if sepay is None or not sepay.ready:
            self.send(chat, "Chưa cấu hình SePay. Cần API Token v2 và UUID tài khoản nhận tiền.")
            return
        if self.sepay_lookup:
            self.send(chat, "Đang kiểm tra giao dịch SePay.")
            return
        if self.executor is None:
            self.send(chat, "Chưa khởi động được tra cứu SePay.")
            return
        self.sepay_lookup = (chat, self.executor.submit(sepay.incoming))

    def process_sepay_lookup(self):
        if self.sepay_lookup is None:
            return False
        chat, future = self.sepay_lookup
        if not future.done():
            return True
        self.sepay_lookup = None
        try:
            result = future.result()
        except SepayError as error:
            result = str(error)
        self.send(chat, result, protect_content=True)
        return False

    def admin(self, chat, command, args):
        if chat not in self.settings.admin_ids:
            self.send(chat, translator(self.store.language(chat))("admin_only"))
            return
        if command == "/admin":
            self.send(chat, ADMIN_HELP if self.bank_orders else STARS_ADMIN_HELP + ADMIN_HELP)
            return
        if command in STARS_COMMANDS and self.bank_orders:
            # Stars products cannot be bought while the shop sells by bank transfer and wallet.
            self.send(chat, "Lệnh này chỉ dùng khi bán bằng Telegram Stars. Cửa hàng đang bán qua chuyển khoản và ví.")
            return
        if command == "/sepay":
            if args.casefold() == "qr":
                self.send_receiver_qr(chat)
            else:
                self.start_sepay_lookup(chat)
            return
        if command == "/sync":
            if self.sync:
                self.send(chat, self.sync.request(chat))
            return
        if command == "/product":
            parts = [part.strip() for part in args.split("|", 3)]
            if len(parts) in {3, 4}:
                sku, price, name = parts[:3]
                category = parts[3] if len(parts) == 4 else None
                if (SKU.fullmatch(sku.lower()) and re.fullmatch(r"[0-9]{1,9}", price)
                        and int(price) > 0 and 1 <= len(name) <= 32 and len(name.encode("utf-16-le")) <= 64
                        and name.isprintable() and (not category or (len(category) <= 32 and category.isprintable()))):
                    self.store.upsert_product(sku.lower(), name, int(price), category)
                    self.send(chat, f"Đã lưu {sku.lower()}. Dùng /restock {sku.lower()} để nhập kho.")
                    return
            self.send(chat, "Cú pháp /product sku | giá Stars nguyên dương | tên | nhóm. Tên và nhóm tối đa 32 ký tự.")
            return
        if command == "/refund":
            queued = ORDER_ID.fullmatch(args) and self.store.request_refund(args)
            self.send(chat, "Đã xếp yêu cầu hoàn Stars." if queued else "Không tìm thấy đơn đủ điều kiện hoàn Stars.")
            return

        sku_line, _, body = args.partition("\n")
        sku = sku_line.strip().lower()
        if not SKU.fullmatch(sku):
            self.send(chat, f"Cú pháp {command} sku")
            return
        if command == "/hide":
            self.send(chat, "Đã ẩn sản phẩm." if self.store.hide_product(sku) else "Không tìm thấy sản phẩm.")
            return
        if command == "/restock":
            items = [line.strip() for line in body.splitlines() if line.strip()]
            if not items or any(len(item) > 1000 for item in items):
                self.send(chat, f"Nhập mỗi mã hoặc liên kết ở một dòng dưới /restock {sku}, tối đa 1.000 ký tự mỗi mã.")
                return
            product, added = self.store.add_stock(sku, items)
            if not product:
                self.send(chat, f"Chưa có sản phẩm {sku}. Tạo trước bằng /product.")
                return
            self.send(chat, self.product_text(product, added))
            if not added or not product["active"] or not self.settings.announce_chat:
                return
        else:
            product = self.store.product(sku)
            added = None
            if not self.settings.announce_chat:
                self.send(chat, "Điền ANNOUNCE_CHAT trong .env và khởi động lại bot.")
                return
            if not product or not product["active"] or not product["stock"]:
                self.send(chat, "Chỉ đăng được sản phẩm đang mở bán và còn hàng.")
                return
        try:
            self.announce(product, added)
        except TelegramError as error:
            LOG.warning("Lỗi đăng kênh (%s)", error.code)
            self.send(chat, f"Chưa đăng được lên kênh. Kiểm tra ANNOUNCE_CHAT và quyền đăng bài, rồi thử /announce {sku}.")
        else:
            self.send(chat, "Đã đăng lên kênh.")

    def purchases(self, chat, order_id):
        language = self.store.language(chat)
        t = translator(language)
        if self.bank_orders and not order_id:
            recent = self.bank_orders.history(chat)
            if not recent:
                self.send(chat, t("no_bank_orders"))
                return
            states = EN_ORDER_STATES if language == "en" else STATES
            lines = [f"{row['title']} · {states[row['state']]}\n/orders {row['code']}" for row in recent]
            self.send(chat, "\n\n".join(lines), protect_content=True)
            return
        if self.bank_orders and re.fullmatch(r"TMS[0-9A-F]{12}", order_id):
            self.bank_order_status(chat, order_id)
            return
        if order_id and not ORDER_ID.fullmatch(order_id):
            self.send(chat, t("find_order"))
            return
        orders = self.store.purchases(chat, order_id or None)
        if not orders:
            self.send(chat, t("no_orders"))
        elif order_id and orders[0]["status"] == "paid" and orders[0]["content"] is not None:
            self.delivery(chat, orders[0])
        else:
            labels = {"paid": t("paid"), "refund_pending": t("stars_refund_pending"), "refunded": t("stars_refunded")}
            lines = [f"{row['name']} · {row['price']} ⭐ · {labels[row['status']]}\n/orders {row['order_id']}"
                     for row in orders]
            self.send(chat, "\n\n".join(lines))

    def delivery(self, chat, row):
        t = translator(self.store.language(chat))
        content = row["content"]
        name, order = escape(row["name"]), row["order_id"]
        length = len(content.encode("utf-16-le"))
        if length > 5600:
            self.api.call("sendDocument", chat_id=chat, document=content.encode("utf-8"),
                          caption=t("delivery_file", name=name, order=order), parse_mode="HTML", protect_content=True)
            return
        text = t("delivery", name=name, order=order, content=escape(content))
        if length <= 512:
            copy = keyboard([{"text": t("copy"), "copy_text": {"text": content}}])
            self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=copy)
        else:
            self.send(chat, text, parse_mode="HTML", protect_content=True)

    def support(self, chat):
        if self.settings.support_username:
            t = translator(self.store.language(chat))
            self.send(chat, t("contact_support", user=self.settings.support_username))

    def warranty(self, chat):
        t = translator(self.store.language(chat))
        delivered = [row for row in self.bank_orders.history(chat) if row["state"] == "fulfilled"] if self.bank_orders else []
        if delivered:
            rows = [[button(f"🛠 {row['title'][:40]}", f"wq:{row['code']}")] for row in delivered[:6]]
            self.show(chat, t("warranty_choose"), rows + [[button(t("menu"), "home")]])
            return
        text = t("warranty_help")
        if self.settings.support_username:
            text += "\n" + t("contact_support", user=self.settings.support_username)
        self.send(chat, text)

    def request_warranty(self, chat, code):
        t = translator(self.store.language(chat))
        order = self.bank_orders.get(code, chat) if self.bank_orders else None
        if not order or order["state"] != "fulfilled":
            self.send(chat, t("warranty_unavailable"))
            return
        if self.store.open_warranty(code):
            self.send(chat, t("warranty_exists", order=code))
            return
        prompt = self.send(chat, t("warranty_prompt", order=code), reply_markup={"force_reply": True})
        self.warranty_prompts[chat] = (code, monotonic() + 900, prompt.get("message_id") if isinstance(prompt, dict) else None)

    def submit_warranty(self, chat, order_code, note, photo):
        t = translator(self.store.language(chat))
        self.warranty_prompts.pop(chat, None)
        order = self.bank_orders.get(order_code, chat)
        if not order or order["state"] != "fulfilled":
            self.send(chat, t("warranty_unavailable"))
            return
        code = self.store.create_warranty(order_code, chat, note, photo)
        if code is None:
            self.send(chat, t("warranty_exists", order=order_code))
            return
        self.send(chat, t("warranty_sent", code=code))
        if self.settings.notify_warranty:
            self.notify_admins(f"🛠 Yêu cầu bảo hành {code}\nĐơn {order_code} · {order['title']}\nKhách {chat}\n\n{note}", photo)

    def process_warranty_notices(self):
        row = self.store.warranty_notice()
        if row is None:
            return False
        t = translator(self.store.language(row["buyer"]))
        try:
            self.send(row["buyer"], t("warranty_resolved", code=row["code"], order=row["order_code"], reply=escape(row["reply"])),
                      parse_mode="HTML", protect_content=True)
        except TelegramError as error:
            if error.code in {0, 429} or error.code >= 500:
                raise  # Telegram is unavailable: retry on a later loop
            # The customer blocked the bot or left: there is nobody to tell.
        self.store.warranty_notified(row["code"])
        return True

    def process_shop_extras(self):
        """Referral rewards and new-stock alerts, at most once a minute."""
        if not self.bank_orders or monotonic() < self.extras_at:
            return
        self.extras_at = monotonic() + 60
        if self.market:
            self.market.release(due_only=True)  # held market money whose warranty period ended
        settings = self.store.settings()
        for referrer, _, reward in self.bank_orders.reward_referrals(int(settings.get("referral_percent") or 0)):
            try:
                self.send(referrer, translator(self.store.language(referrer))("referral_reward", amount=vnd(reward)))
            except TelegramError:
                pass  # the reward is already in the wallet; the message is only a courtesy
        if self.sync is None:
            return
        _, stock = self.source_stock()
        # Only the shop's own and market stock: the source catalog comes and goes too often to announce.
        fresh = self.store.newly_stocked(product.product_id for product, _ in stock
                                         if product.product_id.startswith((OWN_PREFIX, MARKET_PREFIX))
                                         and not (self.market and self.market.source_listing(product.product_id)))
        if fresh and settings.get("restock_notice") == "1":
            names = [f"• {product.name}" for product, _ in stock if product.product_id in fresh]
            more = f"\n… và {len(names) - 10} gói khác" if len(names) > 10 else ""
            self.store.create_broadcast("🆕 Shop vừa có hàng mới:\n" + "\n".join(names[:10]) + more
                                        + "\n\nMở bot và bấm Mua hàng để xem.")

    def process_broadcast(self, budget=1.5):
        if self.broadcast_retry_at > monotonic():
            return True
        job = self.store.broadcast_work()
        if job is None:
            return False
        targets = self.store.broadcast_targets(job, 20)
        if not targets:
            self.store.finish_broadcast(job["id"])
            return False
        deadline = monotonic() + budget
        file_id = job["file_id"]
        for target in targets:
            if monotonic() > deadline:
                break
            user_id = target["user_id"]
            sent = None
            try:
                if job["state"] == "unpinning":
                    self.api.call("unpinChatMessage", chat_id=user_id, message_id=target["message_id"])
                elif job["photo"] is not None:
                    sent = self.api.call("sendPhoto", chat_id=user_id, photo=file_id or job["photo"], caption=job["text"])
                    if not file_id and isinstance(sent, dict) and sent.get("photo"):
                        file_id = sent["photo"][-1]["file_id"]
                        self.store.keep_broadcast_file(job["id"], file_id)
                else:
                    sent = self.api.call("sendMessage", chat_id=user_id, text=job["text"],
                                         link_preview_options={"is_disabled": True})
            except TelegramError as error:
                if error.code in {0, 429} or error.code >= 500:
                    self.broadcast_retry_at = monotonic() + max(5, error.retry_after)
                    return True
                if job["state"] == "unpinning":
                    self.store.advance_unpin(job["id"], user_id)
                else:
                    self.store.record_broadcast(job["id"], user_id, delivered=False)
                continue
            if job["state"] == "unpinning":
                self.store.advance_unpin(job["id"], user_id)
                continue
            message_id = sent.get("message_id") if isinstance(sent, dict) else None
            if job["pin"] and message_id:
                try:
                    self.api.call("pinChatMessage", chat_id=user_id, message_id=message_id, disable_notification=True)
                except TelegramError as error:
                    LOG.warning("Chưa ghim được thông báo (%s)", error.code)
            self.store.record_broadcast(job["id"], user_id, message_id, pinned=bool(job["pin"] and message_id))
        return True

    def precheckout(self, query):
        ok = (not self.bank_orders and query["currency"] == "XTR" and bool(self.settings.admin_ids)
              and self.store.reserve(query["invoice_payload"], query["from"]["id"],
                                     query["total_amount"], query["id"]))
        params = {"pre_checkout_query_id": query["id"], "ok": ok}
        if not ok:
            t = translator(self.store.language(query["from"]["id"]))
            params["error_message"] = t("invoice_expired")
        self.api.call("answerPreCheckoutQuery", request_timeout=4, **params)

    def callback(self, query):
        message = query.get("message", {})
        chat = query["from"]["id"]
        private_message = message.get("chat", {}).get("id") == chat
        action, _, value = query.get("data", "").partition(":")
        message_id = None if message.get("photo") else message.get("message_id")
        refresh = parse_source_listing(value) if action == "rs" and private_message and type(message_id) is int else None
        toast = ({"text": translator(self.store.language(chat))("refresh_products_loading")} if refresh else {})
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], **toast)
        if not private_message or (self.store.is_blocked(chat) and chat not in self.settings.admin_ids):
            return
        self.warranty_prompts.pop(chat, None)
        self.store.remember_customer(query["from"])
        if refresh:
            self.refresh_source_listing(chat, message_id, refresh, int(value.split(":", 2)[1]))
            return
        self.catalog_refreshes.pop((chat, message_id), None)
        if action == "home":
            self.home(chat, message_id)
        elif action == "lang":
            if not value:
                self.language_menu(chat, message_id)
            elif value in LANGUAGES:
                self.store.set_language(chat, value)
                self.catalog_deliveries.pop(chat, None)
                self.home(chat, message_id, language_changed=True)
        elif action == "shop" and re.fullmatch(r"[0-9]{1,7}", value):
            if value == "0":
                self.catalog_groups(chat, message_id)
            else:
                self.catalog(chat, message_id)
        elif action == "all" and re.fullmatch(r"[0-9]{1,7}", value):
            self.catalog(chat, message_id)
        elif action == "category" and re.fullmatch(r"[0-9]{1,18}:[0-9]{1,7}", value):
            category_id = int(value.split(":")[0])
            self.catalog(chat, message_id, category_id)
        elif action == "item" and SKU.fullmatch(value):
            self.show_product(chat, value)
        elif action == "buy" and SKU.fullmatch(value):
            self.invoice(chat, value)
        elif action == "profile":
            t = translator(self.store.language(chat))
            text = f"{t('profile')}\n\nTelegram ID: {chat}"
            percent = int(self.store.settings().get("referral_percent") or 0) if self.bank_orders else 0
            if percent:
                invited, earned = self.store.db.execute("""
                    SELECT (SELECT count(*) FROM bot_customers WHERE referrer=?),
                           (SELECT coalesce(sum(delta), 0) FROM wallet_ledger WHERE buyer=? AND kind='bonus' AND reference GLOB 'REF-*')
                """, (chat, chat)).fetchone()
                text += "\n\n" + t("referral_link", percent=percent, link=f"https://t.me/{self.username}?start=ref{chat}",
                                    invited=invited, earned=vnd(earned))
            self.show(chat, text, [[button(t("orders"), "orders")], [button(t("menu"), "home")]], message_id, parse_mode="HTML")
        elif action == "orders":
            self.purchases(chat, "")
        elif action == "wallet":
            self.wallet(chat)
        elif action == "walletrefresh":
            self.wallet(chat, message_id)
        elif action == "topup":
            self.prompt_topup(chat)
        elif action == "bt" and value in BINANCE_CHANNELS:
            self.prompt_crypto_topup(chat, value)
        elif action in {"wt", "wr"} and TOPUP_ID.fullmatch(value):
            self.topup_status(chat, value, resend=action == "wr")
        elif action == "support":
            self.support(chat)
        elif action == "warranty":
            self.warranty(chat)
        elif action == "wq" and re.fullmatch(r"TMS[0-9A-F]{12}", value):
            self.request_warranty(chat, value)
        elif action in {"source", "sourceopen", "sourcenew"}:
            if not value or SOURCE_PAGE.fullmatch(value):
                self.source_catalog(chat, None if action == "sourcenew" else message_id)
        elif action in {"sourcetypes", "sourcetypesnew"}:
            target = message_id if action == "sourcetypes" else None
            self.source_catalog(chat, target, by_type=True)
        elif action == "sourcefind":
            self.source_search(chat)
        elif action == "b" and value in BRANDS:
            self.source_listing(chat, "b", value, message_id)
        elif action in {"sl", "slnew"}:
            listing = parse_source_listing(value)
            if listing:
                target = message_id if action == "sl" else None
                self.source_listing(chat, *listing, message_id=target)
        elif action in {"si", "sd", "sx"}:
            reference, _, back = value.partition(":")
            if re.fullmatch(r"[a-f0-9]{24}", reference):
                can_return = back.startswith("sl:") and parse_source_listing(back[3:])
                return_path = back if can_return and len(query["data"].encode()) <= 64 else "source"
                self.source_detail(chat, reference, return_path, message_id if back else None,
                                   expanded=action == "sd", prompt_quantity=action == "si")
        elif action == "sourcegroup":
            group, _, page = value.partition(":")
            if group in GROUPS and re.fullmatch(r"[0-9]{1,7}", page):
                self.source_listing(chat, "t", group, message_id=message_id)
        elif action in {"sc", "sq"} and re.fullmatch(r"[a-f0-9]{24}", value):
            self.source_invoice(chat, value, checkout_message=message_id)
        elif action in {"wc", "wp", "qp"} and type(message_id) is int and (choice := PAYMENT_CHOICE.fullmatch(value)):
            method = {"wc": "wallet_preview", "wp": "wallet", "qp": "bank"}[action]
            self.source_invoice(chat, choice[1], method=method, price=int(choice[2]),
                                checkout_message=int(choice[3]) if choice[3] else message_id)
        elif action in {"pc", "pb", "pw"} and ORDER_ID.fullmatch(value):
            draft = self.purchase_drafts.get(chat)
            if not draft or draft.token != value or draft.prompt_id is not None or draft.expires <= monotonic():
                self.send(chat, translator(self.store.language(chat))("purchase_expired"))
                return
            method = draft.method if action == "pc" else {"pb": "bank", "pw": "wallet"}[action]
            if method and (action == "pc" or draft.quantity is not None):
                self.source_invoice(chat, source_ref(draft.product.product_id), method=method, price=draft.price,
                                    checkout_message=draft.checkout_message, inputs=draft.inputs, quantity=draft.quantity)
        elif action == "bo" and re.fullmatch(r"TMS[0-9A-F]{12}", value):
            self.bank_order_status(chat, value)
        elif action == "sourceitem" and re.fullmatch(r"[a-f0-9]{24}", value):
            self.source_detail(chat, value, message_id=message_id)
        elif action == "sync":
            self.admin(chat, "/sync", "")
        elif action == "sepay" and message.get("chat", {}).get("type") == "private":
            self.admin(chat, "/sepay", "")

    def update(self, update):
        if "pre_checkout_query" in update:
            self.precheckout(update["pre_checkout_query"])
            return
        if "callback_query" in update:
            self.callback(update["callback_query"])
            return
        message = update.get("message", {})
        if message.get("chat", {}).get("type") != "private":
            return
        chat = message["chat"]["id"]
        if self.store.is_blocked(chat) and chat not in self.settings.admin_ids:
            return
        sender = message.get("from") or message["chat"]
        if sender.get("id") == chat:
            self.store.remember_customer(sender)
        payment = message.get("successful_payment")
        if payment and payment["currency"] == "XTR":
            self.store.accept_payment(payment["invoice_payload"], chat, payment["total_amount"],
                                      payment["telegram_payment_charge_id"])
            return
        refund = message.get("refunded_payment")
        if refund and refund["currency"] == "XTR":
            self.store.mark_refunded(refund["telegram_payment_charge_id"])
            return
        text = message.get("text", "").strip()
        replied = message.get("reply_to_message", {})
        sender = replied.get("from", {})
        bot_reply = sender.get("is_bot") and sender.get("username", "").casefold() == self.username.casefold()
        warranty_prompt = self.warranty_prompts.get(chat)
        note = (message.get("text") or message.get("caption") or "").strip()
        photo = message.get("photo")
        if (warranty_prompt and warranty_prompt[1] > monotonic() and (note or photo) and not note.startswith("/")
                and (not replied or (bot_reply and replied.get("message_id") == warranty_prompt[2]))):
            self.submit_warranty(chat, warranty_prompt[0], note[:1000] or "(ảnh)", photo[-1]["file_id"] if photo else None)
            return
        crypto_prompt = self.crypto_topup_prompts.get(chat)
        if (text and not text.startswith("/") and crypto_prompt and crypto_prompt[1] > monotonic()
                and (not replied or (bot_reply and replied.get("message_id") == crypto_prompt[2]))):
            self.create_crypto_topup(chat, crypto_prompt[0], text)
            return
        draft = self.purchase_drafts.get(chat)
        if text and not text.startswith("/") and draft and draft.prompt_id is not None:
            prompted_reply = bot_reply and replied.get("message_id") == draft.prompt_id
            quantity_entry = (draft.method is None and not replied and draft.expires > monotonic()
                              and self.topup_prompts.get(chat, 0) <= monotonic())
            if prompted_reply or quantity_entry:
                self.accept_purchase_input(chat, draft, text)
                return
        if text and not text.startswith("/") and bot_reply and replied.get("text") in MESSAGES["search_prompt"]:
            self.source_search(chat, text)
            return
        amount_like = re.fullmatch(r"[0-9][0-9., ]{0,14}", text)
        if text and not text.startswith("/") and ((amount_like and self.topup_prompts.get(chat, 0) > monotonic()) or (
                bot_reply and replied.get("text") in MESSAGES["topup_prompt"])):
            self.create_topup(chat, text)
            return
        words = text.split(maxsplit=1)
        if not words:
            return
        command = words[0].split("@", 1)[0].lower()
        args = words[1] if len(words) == 2 else ""
        if command == "/start" and args.startswith("buy_") and SKU.fullmatch(args[4:]):
            self.invoice(chat, args[4:])
        elif command == "/start" and args.startswith("item_") and SKU.fullmatch(args[5:]):
            self.show_product(chat, args[5:])
        elif command == "/start" and re.fullmatch(r"source_[a-f0-9]{24}", args):
            self.source_detail(chat, args[7:])
        elif command == "/start" and re.fullmatch(r"ref[0-9]{1,15}", args):
            if self.bank_orders:
                self.bank_orders.refer(chat, int(args[3:]))
            self.home(chat)
        elif command == "/start":
            self.home(chat)
        elif command == "/lang":
            self.language_menu(chat)
        elif command == "/shop":
            self.catalog_groups(chat)
        elif command == "/source":
            self.source_catalog(chat)
        elif command == "/search":
            self.source_search(chat, args)
        elif command == "/orders":
            self.purchases(chat, args)
        elif command == "/vi":
            self.wallet(chat)
        elif command == "/nap":
            if args:
                self.create_topup(chat, args)
            else:
                self.prompt_topup(chat)
        elif command == "/huy":
            cancelled_purchase = self.purchase_drafts.pop(chat, None) is not None
            cancelled_warranty = self.warranty_prompts.pop(chat, None) is not None
            self.topup_prompts.pop(chat, None)
            self.crypto_topup_prompts.pop(chat, None)
            t = translator(self.store.language(chat))
            self.send(chat, t("purchase_cancelled" if cancelled_purchase else
                              "warranty_cancelled" if cancelled_warranty else "topup_cancelled"))
        elif command == "/warranty":
            self.warranty(chat)
        elif command == "/id":
            t = translator(self.store.language(chat))
            self.send(chat, f"{t('your_id')}\n{chat}")
        elif command in {"/admin", "/product", "/restock", "/announce", "/hide", "/refund", "/sync", "/sepay"}:
            self.admin(chat, command, args)
        else:
            self.send(chat, translator(self.store.language(chat))("help"))

    def process_bank_work(self):
        if self.bank_orders is None or self.executor is None:
            return False
        if self.bank_job:
            job, future = self.bank_job
            if not future.done():
                return True
            self.bank_job = None
            result = future.result()
            if job.get("kind") == "topup":
                self.bank_orders.record_topup(job["code"], result, channel=job["channel"])
            elif job["state"] in {"pending", "expired"}:
                self.bank_orders.record_transfer(job["code"], result)
            else:
                if self.market and job["product_id"].startswith(MARKET_PREFIX) and not job.get("direct"):
                    self.market.settle_source(self.settings.market_account, job, result)
                self.bank_orders.finish(job, result)
        # No supplier job is in flight here, so a cancelled order cannot also be bought.
        self.bank_orders.apply_cancellations()
        notice = self.bank_orders.notice()
        if notice:
            try:
                self.bank_order_status(notice["buyer"], notice["code"])
            except TelegramError:
                self.bank_orders.notified(notice["code"], False)
            else:
                self.bank_orders.notified(notice["code"], True)
                if self.settings.notify_orders and notice["state"] in {"fulfilled", "review"}:
                    heading = "🛒 Đơn mới" if notice["state"] == "fulfilled" else "⚠️ Đơn cần đối soát"
                    self.notify_admins(f"{heading} {notice['code']}\n{notice['title']} ×{notice['quantity']} · "
                                       f"{vnd(notice['amount'])}\nKhách {notice['buyer']}")
        deposit = self.bank_orders.topup_notice()
        if deposit:
            try:
                self.topup_status(deposit["buyer"], deposit["code"])
            except TelegramError:
                self.bank_orders.topup_notified(deposit["code"], False)
            else:
                self.bank_orders.topup_notified(deposit["code"], True)
                if self.settings.notify_orders and deposit["state"] == "credited":
                    credit = deposit["received_amount"] if deposit["channel"] == "sepay" else deposit["amount"]
                    self.notify_admins(f"💰 Nạp ví {deposit['code']} · {vnd(credit)}\nKhách {deposit['buyer']}")
        job = self.bank_orders.next_job()
        if job:
            if job.get("kind") == "topup" and job["channel"] in BINANCE_CHANNELS:
                if not self.settings.binance or not self.settings.binance.can_read:
                    return False
                work = self.executor.submit(binance_transfer_for, self.settings.binance, job)
            elif job["state"] in {"pending", "expired"}:
                if not self.settings.sepay or not self.settings.sepay.ready:
                    return False
                work = self.executor.submit(transfer_for, self.settings.sepay, job)
            elif job.get("product_id", "").startswith(OWN_PREFIX):
                product = self.store.product(job["product_id"].removeprefix(OWN_PREFIX))
                if product and product["kind"] == "slot":
                    if self.bank_orders.hold_for_shop(job) and self.settings.notify_orders:
                        email = json.loads(job["purchase_data"]).get("customer_email", "")
                        self.notify_admins(f"🎟 Đơn slot {job['code']}\n{job['title']} · {vnd(job['amount'])}\nEmail: {email}\n"
                                           "Làm xong bấm Đã xong trong trang quản trị › Đơn hàng.")
                    return True
                if not self.bank_orders.deliver_stock(job):
                    self.bank_orders.finish(job, Fulfillment("rejected"))
                elif self.settings.notify_soldout and not self.store.product(job["product_id"].removeprefix(OWN_PREFIX))["stock"]:
                    self.notify_admins(f"📦 Hết hàng: {job['title']}\nNhập thêm tài khoản trong trang quản trị › Sản phẩm.")
                return True
            elif job.get("product_id", "").startswith(MARKET_PREFIX):
                params = json.loads(job["purchase_data"])
                route = params.pop("_direct", None)
                if route is not None:
                    key = self.settings.supplier_key
                    if not key or source_ref(key) != route["key_id"]:
                        LOG.warning("Canboso key changed, review order %s before delivery", job["code"])
                        self.bank_orders.finish(job, Fulfillment("review", provider_code=job.get("provider_code")))
                        return True
                    job["direct"] = True
                    source_job = {**job, "product_id": route["sku"], "purchase_data": json.dumps(params)}
                    self.bank_job = (job, self.executor.submit(fulfill_order, key, source_job, self.settings.test))
                    return True
                listing = self.market.source_listing(job["product_id"]) if self.market else None
                if listing is None:
                    delivery = self.market.deliver(self.settings.market_account, job) if self.market else None
                    self.bank_orders.finish(job, Fulfillment("fulfilled", delivery) if delivery else Fulfillment("rejected"))
                    return True
                work = self.executor.submit(fulfill_order, self.market.source_settings()["key"], {**job, "product_id": listing["sku"]},
                                            self.settings.test)
            else:
                work = self.executor.submit(fulfill_order, self.settings.supplier_key, job, self.settings.test)
            self.bank_job = (job, work)
        return bool(self.bank_job)

    def catalog_source(self):
        """Shared catalog refreshes at checkout. Private catalogs use the shop's timer."""
        if self.market and not self.settings.canboso_direct:
            return self.market.source_settings()["key"], 0
        return self.settings.supplier_key, self.settings.sync_seconds

    def process_payment_work(self):
        row = self.store.next_payment_work()
        if row is None:
            return False
        charge, chat, status = row["charge"], row["buyer"], row["status"]
        try:
            if status == "refund_pending":
                try:
                    self.api.call("refundStarPayment", user_id=chat, telegram_payment_charge_id=charge)
                except TelegramError as error:
                    if "CHARGE_ALREADY_REFUNDED" not in error.description.upper():
                        raise
                self.store.mark_refunded(charge)
                return True
            if status == "paid":
                self.delivery(chat, row)
            else:
                self.send(chat, translator(self.store.language(chat))("stars_refund_notice"))
        except TelegramError as error:
            LOG.warning("Chưa xử lý xong %s (%s)", status, error.code)
            self.store.record_notice(charge, sent=False, delay=max(60, error.retry_after))
        else:
            self.store.record_notice(charge, sent=True)
        return True

    def run(self, reload_settings=None, *, on_ready=None, refresh_branding=None):
        offset = 0
        poll_timeout = 0
        while True:
            try:
                if reload_settings is not None:
                    settings = reload_settings(self.settings)
                    if settings.token != self.settings.token:
                        self.api = Telegram(settings)
                    if refresh_branding and (settings.brand_logos, settings.admin_ids) != (self.settings.brand_logos, self.settings.admin_ids):
                        self.brand_icons, self.menu_icons = refresh_branding(settings, self.api)
                    self.settings = settings
                if self.sync and (source := self.catalog_source()) != (self.sync.key, self.sync.seconds):
                    if self.sync.future is not None:
                        self.sync.future.cancel()
                    self.sync.configure(*source)
                updates = self.api.call("getUpdates", offset=offset, timeout=poll_timeout, limit=30, request_timeout=15,
                                        allowed_updates=["message", "callback_query", "pre_checkout_query"])
                if on_ready is not None:
                    on_ready()
                    on_ready = None
                # A checkout has a short response deadline even when the update queue is busy.
                for update in updates:
                    if "pre_checkout_query" in update:
                        self.handle_update(update)
                for update in updates:
                    if "pre_checkout_query" not in update:
                        self.handle_update(update)
                    offset = update["update_id"] + 1
                bank_pending = self.process_bank_work()
                poll_timeout = 0 if self.process_payment_work() else 8
                sepay_pending = self.process_sepay_lookup()
                self.process_catalog_sync()
                catalog_pending = self.process_catalog_work()
                broadcast_pending = self.process_broadcast()
                warranty_pending = self.process_warranty_notices()
                self.process_shop_extras()
                if (bank_pending or sepay_pending or catalog_pending or broadcast_pending or warranty_pending
                        or self.catalog_refreshes) and poll_timeout:
                    poll_timeout = 1
            except TelegramError as error:
                if error.code in {401, 404, 409}:
                    raise
                LOG.warning("Telegram tạm thời không phản hồi (%s)", error.code)
                sleep(max(2, error.retry_after))
            except sqlite3.OperationalError:
                LOG.exception("Lỗi truy cập kho, sẽ thử lại")
                sleep(2)

    def handle_update(self, update):
        try:
            self.update(update)
        except TelegramError as error:
            LOG.warning("Telegram chưa thực hiện được yêu cầu (%s)", error.code)
