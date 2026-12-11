import argparse
import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from binance_topups import (BINANCE_CHANNELS, USDT_UNIT, BinanceError, BinanceTopups, binance_transfer_for,
                            usdt_label, usdt_units)
from bot_i18n import EN_ORDER_STATES, EN_TOPUP_STATES, LANGUAGES, MESSAGES, translator
from catalog_navigation import BRAND_MARKERS, BRANDS, brand_sort_key, product_brand, search_text
from sepay import Sepay, SepayError
from sepay_orders import (BankOrders, MAX_TOPUP, MAX_WITHDRAWAL, QUOTE_SECONDS, STATES, TOPUP_STATES, VN_TIME,
                          WITHDRAWAL_CODE, SupplierFundsUnavailable, fetch_qr_image, qr_details, transfer_for)
from shop_store import ShopStore
from supplier import (GROUPS, CatalogError, SupplierCatalog, SupplierProduct, accepts_quantity, fetch_balance, fetch_products,
                      fulfill_order, purchase_fields, purchase_parameters, sale_cost, source_ref, valid_purchase_input)


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
BRAND_ICON_FILE = ROOT / "brand-icons.json"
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
ADMIN_HELP = (
    "/product SKU | Giá Stars | Tên sản phẩm | Nhóm — Tạo hoặc cập nhật, nhóm có thể bỏ trống\n"
    "/restock SKU — Nhập kho, mỗi mã ở một dòng bên dưới lệnh\n"
    "/announce SKU — Đăng sản phẩm lên kênh\n"
    "/hide SKU — Ẩn sản phẩm\n"
    "/refund MA_DON — Yêu cầu hoàn Stars cho một đơn\n"
    "/sync — Đồng bộ danh mục Canboso\n"
    "/sepay — Đối soát tiền vào SePay\n"
    "/sepay qr — Xem QR VietinBank đã liên kết"
)


def read_config():
    dotenv = ROOT / ".env"
    values = {}
    if dotenv.exists():
        for line in dotenv.read_text(encoding="utf-8-sig").splitlines():
            key, separator, value = line.partition("=")
            if separator and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip()
    values.update(os.environ)
    return values


@dataclass(frozen=True)
class Settings:
    token: str
    admin_ids: frozenset
    shop_name: str
    announce_chat: str | int | None
    support_username: str
    test: bool
    supplier_key: str = ""
    sync_seconds: int = 900
    sepay: Sepay | None = None
    qr_account: str = ""
    qr_bank: str = ""
    qr_prefix: str = ""
    binance: BinanceTopups | None = None

    @classmethod
    def load(cls):
        values = read_config()
        token = values.get("BOT_TOKEN", "").strip()
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token):
            raise ValueError("Điền token của bot mới từ @BotFather vào BOT_TOKEN trong .env.")
        try:
            admins = frozenset(int(value) for value in values.get("ADMIN_IDS", "").split(",") if value.strip())
        except ValueError:
            raise ValueError("ADMIN_IDS phải là các ID số, phân cách bằng dấu phẩy.") from None
        chat = values.get("ANNOUNCE_CHAT", "").strip()
        if re.fullmatch(r"-?[0-9]+", chat):
            chat = int(chat)
        elif chat and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", chat):
            raise ValueError("ANNOUNCE_CHAT phải là @username hoặc ID số của kênh.")
        support = values.get("SUPPORT_USERNAME", "").strip().lstrip("@")
        if support and not re.fullmatch(r"[A-Za-z0-9_]{5,32}", support):
            raise ValueError("SUPPORT_USERNAME phải là username Telegram.")
        name = values.get("SHOP_NAME", "").strip() or "Tiệm Mã Số"
        test = values.get("TELEGRAM_TEST", "0") == "1"
        seconds = values.get("CANBOSO_SYNC_SECONDS", "900").strip()
        if not re.fullmatch(r"[0-9]{1,9}", seconds):
            raise ValueError("CANBOSO_SYNC_SECONDS phải là số giây nguyên từ 0 trở lên.")
        return cls(token, admins, name[:64], chat or None, support, test,
                   values.get("CANBOSO_API_KEY", "").strip(), int(seconds),
                   Sepay(values.get("SEPAY_API_TOKEN", "").strip(),
                         values.get("SEPAY_BANK_ACCOUNT_ID", "").strip(),
                         values.get("SEPAY_SANDBOX", "0") == "1"),
                   values.get("SEPAY_QR_ACCOUNT", "").strip(), values.get("SEPAY_QR_BANK", "").strip(),
                   values.get("SEPAY_QR_PREFIX", "").strip(), None if test else BinanceTopups.from_config(values))


class TelegramError(Exception):
    def __init__(self, code, description, retry_after=0):
        self.code = code
        self.description = description
        self.retry_after = retry_after
        super().__init__(f"Telegram API ({code})")


class Telegram:
    def __init__(self, settings):
        environment = "test/" if settings.test else ""
        self.endpoint = f"https://api.telegram.org/bot{settings.token}/{environment}"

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
        request = Request(self.endpoint + method, data=content, headers={"Content-Type": content_type})
        try:
            with urlopen(request, timeout=request_timeout) as response:
                result = json.load(response)
        except HTTPError as error:
            with error:
                try:
                    result = json.load(error)
                except (OSError, ValueError):
                    raise TelegramError(error.code, "Phản hồi HTTP không hợp lệ") from None
        except (URLError, OSError, ValueError):
            raise TelegramError(0, "Mất kết nối với Telegram") from None
        if not result.get("ok"):
            raise TelegramError(result.get("error_code", 0), result.get("description", ""),
                                result.get("parameters", {}).get("retry_after", 0))
        return result["result"]


def vnd(amount):
    return f"{amount:,}".replace(",", ".") + " ₫"


def keyboard(*rows):
    return {"inline_keyboard": list(rows)}


def button(text, action):
    return {"text": text, "callback_data": action}


def load_brand_icons():
    try:
        config = json.loads(BRAND_ICON_FILE.read_text(encoding="utf-8"))
        return {key: icon for key, icon in config["emoji_ids"].items()
                if key in BRANDS and isinstance(icon, str) and re.fullmatch(r"[0-9]{1,20}", icon)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        LOG.warning("Không đọc được cấu hình logo danh mục.")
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
             or (view == "q" and SEARCH_TERM.fullmatch(key)))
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
            CatalogMessage(self.heading, first, self.footer, self.offset, self.total),
            CatalogMessage(self.heading, second, self.footer, next_offset, self.total),
        )


def catalog_row_size(row):
    return 12 + sum(16 + len(part["text"].encode()) + len(part["callback_data"].encode())
                    + (12 if "icon_custom_emoji_id" in part else 0) for part in row)


def catalog_markup_too_long(error, message):
    return error.code == 400 and "reply markup is too long" in error.description.lower() and len(message.rows) > 1


class CatalogSync:
    def __init__(self, catalog, executor, key, seconds):
        self.catalog = catalog
        self.executor = executor
        self.key = key
        self.seconds = seconds
        self.future = None
        self.next_run = 0
        self.retry_until = 0
        self.notify_chat = None
        self.paused = False

    def request(self, chat):
        if not self.key:
            return "Điền CANBOSO_API_KEY rồi khởi động lại bot để đồng bộ."
        if self.future is not None:
            self.notify_chat = chat
            return "Danh mục đang được đồng bộ."
        if monotonic() < self.retry_until:
            return "API đang giới hạn lượt gọi. Giữ nguyên danh mục hiện tại trong thời gian chờ."
        self.notify_chat = chat
        self.future = self.executor.submit(fetch_products, self.key)
        return "Đang tải danh mục từ Canboso…"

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
            status = f"Đã cập nhật {len(products)} sản phẩm từ Canboso."
            self.paused = False
        except CatalogError as error:
            status = str(error)
            self.retry_until = monotonic() + error.retry_after
            self.paused = error.credentials_invalid
            LOG.warning("Đồng bộ Canboso: %s", status)
        self.next_run = max(monotonic() + self.seconds, self.retry_until)
        chat = self.notify_chat
        self.future = None
        self.notify_chat = None
        return (chat, status) if chat is not None else None

    def checkout_snapshot(self):
        fetched, products = self.catalog.load()
        if fetched and time() - fetched <= 60:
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
    def __init__(self, api, store, settings, username, sync=None, *, brand_icons=None, executor=None, bank_orders=None):
        self.api = api
        self.store = store
        self.settings = settings
        self.username = username
        self.sync = sync
        self.brand_icons = brand_icons or {}
        self.catalog_deliveries = {}
        self.executor = executor
        self.sepay_lookup = None
        self.bank_orders = bank_orders
        self.bank_job = None
        self.topup_prompts = {}
        self.crypto_topup_prompts = {}
        self.purchase_drafts = {}
        self.balance_retry_after = 0

    def send(self, chat, text, **params):
        return self.api.call("sendMessage", chat_id=chat, text=text,
                             link_preview_options={"is_disabled": True}, **params)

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
        rows = [
            [button(t("shop"), "shop:0")],
            [button(t("profile"), "profile"), button(t("orders"), "orders")],
            [button(t("support"), "support"), button(t("warranty"), "warranty")],
            [button(t("language"), "lang")],
        ]
        if self.bank_orders:
            rows.insert(1, [button(t("wallet"), "wallet")])
        if chat in self.settings.admin_ids:
            rows.append([button(t("sepay_admin"), "sepay")])
        text = f"🛍 <b>{escape(self.settings.shop_name)}</b>"
        if language_changed:
            text += f"\n\n{t('language_saved')}"
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def show_catalog_message(self, chat, message, message_id=None):
        self.show(chat, message.text(), message.rows + message.footer, message_id, parse_mode="HTML")

    def deliver_catalog(self, chat, text, rows, footer, message_id=None):
        limit = CATALOG_BUTTON_LIMIT - sum(map(len, footer))
        budget = CATALOG_MARKUP_BUDGET - sum(map(catalog_row_size, footer))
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
        delay = CATALOG_SEND_INTERVAL
        first = messages.popleft()
        try:
            self.show_catalog_message(chat, first, message_id)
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

    def catalog_groups(self, chat, message_id=None):
        local = self.store.products(limit=-1, in_stock=True)
        if self.sync and not local:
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
            label = f"{product['price']} ⭐ · 📦 {product['stock']}"
            rows.append([button(f"{product['name']} · {label}", f"item:{product['sku']}")])
        footer = []
        if self.store.categories():
            footer.append([button(t("groups_back"), "shop:0")])
        elif self.sync:
            footer.append([button(t("supplier_products"), "sourceopen")])
        footer.append([button(t("menu"), "home")])
        text = t("choose_product" if products else "empty_category")
        self.deliver_catalog(chat, text, rows, footer, message_id)

    def source_stock(self, snapshot=None):
        fetched, products = self.sync.catalog.load() if snapshot is None else snapshot
        offers = self.bank_orders.offers() if self.bank_orders else {}
        available = []
        for product in products:
            count = product.available or 0
            offer = offers.get(product.product_id)
            if count > 0 and offer:
                count = self.bank_orders.remaining(product, offer)
            if count >= product.purchase_requirements.get("quantityFixed", 1):
                available.append((product, count))
        return fetched, available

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
        brand_counts = Counter(product_brand(product.name) for product in products)
        brands = sorted(brand_counts, key=brand_sort_key)
        brand_buttons = []
        for key in brands:
            name = t("group_other") if key == "other" else BRANDS[key]
            title = f"{name} · {brand_counts[key]}"
            if key not in self.brand_icons:
                title = f"{BRAND_MARKERS.get(key, '🔹')} {title}"
            entry = button(title, f"sl:b:0:0:{key}")
            if key in self.brand_icons:
                entry["icon_custom_emoji_id"] = self.brand_icons[key]
            brand_buttons.append(entry)
        rows = [brand_buttons[index:index + 3] for index in range(0, len(brand_buttons), 3)]
        footer = []
        if products:
            footer.append([button(t("search"), "sourcefind"), button(t("by_type"), "sourcetypes")])
        if self.store.products(limit=1, in_stock=True):
            footer.append([button(t("local_stock"), "shop:0")])
        final_row = [button(t("menu"), "home")]
        if chat in self.settings.admin_ids:
            final_row.append(button(t("sync"), "sync"))
        footer.append(final_row)
        heading = f"<b>{t('catalog_title')}</b>"
        if fetched is None:
            text = f"{heading}\n\n{t('catalog_empty')}"
        else:
            updated = datetime.fromtimestamp(fetched, timezone(timedelta(hours=7))).strftime("%d/%m/%Y %H:%M")
            details = t("catalog_summary", count=len(products), brands=len(brands), updated=updated)
            text = f"{heading}\n{details}"
        self.deliver_catalog(chat, text, rows, footer, message_id)

    def source_listing(self, chat, view, key, message_id=None):
        if self.sync is None:
            return
        t = translator(self.store.language(chat))
        self.catalog_deliveries.pop(chat, None)
        _, stock = self.source_stock()
        if view == "b":
            results = [entry for entry in stock if product_brand(entry[0].name) == key]
            heading, back = (t("group_other") if key == "other" else BRANDS[key]), "source"
        elif view == "t":
            results = stock if key == "all" else [entry for entry in stock if entry[0].group == key]
            heading = t("all_products" if key == "all" else f"group_{key}")
            back = "source" if key == "all" else "sourcetypes"
        else:
            terms = key.split()
            results = []
            for item, count in stock:
                haystack = search_text(f"{item.name} {BRANDS[product_brand(item.name)]}")
                if all(term in haystack for term in terms):
                    results.append((item, count))
            heading, back = t("search_results", query=key), "source"
        footer = [button(t("catalog_back"), back)]
        if view == "q":
            footer.append(button(t("search_again"), "sourcefind"))
        rows = []
        for item, count in results:
            detail = f"si:{source_ref(item.product_id)}"
            return_path = f"sl:{view}:0:0:{key}"
            if len(f"{detail}:{return_path}") <= 64:
                detail = f"{detail}:{return_path}"
            name = item.name if len(item.name) <= 31 else item.name[:30].rstrip() + "…"
            rows.append([button(f"{item.compact_price()} · 📦 {count} · {name}", detail)])
        multi_message = (len(rows) + len(footer) > CATALOG_BUTTON_LIMIT
                         or sum(map(catalog_row_size, rows)) + catalog_row_size(footer) > CATALOG_MARKUP_BUDGET)
        if multi_message:
            footer[0] = button(t("catalog_back"), f"{back}new")
            for row in rows:
                row[0]["callback_data"] = row[0]["callback_data"].split(":sl:", 1)[0]
        text = f"<b>{escape(heading)}</b>\n{t('items_in_stock', count=len(results))}"
        if not results:
            text += f"\n\n{t('no_results')}"
        self.deliver_catalog(chat, text, rows, [footer], message_id)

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
        price = sale_cost(product) if self.bank_orders else None
        choose_quantity = price is not None and accepts_quantity(product)
        detail = (t("price_stock", price=vnd(price), stock=count) if price is not None else
                  t("supplier_price_stock", price=product.price_label(), stock=count))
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
        text = t("quantity_prompt", name=draft.product.name, price=vnd(draft.price), stock=stock)
        if invalid:
            text = f"{t('quantity_invalid', stock=stock)}\n\n{text}"
        result = self.send(chat, text, reply_markup={"force_reply": True, "input_field_placeholder": t("quantity")})
        draft.prompt_id = result["message_id"]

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
        unit_price = sale_cost(product)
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
        total = sale_cost(product, quantity=quantity)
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
        if not self.bank_orders or not self.sync or not settings.supplier_key:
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
        if method in {"bank", "wallet"} and not settings.test:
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
            self.send(chat, t("quantity_changed_stock", stock=count),
                      reply_markup=keyboard([button(t("change_quantity"), f"sq:{reference}")]))
            return
        if quantity is None and accepts_quantity(product) and (unit_price := sale_cost(product)) is not None:
            draft = self.start_purchase_draft(chat, product, unit_price)
            self.prompt_purchase_quantity(chat, draft, count)
            return
        current = sale_cost(product, quantity=quantity)
        if current is None:
            self.send(chat, t("checkout_unquoted"))
            return
        if count < product.purchase_requirements.get("quantityFixed", 1):
            self.send(chat, t("sold_out"))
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
            if not settings.test:
                if monotonic() < self.balance_retry_after:
                    raise SupplierFundsUnavailable
                balance = fetch_balance(settings.supplier_key)
            if method == "wallet":
                status, order = self.bank_orders.create_wallet_order(chat, product, price, checkout_message, inputs=inputs,
                                                                    quantity=quantity, supplier_balance=balance)
            else:
                order = self.bank_orders.create(chat, product, expected_price=price, checkout_message=checkout_message,
                                                inputs=inputs, quantity=quantity, supplier_balance=balance)
        except CatalogError as error:
            self.balance_retry_after = monotonic() + max(10, error.retry_after)
            self.send(chat, t("supplier_funds_unavailable"))
            return
        except SupplierFundsUnavailable:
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
        rows.append([button(t("withdraw"), "withdraw")])
        for row in self.bank_orders.topups(chat):
            if row["state"] in {"pending", "review"}:
                expired = row["state"] == "pending" and row["created"] + QUOTE_SECONDS <= time()
                state = t("expired") if expired else states[row["state"]]
                amount = usdt_label(row["crypto_units"]) if row["channel"] in BINANCE_CHANNELS else vnd(row["amount"])
                rows.append([button(f"{row['code']} · {amount} · {state}", f"wt:{row['code']}")])
        for row in self.bank_orders.withdrawals(chat):
            state = t(f"withdraw_{row['state']}")
            rows.append([button(f"{row['code']} · {vnd(row['amount'])} · {state}", f"wdr:{row['code']}")])
        rows.append([button(t("wallet_refresh"), "walletrefresh"), button(t("menu"), "home")])
        if type(message_id) is int:
            self.show(chat, "\n".join(lines), rows, message_id, parse_mode="HTML")
        else:
            self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_withdrawal(self, chat):
        t = translator(self.store.language(chat))
        if not self.bank_orders:
            self.send(chat, t("wallet_unavailable"))
            return
        self.send(chat, t("withdraw_prompt"), protect_content=True, reply_markup={"force_reply": True})

    def request_withdrawal(self, chat, message_id, text):
        t = translator(self.store.language(chat))
        if not self.bank_orders:
            return
        try:
            amount, bank, account, holder = (part.strip() for part in text.split("|"))
            if not re.fullmatch(r"[0-9]{1,9}|[0-9]{1,3}(?:[.,][0-9]{3}){1,2}", amount):
                raise ValueError
            if not bank.isprintable() or not holder.isprintable():
                raise ValueError
            status, row = self.bank_orders.request_withdrawal(
                chat, message_id, int(amount.replace(".", "").replace(",", "")), bank, account, holder
            )
        except ValueError:
            self.send(chat, t("withdraw_invalid", max=vnd(MAX_WITHDRAWAL)))
            return
        if status == "balance":
            self.send(chat, t("withdraw_balance", balance=vnd(self.bank_orders.balance(chat))), protect_content=True)
            return
        self.withdrawal_status(chat, row["code"])

    def withdrawal_status(self, chat, code):
        t = translator(self.store.language(chat))
        row = self.bank_orders.withdrawal(code, chat) if self.bank_orders else None
        if row is None:
            self.send(chat, t("withdraw_missing"))
            return
        state = t(f"withdraw_{row['state']}")
        balance = vnd(self.bank_orders.balance(chat))
        text = f"{code} · {vnd(row['amount'])}\n{state}\n{t('wallet_balance')} {balance}"
        self.send(chat, text, protect_content=True, reply_markup=keyboard([button(t("your_wallet"), "wallet")]))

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
        payment = (f"{usdt_label(row['crypto_units'])} → {vnd(row['amount'])}"
                   if row["channel"] in BINANCE_CHANNELS else vnd(row["amount"]))
        text = f"{code} · {payment}\n{status}"
        if row["state"] == "credited":
            text += f"\n{t('wallet_balance')} {vnd(self.bank_orders.balance(chat))}."
        if row["state"] == "review":
            text += f"\n{t('topup_review')}"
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
            return
        status = (EN_ORDER_STATES if language == "en" else STATES).get(order["state"], order["state"])
        if order["state"] == "pending" and order["created"] + QUOTE_SECONDS <= int(time()):
            status = t("transfer_expired")
        text = f"{code} · {status}"
        if order["state"] == "review" and order["attempts"] > 0 and order["transaction_id"]:
            text += f"\n{t('bank_payment_review', amount=vnd(order['amount']))}"
        self.send(chat, f"{text}\n{t('order_support')}")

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
            self.send(chat, ADMIN_HELP)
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

    def support(self, chat, text):
        t = translator(self.store.language(chat))
        if self.settings.support_username:
            self.send(chat, t("contact_support", user=self.settings.support_username))
            return
        if not text:
            self.send(chat, t("support_help"))
            return
        sent = False
        for admin_id in self.settings.admin_ids:
            try:
                self.send(admin_id, f"Hỗ trợ thanh toán từ Telegram ID {chat}\n\n{text[:2000]}",
                          reply_markup=keyboard([{"text": "Mở chat với khách", "url": f"tg://user?id={chat}"}]))
                sent = True
            except TelegramError as error:
                LOG.warning("Lỗi chuyển yêu cầu hỗ trợ (%s)", error.code)
        self.send(chat, t("support_sent" if sent else "support_error"))

    def warranty(self, chat):
        self.send(chat, translator(self.store.language(chat))("warranty_help"))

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
        self.api.call("answerCallbackQuery", callback_query_id=query["id"])
        if message.get("chat", {}).get("id") != chat:
            return
        self.store.remember_customer(query["from"])
        action, _, value = query.get("data", "").partition(":")
        message_id = None if message.get("photo") else message.get("message_id")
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
            self.show(chat, f"{t('profile')}\n\nTelegram ID: {chat}",
                      [[button(t("orders"), "orders")], [button(t("menu"), "home")]], message_id)
        elif action == "orders":
            self.purchases(chat, "")
        elif action == "wallet":
            self.wallet(chat)
        elif action == "walletrefresh":
            self.wallet(chat, message_id)
        elif action == "topup":
            self.prompt_topup(chat)
        elif action == "withdraw":
            self.prompt_withdrawal(chat)
        elif action == "wdr" and WITHDRAWAL_CODE.fullmatch(value):
            self.withdrawal_status(chat, value)
        elif action == "bt" and value in BINANCE_CHANNELS:
            self.prompt_crypto_topup(chat, value)
        elif action in {"wt", "wr"} and TOPUP_ID.fullmatch(value):
            self.topup_status(chat, value, resend=action == "wr")
        elif action == "support":
            self.support(chat, "")
        elif action == "warranty":
            self.warranty(chat)
        elif action in {"source", "sourceopen", "sourcenew"}:
            if not value or SOURCE_PAGE.fullmatch(value):
                self.source_catalog(chat, None if action == "sourcenew" else message_id)
        elif action in {"sourcetypes", "sourcetypesnew"}:
            target = message_id if action == "sourcetypes" else None
            self.source_catalog(chat, target, by_type=True)
        elif action == "sourcefind":
            self.source_search(chat)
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
        if (text and not text.startswith("/") and bot_reply and replied.get("text") in MESSAGES["withdraw_prompt"]
                and type(message.get("message_id")) is int):
            self.request_withdrawal(chat, message["message_id"], text)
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
        if text and not text.startswith("/") and (self.topup_prompts.get(chat, 0) > monotonic() or (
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
        elif command == "/rut":
            self.prompt_withdrawal(chat)
        elif command == "/nap":
            if args:
                self.create_topup(chat, args)
            else:
                self.prompt_topup(chat)
        elif command == "/huy":
            cancelled_purchase = self.purchase_drafts.pop(chat, None) is not None
            self.topup_prompts.pop(chat, None)
            self.crypto_topup_prompts.pop(chat, None)
            t = translator(self.store.language(chat))
            self.send(chat, t("purchase_cancelled" if cancelled_purchase else "topup_cancelled"))
        elif command == "/paysupport":
            self.support(chat, args)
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
            elif job["state"] == "pending":
                self.bank_orders.record_transfer(job["code"], result)
            else:
                self.bank_orders.finish(job, result)
        notice = self.bank_orders.notice()
        if notice:
            try:
                self.bank_order_status(notice["buyer"], notice["code"])
            except TelegramError:
                self.bank_orders.notified(notice["code"], False)
            else:
                self.bank_orders.notified(notice["code"], True)
        deposit = self.bank_orders.topup_notice()
        if deposit:
            try:
                self.topup_status(deposit["buyer"], deposit["code"])
            except TelegramError:
                self.bank_orders.topup_notified(deposit["code"], False)
            else:
                self.bank_orders.topup_notified(deposit["code"], True)
        withdrawal = self.bank_orders.withdrawal_notice()
        if withdrawal:
            try:
                self.withdrawal_status(withdrawal["buyer"], withdrawal["code"])
            except TelegramError:
                self.bank_orders.withdrawal_notified(withdrawal["code"], False)
            else:
                self.bank_orders.withdrawal_notified(withdrawal["code"], True)
        job = self.bank_orders.next_job()
        if job:
            if job.get("kind") == "topup" and job["channel"] in BINANCE_CHANNELS:
                if not self.settings.binance or not self.settings.binance.can_read:
                    return False
                work = self.executor.submit(binance_transfer_for, self.settings.binance, job)
            elif job["state"] == "pending":
                if not self.settings.sepay or not self.settings.sepay.ready:
                    return False
                work = self.executor.submit(transfer_for, self.settings.sepay, job)
            else:
                work = self.executor.submit(fulfill_order, self.settings.supplier_key, job, self.settings.test)
            self.bank_job = (job, work)
        return bool(self.bank_job)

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

    def run(self):
        offset = 0
        poll_timeout = 0
        while True:
            try:
                updates = self.api.call("getUpdates", offset=offset, timeout=poll_timeout, limit=30, request_timeout=15,
                                        allowed_updates=["message", "callback_query", "pre_checkout_query"])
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
                catalog_pending = self.process_catalog_work()
                if (bank_pending or sepay_pending or catalog_pending) and poll_timeout:
                    poll_timeout = 1
                if self.sync:
                    notice = self.sync.tick()
                    if notice:
                        self.send(*notice)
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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Cửa hàng Telegram")
    parser.add_argument("--sync-products", action="store_true", help="Đồng bộ danh mục Canboso và thoát")
    args = parser.parse_args()
    try:
        if args.sync_products:
            products = fetch_products(read_config().get("CANBOSO_API_KEY", "").strip())
            DATA.mkdir(exist_ok=True)
            catalog = SupplierCatalog(DATA / "canboso.sqlite3")
            try:
                catalog.save(products)
            finally:
                catalog.close()
            LOG.info("Đã cập nhật %s sản phẩm từ Canboso.", len(products))
            return 0
        settings = Settings.load()
        api = Telegram(settings)
        identity = api.call("getMe")
        api.call("setMyCommands", commands=[
            {"command": "start", "description": "Mở cửa hàng"},
            {"command": "shop", "description": "Danh mục sản phẩm"},
            {"command": "search", "description": "Tìm sản phẩm theo tên"},
            {"command": "orders", "description": "Đơn hàng và mã đã mua"},
            {"command": "vi", "description": "Xem số dư ví"},
            {"command": "nap", "description": "Nạp vào ví qua SePay"},
            {"command": "rut", "description": "Yêu cầu rút tiền từ ví"},
            {"command": "lang", "description": "Ngôn ngữ / Language"},
            {"command": "paysupport", "description": "Hỗ trợ thanh toán"},
        ])
        DATA.mkdir(exist_ok=True)
        path = DATA / (f"shop-test-{identity['id']}.sqlite3" if settings.test else f"shop-{identity['id']}.sqlite3")
        catalog = SupplierCatalog(DATA / "canboso.sqlite3")
        store = ShopStore(path)
        try:
            LOG.info("@%s đã chạy. Ctrl+C để dừng.", identity["username"])
            if not settings.admin_ids:
                LOG.info("Gửi /id trong chat với bot rồi điền ADMIN_IDS vào .env và khởi động lại.")
            with ThreadPoolExecutor(max_workers=3) as executor:
                sync = CatalogSync(catalog, executor, settings.supplier_key, settings.sync_seconds)
                brand_icons = load_brand_icons()
                if brand_icons and not can_use_button_logos(api, identity, settings.admin_ids):
                    brand_icons = {}
                ShopBot(api, store, settings, identity["username"], sync,
                        brand_icons=brand_icons, executor=executor,
                        bank_orders=BankOrders(store)).run()
        finally:
            store.close()
            catalog.close()
    except KeyboardInterrupt:
        LOG.info("Đã dừng bot.")
    except ValueError as error:
        LOG.error("%s", error)
        return 1
    except CatalogError as error:
        LOG.error("%s", error)
        return 1
    except TelegramError as error:
        if error.code == 409:
            LOG.error("Token đang chạy ở phiên khác hoặc có webhook. Dùng token của bot mới, hoặc dừng phiên cũ.")
        else:
            LOG.error("Không kết nối được Bot API (%s). Kiểm tra token và kết nối mạng.", error.code)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
