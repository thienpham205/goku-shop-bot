import json
import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from html import escape
from http.client import HTTPException, HTTPSConnection, RemoteDisconnected
import threading
from time import monotonic, sleep, time
from uuid import uuid4

from app.bot.i18n import EN_ORDER_STATES, EN_TOPUP_STATES, LANGUAGES, MESSAGES, translator
from app.bot.navigation import (
    BRAND_KEYS, BRAND_MARKERS, BRANDS, CUSTOM_FOLDER, brand_sort_key, folder_design, folder_look, gemini_button, listing_brands,
    listing_label, product_brand, search_text,
)
from app.config import APP_DIR
from app.services.excel import workbook
from app.services.market import WAITING, Market, provider_kind
from app.services.providers import fulfill as fulfill_provider
from app.services.payments.binance import (
    BINANCE_CHANNELS, USDT_UNIT, BinanceError, binance_transfer_for, usdt_label, usdt_units,
)
from app.services.payments.sepay import SepayError
from app.services.payments.sepay_orders import (
    DIRECT_SECONDS, MAX_TOPUP, QUOTE_SECONDS, STATES, TOPUP_STATES, VN_TIME,
    SupplierFundsUnavailable, fetch_qr_image, promotions, qr_details, shop_price, transfer_for, usdt_cents,
)
from app.services.shop import GLOBAL_BOT, HANDMADE, VN_BOT
from app.services.supplier import (
    GROUPS, MARKET_PREFIX, OWN_PREFIX, CatalogError, Fulfillment, SupplierProduct, accepts_quantity, fetch_balance, fetch_products,
    format_stock, fulfill_order, purchase_fields, purchase_parameters, sale_cost, source_ref, valid_purchase_input,
)


BRAND_ICON_FILE = APP_DIR / "assets" / "brand-icons.json"
# Telegram's animated version of each emoji (without its U+FE0F): the ids of the custom emoji shown in its place.
ANIMATED_EMOJI = json.loads((APP_DIR / "assets" / "animated-emoji.json").read_text(encoding="utf-8"))
EMOJI = re.compile("(?<!\u200d)(" + "|".join(map(re.escape, sorted(ANIMATED_EMOJI, key=len, reverse=True)))
                   + ")\ufe0f?(?![\u200d\U0001F3FB-\U0001F3FF])")
NO_EMOJI = re.compile(r"(<tg-emoji.*?</tg-emoji>|<pre.*?</pre>|<code.*?</code>|<[^>]*>)", re.DOTALL)  # tags, and what takes no emoji
SKU = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ORDER_ID = re.compile(r"[a-f0-9]{32}")
LOG = logging.getLogger("shop")
TOPUP_ID = re.compile(r"TMSW[0-9A-F]{12}")
TX_REFERENCE = re.compile(r"[A-Za-z0-9_-]{6,128}")
PAYMENT_CHOICE = re.compile(r"([a-f0-9]{24}):([1-9][0-9]{0,18})(?::([1-9][0-9]{0,9}))?")
DIRECT_CHOICE = re.compile(f"({'|'.join(BINANCE_CHANNELS)}):{PAYMENT_CHOICE.pattern}")
SOURCE_PAGE = re.compile(r"[0-9]{1,6}")
SEARCH_TERM = re.compile(r"[a-z0-9][a-z0-9 ]{0,39}")
BANK_ORDER = re.compile(r"TMS[0-9A-F]{12}")
EMAIL = re.compile(r"[^\s@|:;,]+@[^\s@|:;,]+\.[^\s@|:;,]+")
MAX_QUANTITY = 1000
MAX_SLOTS = 20
QUICK_QUANTITIES = (1, 2, 3, 5, 10)
LONG_DESCRIPTION = 900  # longer ones are folded
CARD_DESCRIPTION = 2500  # what fits a product card beside its price and terms; the rest is cut
HISTORY_BUTTONS = 10
WARRANTY_ACCOUNTS = 20
WARRANTY_HISTORY = 8
EMAIL_CHANGE = "Đổi email slot: "  # how the shop reads such a request, and how the bot finds the new email later
CATALOG_PAGE = 20  # products on one page of a list
CATALOG_BUTTON_LIMIT = 100  # Telegram's limit for one message
CATALOG_MENU_ROWS = 23  # rows of up to MAX_FOLDER_ROW folders, under that limit with the buttons below them
CATALOG_PINS = 20  # featured products repeated on every page of the menu
CATALOG_FRESH_SECONDS = 60
ADMIN_HELP = (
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


def message_parts(text):
    """Text cut at line ends into pieces that each fit one Telegram message (4096 UTF-16 units) under a short heading."""
    parts = []
    while len(text.encode("utf-16-le")) // 2 > 4000:
        cut = text.rfind("\n", 1, 2000) if "\n" in text[1:2000] else 2000  # 2000 characters are at most 4000 units
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts + [text] if text else parts


def animate(html):
    return "".join(part if index % 2 else
                   EMOJI.sub(lambda found: f'<tg-emoji emoji-id="{ANIMATED_EMOJI[found[1]]}">{found[0]}</tg-emoji>', part)
                   for index, part in enumerate(NO_EMOJI.split(html)))


def button_icon(entry):
    found = EMOJI.match(entry["text"])
    if not found or "icon_custom_emoji_id" in entry or not entry["text"][found.end():].strip():
        return entry
    return {**entry, "text": entry["text"][found.end():].strip(), "icon_custom_emoji_id": ANIMATED_EMOJI[found[1]]}


def animated(params):
    """A message with its emoji animated: in the text, and as the icon of each button that starts with one."""
    key = "text" if "text" in params else "caption"
    if isinstance(params.get(key), str) and params.get("parse_mode", "HTML") == "HTML":
        html = params[key] if "parse_mode" in params else escape(params[key], quote=False)
        if (text := animate(html)) != html:
            params = {**params, key: text, "parse_mode": "HTML"}
    markup = params.get("reply_markup")
    if isinstance(markup, dict) and "inline_keyboard" in markup:
        params = {**params, "reply_markup": keyboard(*(list(map(button_icon, row)) for row in markup["inline_keyboard"]))}
    return params


class Telegram:
    animated = False  # set for a bot that may use custom emoji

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

    def call(self, method, *, request_timeout=5, file_name="thong-tin-giao-hang.txt", **params):
        if self.animated and method in {"sendMessage", "editMessageText", "sendPhoto", "sendDocument"}:
            params = animated(params)
        attachment = next((key for key in ("photo", "document") if isinstance(params.get(key), bytes)), None)
        if attachment:
            boundary = "tms_" + uuid4().hex
            chunks = []
            for key, value in params.items():
                header = f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"'
                if key == attachment:
                    header += ('; filename="vietqr.png"\r\nContent-Type: image/png' if key == "photo"
                               else f'; filename="{file_name}"\r\nContent-Type: application/octet-stream')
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


def account_key(line):
    """What names an account in a line like "id | password | more": its email, else the first field."""
    line = re.sub(r"^\s*[0-9]{1,3}\. ", "", line)  # the number an order's details put before each account
    email = EMAIL.search(line)
    return email[0] if email else re.split(r"[|:;,\s]+", line.strip(), maxsplit=1)[0]


def order_has(order, key):
    """Whether this account was delivered in the order, or entered by the buyer when ordering."""
    entered = json.loads(order["purchase_data"])
    text = "\n".join([order["delivery"] or "", entered.get("customer_email", ""), *entered.get("customer_accounts", [])])
    return len(key) >= 3 and bool(re.search(rf"(?<![\w.@+-]){re.escape(key)}(?![\w@+-]|\.\w)", text, re.IGNORECASE))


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
    """Custom emoji need a bot with a collectible username, or one whose owner has Premium: the owner is taken to be
    one of the first few admins."""
    if len(identity.get("active_usernames") or []) > 1:
        return True
    for admin in sorted(admins)[:5]:
        try:
            if api.call("getChatMember", chat_id=admin, user_id=admin).get("user", {}).get("is_premium", False):
                return True
        except TelegramError:
            continue
    return False


def parse_source_listing(value):
    parts = value.split(":", 3)
    if len(parts) != 4:
        return None
    view, page, stock, key = parts
    if not SOURCE_PAGE.fullmatch(page) or stock not in {"0", "1"}:
        return None
    valid = ((view == "b" and (key in BRANDS or CUSTOM_FOLDER.fullmatch(key))) or (view == "t" and (key in GROUPS or key == "all"))
             or (view == "f" and key == "all") or (view == "q" and SEARCH_TERM.fullmatch(key)))
    return (view, key, int(page)) if valid else None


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
    emails: tuple = ()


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
                 brand_icons=None, menu_icons=None, executor=None, bank_orders=None, translations=None):
        self.api = api
        self.store = store
        self.settings = self.with_admins(settings)
        self.username = username
        self.sync = sync
        self.brand_icons = brand_icons or {}
        self.own_brands = {}  # own or market product id -> brand key its seller chose, refreshed by source_stock
        self.folder_rows, self.folder_names, self.folder_assign = [], {}, {}  # the shop's menu design, refreshed there too
        self.folder_icons, self.folder_order = {}, {}
        self.market = Market(settings.market_db) if settings.market_db and settings.market_account else None
        self.menu_icons = menu_icons or {}
        self.api.animated = bool(self.menu_icons)
        self.catalog_refreshes = {}
        self.executor = executor
        self.sepay_lookup = None
        self.bank_orders = bank_orders
        self.translations = translations
        self.translate_at = 0
        self.bank_job = None
        self.topup_prompts = {}
        self.crypto_topup_prompts = {}
        self.reference_prompts = {}
        self.purchase_drafts = {}
        self.balance_retry_after = 0
        self.warranty_prompts = {}
        self.broadcast_retry_at = 0
        self.extras_at = 0
        self.joined = {}  # customer -> (the places asked for, until when the answer holds)
        self.join_unreadable = set()  # links whose members the bot may not see, told to the admins once

    @property
    def global_bot(self):
        """A Global bot sells in USDT, topped up only through Binance; a Vietnam bot sells in VND by bank transfer."""
        return self.settings.region == "global"

    def money(self, amount):
        """An amount of this bot's currency, as buyers read it."""
        if self.bank_orders and self.bank_orders.currency == "usdt":
            return f"{Decimal(amount) / 100:.2f} USDT"
        return vnd(amount)

    def local(self, chat, text):
        """What a shop or seller wrote (a name, description or guide), in English for a buyer who chose English."""
        return self.translations.english(text) if self.translations and self.store.language(chat) == "en" else text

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
            return self.send(chat, text, reply_markup=keyboard(*rows), **params)
        try:
            self.api.call("editMessageText", chat_id=chat, message_id=message_id, text=text,
                          reply_markup=keyboard(*rows), link_preview_options={"is_disabled": True}, **params)
        except TelegramError as error:
            if "message is not modified" not in error.description.lower():
                raise

    def places_to_join(self, chat):
        """The shop's group and channel this customer still has to join, as (kind, link). A place the bot cannot look
        into holds nobody back; the admins are told."""
        places = self.settings.join
        known, until = self.joined.get(chat, ((), 0))
        if not places or chat in self.settings.admin_ids or (known == places and until > monotonic()):
            return []
        missing = []
        for kind, link, place in places:
            try:
                member = self.api.call("getChatMember", chat_id=place, user_id=chat, request_timeout=4)
            except TelegramError as error:
                if re.search("PARTICIPANT_ID_INVALID|USER_NOT_PARTICIPANT|(user|member) not found", error.description, re.IGNORECASE):
                    missing.append((kind, link))
                elif error.code in {400, 403} and link not in self.join_unreadable:
                    self.join_unreadable.add(link)
                    self.notify_admins(f"⚠️ Bot không kiểm tra được khách đã vào {link} chưa, nên đang cho khách dùng bot bình thường.\n"
                                       "Hãy thêm bot làm quản trị viên ở đó.")
                continue
            self.join_unreadable.discard(link)
            if not (member["status"] in {"creator", "administrator", "member"}
                    or member["status"] == "restricted" and member.get("is_member")):
                missing.append((kind, link))
        if not missing:
            self.joined[chat] = (places, monotonic() + 300)
        return missing

    def ask_to_join(self, chat, places, start="", message_id=None):
        """start is what the customer opened the bot with, to go on with once they have joined."""
        t = translator(self.store.language(chat))
        rows = [[{"text": t(f"join_{kind}"), "url": link}] for kind, link in places]
        rows.append([button(t("join_done"), f"joined:{start}" if len(start) <= 57 else "joined:")])  # 64 bytes at most
        self.show(chat, t("join_first", shop=escape(self.settings.shop_name)), rows, message_id, parse_mode="HTML")

    def added_to_chat(self, change):
        """Tell an admin who made the bot an administrator somewhere the ID the web asks for with an invite link."""
        place, admin = change["chat"], change["from"]["id"]
        if (place["type"] != "private" and change["new_chat_member"]["status"] == "administrator"
                and admin in self.settings.admin_ids):
            self.send(admin, f"✅ Bot đã là quản trị viên của <b>{escape(place.get('title', ''))}</b>\nID: <code>{place['id']}</code>",
                      parse_mode="HTML")

    def language_menu(self, chat, message_id=None):
        current = self.store.language(chat)
        t = translator(current)
        rows = [[button(f"{'✓ ' if code == current else ''}{label}", f"lang:{code}")]
                for code, label in LANGUAGES.items()]
        rows.append([button(t("menu"), "home")])
        self.show(chat, f"<b>{t('select_language')}</b>", rows, message_id, parse_mode="HTML")

    def home(self, chat, message_id=None, *, language_changed=False):
        t = translator(self.store.language(chat))
        menu_button = partial(self.menu_button, t)
        help_buttons = [menu_button("warranty", "warranty")]
        if self.settings.support_username:
            help_buttons.insert(0, menu_button("support", "support"))
        rows = [
            [menu_button("shop", "shop:0")],
            [menu_button("profile", "profile"), menu_button("orders", "orders")],
            help_buttons,
            [menu_button("language", "lang")],
        ]
        if self.bank_orders:
            rows.insert(2, [menu_button("wallet", "wallet")] + ([menu_button("api", "api")] if self.api_origin() else []))
        if chat in self.settings.admin_ids and not self.global_bot:
            rows.append([menu_button("sepay_admin", "sepay")])
        text = f"{self.menu_emoji('shop', '🛍')} <b>{escape(self.settings.shop_name)}</b>"
        if self.settings.welcome:
            text += "\n\n" + escape(self.settings.welcome)
        if language_changed:
            text += f"\n\n{t('language_saved')}"
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def menu_button(self, t, key, action):
        text = t(key)
        icon = self.menu_icons.get(key)
        return button(text.partition(" ")[2] if icon else text, action, icon=icon)

    def menu_emoji(self, key, fallback):
        icon = self.menu_icons.get(key)
        return f'<tg-emoji emoji-id="{icon}">{fallback}</tg-emoji>' if icon else fallback

    def paged(self, t, rows, footer, page, size, link, pinned=()):
        """One page of a long list, the rows pinned under every page, and the buttons to the pages next to it;
        link(page) is a page's callback data."""
        last = max(0, (len(rows) - 1) // size)
        page = min(page, last)
        turn = [button(t("page_previous"), link(page - 1))] if page else []
        turn.append(button(t("page_number", page=page + 1, total=last + 1), link(page)))
        if page < last:
            turn.append(button(t("page_next"), link(page + 1)))
        return rows[page * size:(page + 1) * size] + [*pinned] + ([turn] if last else []) + footer

    def refresh_source_listing(self, chat, message_id, listing):
        if self.sync is None:
            return
        fetched, _ = self.sync.catalog.load()
        # A bot with no source key of its own cannot fetch: the server syncs the sources, so the saved data is the latest.
        if not self.sync.key or (fetched and time() - fetched <= CATALOG_FRESH_SECONDS):
            self.source_listing(chat, *listing, message_id=message_id)
        elif self.sync.request_refresh():
            self.catalog_refreshes[chat, message_id] = (listing, fetched)
        else:
            self.source_listing(chat, *listing, message_id=message_id, refresh_failed=True)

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
        for (chat, message_id), (listing, previous) in refreshes.items():
            try:
                self.source_listing(chat, *listing, message_id=message_id, refresh_failed=fetched == previous)
            except TelegramError as error:
                LOG.warning("Không cập nhật được tin nhắn danh mục (%s)", error.code)

    def catalog_groups(self, chat, message_id=None, page=0):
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
        rows = self.paged(t, rows, footer, page, CATALOG_MENU_ROWS, lambda number: f"shop:{number}")
        self.show(chat, t("local_groups"), rows, message_id, parse_mode="HTML")

    def catalog(self, chat, message_id=None, category_id=None, page=0):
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
        link = "all:" if category_id is None else f"category:{category_id}:"
        rows = self.paged(t, rows, footer, page, CATALOG_PAGE, lambda number: f"{link}{number}")
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def source_stock(self, snapshot=None):
        settings = self.store.settings()
        self.folder_rows, self.folder_names, self.folder_assign = folder_design(settings)
        self.folder_icons, self.folder_order = folder_look(settings)
        fetched, catalog = self.sync.catalog.load() if snapshot is None else snapshot
        # With a market, the catalog is the admin's source: it reaches the bot only as market goods the shop took.
        products = [] if self.market else catalog
        offers = self.bank_orders.offers() if self.bank_orders else {}
        if self.bank_orders:
            # The shop's own stock sells the same way as the source catalog, priced in VND.
            own = self.store.products(limit=-1, in_stock=True)
            # A slot product has no inventory: the buyer leaves an email and the shop hands it over by hand.
            products = products + [SupplierProduct(OWN_PREFIX + row["sku"], row["name"], "slot" if row["kind"] == "slot" else "account",
                                                   str(row["price"]), "VND", None if row["kind"] in HANDMADE else row["stock"],
                                                   row["description"])
                                   for row in own]
            self.own_brands = {OWN_PREFIX + row["sku"]: BRAND_KEYS[row["category"]]
                               for row in own if row["category"] in BRAND_KEYS}
            if self.market:
                # Other sellers' stock taken from the market: the price is what the market charges this shop.
                # A shop price under the seller's minimum keeps the product out of the bot.
                market = [(product, listing) for product, listing in self.market.products(self.settings.market_account, catalog)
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

    def natural_brands(self, item):
        """Brand keys of a product: the shop's chosen category, else guessed from the name."""
        brand = self.own_brands.get(item.product_id)
        return (brand,) if brand else listing_brands(item.name)

    def item_brands(self, item):
        """Folders a product is listed under: the one the shop moved it to in the web admin, else its brands."""
        folder = self.folder_assign.get(item.product_id)
        return (folder,) if folder else self.natural_brands(item)

    def folder_title(self, key, t):
        return self.folder_names.get(key) or (t("group_other") if key == "other" else BRANDS.get(key, key))

    def source_catalog(self, chat, message_id=None, page=0, *, by_type=False):
        if self.sync is None:
            return
        t = translator(self.store.language(chat))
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
        # The rows the shop designed in the web admin come first, then folders it did not place, three to a row.
        # Before rows existed the admin saved only an order of brands.
        order = (self.store.settings().get("brand_order") or "").split(",")
        present = {brand for product in products for brand in self.item_brands(product)}
        designed = [[key for key in row if key in present] for row in self.folder_rows]
        placed = {key for row in designed for key in row}
        rest = sorted(present - placed, key=lambda key: (order.index(key) if key in order else len(order), brand_sort_key(key)))
        layout = [row for row in designed if row] + [rest[index:index + 3] for index in range(0, len(rest), 3)]

        def folder_button(key):
            title, icon = self.local(chat, self.folder_title(key, t)), self.brand_icons.get(self.folder_icons.get(key, key))
            if not icon and key in BRANDS:
                title = f"{BRAND_MARKERS.get(key, '🔹')} {title}"
            return button(title, f"b:{key}", icon=icon)
        rows = [[folder_button(key) for key in row] for row in layout]
        footer = []
        if products:
            footer.append([button(t("search"), "sourcefind"), button(t("by_type"), "sourcetypes")])
        if not self.bank_orders and self.store.products(limit=1, in_stock=True):
            footer.append([button(t("local_stock"), "shop:0")])
        footer.append([self.refresh_button(t, f"sourcerefresh:{page}")])
        footer.append([button(t("menu"), "home")])
        # Featured products sit under the brands, one button each, on every page.
        featured = self.featured_stock(stock)
        offers = self.bank_orders.offers() if featured else {}
        pinned = [[self.product_button(chat, item, count, offers.get(item.product_id), f"si:{source_ref(item.product_id)}:source")]
                  for item, count in featured]
        text = t("catalog_empty" if fetched is None else "choose_product")
        # The shop designed this menu as one screen, so it turns into pages only when Telegram could not show it whole.
        size = max(1, len(rows))
        if sum(map(len, rows + pinned + footer)) > CATALOG_BUTTON_LIMIT:
            if len(pinned) > CATALOG_PINS:
                pinned = pinned[:CATALOG_PINS] + [[button(t("featured"), "sl:f:0:0:all")]]
            room = CATALOG_BUTTON_LIMIT - sum(map(len, pinned + footer)) - 3  # the buttons that turn the page
            size = room // max(map(len, rows))
        rows = self.paged(t, rows, footer, page, size, lambda number: f"source:{number}", pinned)
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def featured_stock(self, stock):
        """The featured entries of the stock, in the order the shop set."""
        position = {product_id: index for index, product_id in enumerate(self.bank_orders.featured())} if self.bank_orders else {}
        return sorted((entry for entry in stock if entry[0].product_id in position), key=lambda entry: position[entry[0].product_id])

    def refresh_button(self, t, callback):
        icon = self.menu_icons.get("refresh")
        return button(t("refresh_products") if icon else f"🔄 {t('refresh_products')}", callback, icon=icon)

    def product_button(self, chat, item, count, offer, callback, *, gemini=False):
        """A product in a catalog list: its name, the unit price the buyer pays and the stock left."""
        # A shop price replaces the source amount only when one is set, so multi-unit packs keep their unit price.
        custom = offer["sale_price"] if offer and shop_price(item, offer) is not None else None
        label = replace(item, amount=str(custom)).compact_price() if custom else item.compact_price()
        if self.bank_orders and self.bank_orders.currency == "usdt" and (price := self.bank_orders.price(item)) is not None:
            label = self.money(price)
        name = listing_label(item.name, gemini=gemini)
        if (english := self.local(chat, gemini and gemini_button(item.name)[1] or item.name)) not in (item.name, name):
            name = listing_label(english)
        return button(f"{name} | {label} | 📦 {format_stock(count)}", callback,
                      icon=self.brand_icons.get(self.natural_brands(item)[0]))

    def source_listing(self, chat, view, key, page=0, *, message_id=None, refresh_failed=False):
        if self.sync is None:
            return
        t = translator(self.store.language(chat))
        _, stock = self.source_stock()
        if view == "b":
            results = [entry for entry in stock if key in self.item_brands(entry[0])]
            if key == "gemini":
                results.sort(key=lambda entry: gemini_button(entry[0].name)[0])
            if order := self.folder_order.get(key):
                results.sort(key=lambda entry: order.index(entry[0].product_id) if entry[0].product_id in order else len(order))
            heading, back = self.local(chat, self.folder_title(key, t)), "source"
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
                folder = self.folder_title(self.item_brands(item)[0], t)
                haystack = search_text(f"{item.name} {self.local(chat, item.name)} {folder} {self.local(chat, folder)}")
                if all(term in haystack for term in terms):
                    results.append((item, count))
            heading, back = t("search_results", query=key), "source"
        page = min(page, max(0, (len(results) - 1) // CATALOG_PAGE))  # a page may be gone since the button was sent
        footer = [button(t("catalog_back"), back)]
        if view == "q":
            footer.append(button(t("search_again"), "sourcefind"))
        footer_rows = [footer, [self.refresh_button(t, f"rs:{view}:{page}:0:{key}")]]
        offers = self.bank_orders.offers() if self.bank_orders else {}
        rows = []
        for item, count in results:
            detail = f"si:{source_ref(item.product_id)}"
            return_path = f"sl:{view}:{page}:0:{key}"
            if len(f"{detail}:{return_path}") <= 64:
                detail = f"{detail}:{return_path}"
            rows.append([self.product_button(chat, item, count, offers.get(item.product_id), detail,
                                             gemini=view == "b" and key == "gemini")])
        stock_icon = self.menu_emoji("stock", "📊") + " " if self.menu_icons.get("stock") else ""
        text = f"<b>{escape(heading)}</b>\n{stock_icon}{t('items_in_stock', count=len(results))}"
        if not results:
            text += f"\n\n{t('no_results')}"
        if refresh_failed:
            text += f"\n{t('refresh_products_unavailable')}"
        rows = self.paged(t, rows, footer_rows, page, CATALOG_PAGE, lambda number: f"sl:{view}:{number}:0:{key}")
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def source_detail(self, chat, reference, back="source", message_id=None):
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
        choose_emails = price is not None and self.asks_emails(product)
        brand = self.natural_brands(product)[0]
        icon, marker = self.brand_icons.get(brand), BRAND_MARKERS.get(brand, "📦")
        mark = f'<tg-emoji emoji-id="{icon}">{marker}</tg-emoji>' if icon else marker
        stock_text = format_stock(count)
        unit = t("unit_slot" if product.group == "slot" else "unit_account")
        # sold: the source's own count where it tells one, which already holds this shop's sales
        detail = (t("price_stock", price=self.money(price), stock=stock_text, unit=unit,
                    sold=max(product.sold or 0, self.bank_orders.sold(product.product_id)))
                  if price is not None else t("supplier_price_stock", price=product.price_label(), stock=stock_text))
        text = f"{mark} <b>{escape(self.local(chat, product.name))}</b>\n{detail}" + (f"\n{t('not_ready')}" if product.not_ready else "")
        offers = product.promotion_labels(language=language) + self.promotion_labels(product, t)
        if offers:
            text += f"\n\n<b>{t('promotions')}</b>\n" + "\n".join(f"• {escape(label)}" for label in offers[:8])
        requirements = [] if choose_emails else product.requirement_labels(language=language)
        if requirements:
            text += f"\n\n<b>{t('requirements')}</b>\n" + "\n".join(f"• {escape(label)}" for label in requirements)
        if product.description:
            shown = self.local(chat, product.description)
            fold = " expandable" if len(shown) > LONG_DESCRIPTION else ""
            shown = shown if len(shown) <= CARD_DESCRIPTION else shown[:CARD_DESCRIPTION] + "…"
            text += f"\n<blockquote{fold}>{t('description')}\n{escape(shown)}</blockquote>"
        if choose_quantity:
            most = min(count, MAX_QUANTITY)
            text += f"\n\n{t('card_quantity', stock=most)}"
            rows.insert(0, [button(str(quantity), f"pn:{reference}:{quantity}") for quantity in QUICK_QUANTITIES if quantity <= most])
        elif price is not None and not choose_emails and self.global_bot:
            rows.insert(0, [button(f"{t('buy_now')} · {self.money(price)}", f"wc:{reference}:{price}")])  # wallet only
        elif price is not None and not choose_emails:
            rows[:0] = [[button(f"{t('buy_now')} · {self.money(price)}", f"qp:{reference}:{price}")],
                        [button(t("buy_wallet"), f"wc:{reference}:{price}")]]
        elif price is None and self.bank_orders:
            rows.insert(0, [button(t("buy_now"), f"sc:{reference}")])
        sent = self.show(chat, text, rows, message_id, parse_mode="HTML")
        if choose_quantity:
            draft = self.start_purchase_draft(chat, product, price)
            draft.prompt_id = message_id or (sent.get("message_id") if isinstance(sent, dict) else 0)
        elif choose_emails:
            self.prompt_slot_emails(chat, self.start_purchase_draft(chat, product, price))

    def asks_emails(self, product):
        """A slot is bought for one or more emails, one order each."""
        return product.group == "slot" and purchase_fields(product) == ["customer_email"]

    def promotion_labels(self, product, t):
        """The shop's quantity promotions of a product, in this bot's currency."""
        labels = []
        tiers = promotions(self.bank_orders.offer(product.product_id)) if self.bank_orders else []
        for tier in sorted(tiers, key=lambda tier: (tier["min"], tier["kind"])):
            if tier["kind"] == "bonus":
                detail = t("promotion_bonus", quantity=tier["bonus"])
            elif tier["kind"] == "percent":
                detail = t("promotion_percent", percent=tier["percent"])
            else:
                usdt = self.bank_orders.currency == "usdt"
                price = (tier.get("usdt") or usdt_cents(tier["price"], self.bank_orders.rate)) if usdt else tier["price"]
                if price is None:
                    continue
                detail = t("promotion_price", price=self.money(price))
            labels.append(t("promotion_minimum", quantity=tier["min"]) + detail)
        return labels

    def prompt_purchase_quantity(self, chat, draft, stock, *, invalid=False):
        t = translator(self.store.language(chat))
        most = min(stock, MAX_QUANTITY)
        text = t("quantity_prompt", name=self.local(chat, draft.product.name), price=self.money(draft.price), stock=format_stock(stock), most=most)
        if invalid:
            text = f"{t('quantity_invalid', stock=most)}\n\n{text}"
        result = self.send(chat, text, reply_markup={"force_reply": True, "input_field_placeholder": t("quantity")})
        draft.prompt_id = result.get("message_id") if isinstance(result, dict) else 0

    def choose_quantity(self, chat, reference, quantity):
        """A quantity button of a product card: the same as typing the number."""
        product = next((product for product, _ in self.source_stock()[1] if source_ref(product.product_id) == reference), None)
        price = self.bank_orders.price(product, buyer=chat) if product and self.bank_orders else None
        if price is None:
            self.send(chat, translator(self.store.language(chat))("sold_out"))
            return
        self.accept_purchase_quantity(chat, self.start_purchase_draft(chat, product, price), quantity)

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
        if not 1 <= quantity <= min(count, MAX_QUANTITY):
            self.prompt_purchase_quantity(chat, draft, count, invalid=True)
            return
        total = self.bank_orders.price(product, quantity, buyer=chat)
        if total is None:
            self.send(chat, t("purchase_input_changed"))
            return
        draft.quantity = quantity
        draft.price = total
        draft.prompt_id = None
        balance = self.bank_orders.balance(chat)
        summary = t("quantity_summary", quantity=quantity, price=self.money(unit_price), total=self.money(total))
        if total < unit_price * quantity:
            summary += "\n" + t("promotion_saved", amount=self.money(unit_price * quantity - total))
        if extra := self.bank_orders.bonus(product, quantity, self.bank_orders.offer(product.product_id, chat)):
            summary += "\n" + t("promotion_extra", quantity=extra)
        text = f"<b>{escape(self.local(chat, product.name))}</b>\n{summary}\n{t('wallet_balance')} {self.money(balance)}"
        rows = self.payment_rows(t, draft, total, balance, button(t("change_quantity"), f"sq:{reference}"))
        self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def payment_rows(self, t, draft, total, balance, change, *, bank=True):
        """The ways to pay for what the buyer chose, a top-up when the wallet is short, and a way to choose again."""
        rows = [[button(t("bank_transfer"), f"pb:{draft.token}")]] if bank and self.sepay_ready() else []
        rows.append([button(t("wallet_confirm_total", total=self.money(total)), f"pw:{draft.token}")])
        rows[-1:-1] = [[button(t("pay_direct", method=BINANCE_CHANNELS[channel], total=self.money(total)), f"px:{channel}:{draft.token}")]
                       for channel in self.direct_channels()]
        if balance < total:
            rows.append([button(t("topup"), "topup")])
        return [*rows, [change]]

    def direct_channels(self):
        """The Binance channels a Global bot's buyer can pay an order with, without topping up first."""
        binance = self.settings.binance
        return [channel for channel in BINANCE_CHANNELS if self.global_bot and binance and binance.ready(channel)]

    def prompt_slot_emails(self, chat, draft, error=""):
        t = translator(self.store.language(chat))
        result = self.send(chat, f"{error}\n\n{t('slot_prompt')}".strip(), protect_content=True, reply_markup={"force_reply": True})
        draft.prompt_id = result.get("message_id") if isinstance(result, dict) else 0

    def accept_slot_emails(self, chat, draft, text):
        t = translator(self.store.language(chat))
        _, stock = self.source_stock()
        product, count = next((entry for entry in stock if entry[0].product_id == draft.product.product_id), (None, 0))
        price = self.bank_orders.price(product, buyer=chat) if product else None
        if price is None or not self.asks_emails(product):
            self.purchase_drafts.pop(chat, None)
            self.send(chat, t("purchase_input_changed" if product else "sold_out"))
            return
        emails = tuple({email.casefold(): email for email in re.split(r"[\s,;]+", text) if email}.values())
        wrong = [email[:60] for email in emails if not valid_purchase_input("customer_email", email, 1)]
        most = min(count, MAX_SLOTS)
        if wrong or not 1 <= len(emails) <= most:
            self.prompt_slot_emails(chat, draft, t("slot_invalid", emails=", ".join(wrong[:10])) if wrong else t("slot_limit", max=most))
            return
        draft.product, draft.price, draft.quantity, draft.prompt_id = product, price, 1, None
        draft.inputs, draft.emails = {"customer_email": emails[0]}, emails
        total, balance = price * len(emails), self.bank_orders.balance(chat)
        lines = [f"<b>{escape(self.local(chat, product.name))}</b>", *(f"✉️ <code>{escape(email)}</code>" for email in emails),
                 t("quantity_summary", quantity=len(emails), price=self.money(price), total=self.money(total)),
                 f"{t('wallet_balance')} {self.money(balance)}"]
        rows = self.payment_rows(t, draft, total, balance, button(t("slot_reenter"), f"sq:{source_ref(product.product_id)}"),
                                 bank=len(emails) == 1)  # one transfer pays for one order
        self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_purchase_input(self, chat, draft, field, *, invalid=False):
        t = translator(self.store.language(chat))
        quantity = draft.product.purchase_requirements.get("quantityFixed", 1)
        is_email = field == "customer_email"
        prompt = t("purchase_email_prompt" if is_email else "purchase_accounts_prompt",
                   name=self.local(chat, draft.product.name), quantity=quantity)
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
            (self.accept_slot_emails if self.asks_emails(draft.product) else self.accept_purchase_quantity)(chat, draft, text)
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
        lines = [f"<b>{escape(self.local(chat, draft.product.name))}</b>", f"{t('total')} <b>{self.money(draft.price)}</b>"]
        if email := draft.inputs.get("customer_email"):
            lines.append(f"{t('purchase_email_label')} <code>{escape(email)}</code>")
        if accounts := draft.inputs.get("customer_accounts"):
            lines.extend(f"{t('purchase_accounts_label')} <code>{escape(account)}</code>" for account in accounts)
        wallet = draft.method == "wallet"
        rows = [[button(t("create_order_qr" if draft.method == "bank" else "confirm_payment"), f"pc:{draft.token}")]]
        if wallet:
            balance = self.bank_orders.balance(chat)
            lines.append(f"{t('wallet_balance')} {self.money(balance)}")
            if balance < draft.price:
                lines.append(t("topup_difference", amount=self.money(draft.price - balance)))
                rows.append([button(t("topup"), "topup")])
        self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def source_invoice(self, chat, reference, *, method=None, price=None, checkout_message=None, inputs=None, quantity=None,
                       emails=(), received=False, patient=False):
        """received: the wallet was just filled by a direct payment for this very order. patient: a source that does not
        answer raises CatalogError, for the caller to try again later, instead of telling the buyer."""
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
        direct = method in BINANCE_CHANNELS
        if direct and method not in self.direct_channels():
            self.send(chat, t("binance_unavailable"))
            return
        snapshot = None
        if (direct or method in {"bank", "wallet"}) and not settings.test and key:
            try:
                snapshot = self.sync.checkout_snapshot()
            except CatalogError:
                if patient:
                    raise
                self.send(chat, t("price_unavailable"))
                return
        _, stock = self.source_stock(snapshot)
        selected = next((entry for entry in stock if source_ref(entry[0].product_id) == reference), None)
        if selected is None:
            self.send(chat, t("sold_out"))
            return
        product, count = selected
        if quantity is not None and max(quantity, len(emails)) > count:
            self.send(chat, t("quantity_changed_stock", stock=format_stock(count)),
                      reply_markup=keyboard([button(t("change_quantity"), f"sq:{reference}")]))
            return
        # a buy button with a price on it buys one
        if method is None and quantity is None and accepts_quantity(product) and (unit_price := self.bank_orders.price(product, buyer=chat)) is not None:
            draft = self.start_purchase_draft(chat, product, unit_price)
            self.prompt_purchase_quantity(chat, draft, count)
            return
        if method is None and self.asks_emails(product) and (unit_price := self.bank_orders.price(product, buyer=chat)) is not None:
            self.prompt_slot_emails(chat, self.start_purchase_draft(chat, product, unit_price))
            return
        current = self.bank_orders.price(product, quantity, buyer=chat)
        if current is None:
            self.send(chat, t("checkout_unquoted"))
            return
        if count < product.purchase_requirements.get("quantityFixed", 1):
            self.send(chat, t("sold_out"))
            return
        choice = f"{reference}:{current}" + (f":{checkout_message}" if checkout_message is not None else "")
        if method is None:
            self.send(chat, f"<b>{escape(self.local(chat, product.name))}</b>\n{t('total')} <b>{self.money(current)}</b>"
                      f"\n{t('wallet_balance')} {self.money(self.bank_orders.balance(chat))}",
                      parse_mode="HTML", protect_content=True, reply_markup=keyboard(
                          *([button(t("pay_direct", method=BINANCE_CHANNELS[channel], total=self.money(current)), f"qx:{channel}:{choice}")]
                            for channel in self.direct_channels()),
                          [button(f"👛 {t('pay_wallet')}", f"wc:{choice}")],
                          *([[button(t("bank_transfer"), f"qp:{choice}")]] if self.sepay_ready() else []),
                          [button(t("topup"), "topup"), button(t("catalog_back"), "shop:0")]))
            return
        if price != current:
            self.send(chat, t("price_changed"))
            return
        if purchase_fields(product) and inputs is None:
            draft = self.start_purchase_draft(chat, product, current, "wallet" if method == "wallet_preview" else method, checkout_message)
            self.prompt_purchase_input(chat, draft, purchase_fields(product)[0])
            return
        if purchase_parameters(product, inputs or {}, quantity=quantity) is None:
            self.send(chat, t("purchase_input_changed"))
            return
        if method == "wallet_preview":
            balance = self.bank_orders.balance(chat)
            rows = [[button(t("topup"), "topup")]]
            text = (f"<b>{escape(self.local(chat, product.name))}</b>\n{t('pay_wallet')} <b>{self.money(current)}</b>"
                    f"\n{t('wallet_balance')} {self.money(balance)}")
            if balance >= current:
                rows.insert(0, [button(t("confirm_payment"), f"wp:{choice}")])
            else:
                text += f"\n{t('topup_difference', amount=self.money(current - balance))}"
            self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))
            return
        try:
            balance = None
            if product.product_id.startswith(MARKET_PREFIX):
                # shortcut: in-flight supplier orders also count against the market wallet; split the reserve by source
                # if that ever blocks a sale the wallet could pay for.
                balance = self.market.balance(settings.market_account) if self.market else 0
                listing = self.market.source_listing(product.product_id) if self.market else None
                if listing and not settings.test:
                    # the admin's source balance pays the source; it must cover this order too
                    kind = provider_kind(listing["sku"])
                    balance = min(balance, self.read_balance(partial(self.market.provider_balance, kind) if kind else
                                                             partial(fetch_balance, self.catalog_source()[0])))
            elif not settings.test and not product.product_id.startswith(OWN_PREFIX):
                balance = self.read_balance(partial(fetch_balance, settings.supplier_key))
            if direct:
                ready = self.bank_orders.can_order(chat, product, price, inputs, quantity, max(1, len(emails)), balance)
            elif len(emails) > 1:
                status, orders = self.bank_orders.create_slot_orders(chat, product, price, checkout_message, emails, balance)
                order = orders[0] if orders else None
            elif method == "wallet":
                status, order = self.bank_orders.create_wallet_order(chat, product, price, checkout_message, inputs=inputs,
                                                                    quantity=quantity, supplier_balance=balance)
            else:
                order = self.bank_orders.create(chat, product, expected_price=price, checkout_message=checkout_message,
                                                inputs=inputs, quantity=quantity, supplier_balance=balance)
        except CatalogError:
            if patient:
                raise
            self.send(chat, t("supplier_check_failed"))
            return
        except SupplierFundsUnavailable:
            self.send(chat, t("supplier_funds_unavailable"))
            return
        total = price * max(1, len(emails))
        if direct:
            if ready:
                count = len(emails) or quantity or 1
                self.quote_crypto(chat, method, total * USDT_UNIT // 100, json.dumps({
                    "reference": reference, "title": product.name, "count": count, "price": price, "quantity": quantity,
                    "inputs": inputs, "emails": emails, "message": checkout_message}, ensure_ascii=False))
            else:
                self.send(chat, t("price_stock_changed"))
            return
        if method == "wallet":
            if status == "created":
                paid = t("direct_paid" if received else "wallet_paid", amount=self.money(total),
                         balance=self.money(self.bank_orders.balance(chat)))
                if len(emails) > 1:
                    paid += "\n\n" + "\n".join([t("slot_orders", count=len(orders)),
                                                *(f"{entry['code']} · {email}" for entry, email in zip(orders, emails))])
                else:
                    paid += f"\n{order['code']} · {self.order_state(t, order)}"
                self.send(chat, paid, protect_content=True)
            elif status == "existing":
                self.bank_order_status(chat, order["code"])
            elif status == "balance":
                difference = self.money(max(0, total - self.bank_orders.balance(chat)))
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

    def pay(self, chat, reference, **choice):
        """source_invoice after a payment button: the sources and Binance can take seconds, so the buyer sees at once that
        it is being made."""
        note = self.send(chat, translator(self.store.language(chat))("creating_payment"))
        try:
            self.source_invoice(chat, reference, **choice)
        finally:
            if isinstance(note, dict):
                try:
                    self.api.call("deleteMessage", chat_id=chat, message_id=note["message_id"])
                except TelegramError:
                    LOG.warning("Chưa xóa được tin đang tạo thanh toán")

    def read_balance(self, read):
        """A source's balance at checkout, asked once more when its answer was lost."""
        if monotonic() < self.balance_retry_after:
            raise CatalogError("Nguồn vừa không trả lời.")
        started = monotonic()
        while True:
            try:
                return read()
            except CatalogError as error:
                LOG.warning("Chưa đọc được số dư nguồn khi thanh toán: %s", error)
                if error.retry_after or error.credentials_invalid or started is None or monotonic() - started > 10:
                    self.balance_retry_after = monotonic() + max(10, error.retry_after)
                    raise
                started = None

    def sepay_ready(self):
        settings = self.settings
        return bool(not self.global_bot and (settings.bank_webhook or settings.sepay and settings.sepay.ready)
                    and settings.qr_account and settings.qr_bank)

    def wallet(self, chat, message_id=None):
        language = self.store.language(chat)
        t = translator(language)
        states = EN_TOPUP_STATES if language == "en" else TOPUP_STATES
        if not self.bank_orders:
            self.send(chat, t("wallet_unavailable"))
            return
        lines = [f"👛 {t('wallet_balance')} <b>{self.money(self.bank_orders.balance(chat))}</b>"]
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
                lines.append(f"{action} · {sign}{self.money(abs(row['delta']))} · <code>{row['reference']}</code>")
        rows = [] if self.global_bot else [[button(t("add_to_wallet"), "topup")]]
        binance = self.settings.binance
        crypto_channels = [channel for channel in BINANCE_CHANNELS if self.global_bot
                           and ((binance and binance.ready(channel)) or chat in self.settings.admin_ids)]
        rows.extend([button(t(channel), f"bt:{channel}")] for channel in crypto_channels)
        for row in self.bank_orders.topups(chat):
            if row["state"] in {"pending", "review"}:
                expired = row["state"] == "pending" and row["created"] + QUOTE_SECONDS <= time()
                state = t("expired") if expired else states[row["state"]]
                if row["state"] == "pending" and not expired:  # unpaid quotes close by themselves at this time
                    state += " · " + t("pay_until", time=datetime.fromtimestamp(row["created"] + QUOTE_SECONDS, VN_TIME).strftime("%H:%M"))
                amount = usdt_label(row["crypto_units"]) if row["channel"] in BINANCE_CHANNELS else vnd(row["amount"])
                rows.append([button(f"{row['code']} · {amount} · {state}", f"wt:{row['code']}")])
        rows.append([button(t("wallet_refresh"), "walletrefresh"), button(t("menu"), "home")])
        if type(message_id) is int:
            self.show(chat, "\n".join(lines), rows, message_id, parse_mode="HTML")
        else:
            self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_topup(self, chat):
        if self.global_bot:
            self.wallet(chat)  # its top-ups are the Binance buttons there
            return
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
        prompt = t("usdt_prompt_global", method=BINANCE_CHANNELS[channel]) if self.global_bot else \
            t("usdt_prompt", method=BINANCE_CHANNELS[channel], rate=vnd(binance.rate))
        result = self.send(chat, prompt,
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
        if self.quote_crypto(chat, channel, units):
            self.crypto_topup_prompts.pop(chat, None)

    def quote_crypto(self, chat, channel, units, purchase=None):
        """Ask for a USDT transfer that fills the wallet, or pays for a purchase; False when it cannot be asked for."""
        t = translator(self.store.language(chat))
        binance = self.settings.binance
        try:
            receiver, minimum = binance.destination(channel)
        except BinanceError as error:
            LOG.warning("Binance %s: %s", channel, error)
            self.send(chat, t("binance_unavailable"))
            return False
        if units < minimum:
            self.send(chat, t("usdt_below_minimum", minimum=usdt_label(minimum)))
            return False
        topup = self.bank_orders.create_crypto_topup(chat, units, channel, receiver, binance.rate, purchase)
        if not topup:
            self.send(chat, t("crypto_quote_unavailable"))
            return False
        self.send_crypto_topup(chat, topup)
        return True

    def buy_paid(self, row):
        """A direct payment arrived: make its order from the wallet it filled. When that fails the buyer learns why and
        that the money is in the wallet. The checkout message makes sure one checkout buys once, however often this runs."""
        chat, wanted = row["buyer"], json.loads(row["purchase"])
        bought = partial(self.bank_orders.order_for_checkout, chat, wanted["message"], wanted["reference"])
        if not bought():
            self.source_invoice(chat, wanted["reference"], method="wallet", price=wanted["price"], checkout_message=wanted["message"],
                                inputs=wanted["inputs"], quantity=wanted["quantity"], emails=wanted["emails"], received=True,
                                patient=time() < row["created"] + 2 * DIRECT_SECONDS)
            if bought():
                return
        self.topup_status(chat, row["code"])

    def send_crypto_topup(self, chat, row):
        t = translator(self.store.language(chat))
        expires = datetime.fromtimestamp(row["created"] + QUOTE_SECONDS, VN_TIME).strftime("%H:%M %d/%m")
        receiver_label = t(f"{row['channel']}_recipient")
        amount = usdt_label(row["crypto_units"])
        usdt = row["currency"] == "usdt"
        wanted = json.loads(row["purchase"] or "{}")
        product = f"{escape(self.local(chat, wanted['title']))} × {wanted['count']}" if wanted else ""
        text = t("direct_quote" if wanted else "crypto_quote_global" if usdt else "crypto_quote", product=product,
                 method=BINANCE_CHANNELS[row["channel"]], code=row["code"],
                 amount=amount, credit=self.money(row["crypto_units"] * 100 // USDT_UNIT) if usdt else vnd(row["amount"]),
                 rate=vnd(row["vnd_per_usdt"]), label=receiver_label, receiver=escape(row["receiver"]), expires=expires)
        rows = [[{"text": t("copy_crypto_receiver"), "copy_text": {"text": row["receiver"]}},
                 {"text": t("copy_crypto_amount"), "copy_text": {"text": amount.split()[0]}}],
                [button(t("send_reference"), f"wo:{row['code']}")],
                [button(t("check_order" if wanted else "check_topup"), f"wt:{row['code']}"), button(t("your_wallet"), "wallet")]]
        self.send(chat, text, parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))

    def prompt_reference(self, chat, code):
        t = translator(self.store.language(chat))
        self.crypto_topup_prompts.pop(chat, None)
        prompt = self.send(chat, t("reference_prompt", code=code), reply_markup={"force_reply": True})
        self.reference_prompts[chat] = (code, monotonic() + 900, prompt.get("message_id") if isinstance(prompt, dict) else None)

    def submit_reference(self, chat, code, text):
        t = translator(self.store.language(chat))
        if not TX_REFERENCE.fullmatch(text):
            self.send(chat, t("reference_invalid"))
            return
        self.reference_prompts.pop(chat, None)
        if not self.bank_orders or not self.bank_orders.set_topup_reference(code, chat, text):
            self.send(chat, t("reference_closed"))
            return
        self.send(chat, t("reference_saved", reference=text), reply_markup=keyboard([button(t("check_topup"), f"wt:{code}")]))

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
        payment = (usdt_label(row["crypto_units"]) if row["currency"] == "usdt" else
                   f"{usdt_label(row['crypto_units'])} → {vnd(row['amount'])}"
                   if row["channel"] in BINANCE_CHANNELS else vnd(received or row["amount"]))
        text = f"{code} · {payment}\n{status}"
        if row["state"] == "credited":
            text += f"\n{t('wallet_balance')} {self.money(self.bank_orders.balance(chat))}."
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
        title = f"<b>{escape(self.local(chat, order['title']))}</b>"
        if order["quantity"] > 1:
            title += f"\n{t('quantity')} <b>{order['quantity']}</b>"
        instructions = t("order_instructions")
        rows = [[button(t("check_order"), f"bo:{order['code']}")], [button(t("catalog_back"), "shop:0")]]
        self.send_payment_qr(chat, order, title, instructions, rows)

    def send_payment_qr(self, chat, entry, title, instructions, rows):
        t = translator(self.store.language(chat))
        # Tùy chỉnh QR on the web: the QR's look, the bank account line and the shop's own note under it.
        look = self.store.settings()
        qr_url, memo = qr_details(self.settings.qr_account, self.settings.qr_bank, self.settings.qr_prefix, entry,
                                  look.get("qr_template", "compact"))
        expires = datetime.fromtimestamp(entry["created"] + QUOTE_SECONDS, VN_TIME).strftime("%H:%M %d/%m")
        details = t("qr_details", amount=vnd(entry["amount"]), memo=escape(memo), expires=expires)
        caption = f"{title}\n{details} {instructions}"
        if look.get("qr_show_account") == "1":
            caption += f"\n\n{escape(self.settings.qr_bank)} · <code>{escape(self.settings.qr_account)}</code>"
        if look.get("qr_note", "").strip():
            caption += f"\n\n{escape(look['qr_note'].strip())}"
        markup = keyboard(*rows)
        try:
            self.api.call("sendPhoto", chat_id=chat, photo=fetch_qr_image(qr_url), caption=caption,
                          parse_mode="HTML", reply_markup=markup, protect_content=True)
        except (SepayError, TelegramError):
            self.send(chat, f"{caption}\n\n{escape(self.settings.qr_bank)} · "
                      f"<code>{escape(self.settings.qr_account)}</code>",
                      parse_mode="HTML", reply_markup=markup, protect_content=True)

    def order_state(self, t, order):
        """An order's state with its icon, in the buyer's language."""
        state = order["state"]
        if state == "pending" and order["created"] + QUOTE_SECONDS <= int(time()):
            return f"❌ {t('transfer_expired')}"
        states = EN_ORDER_STATES if self.store.language(order["buyer"]) == "en" else STATES
        icon = {"fulfilled": "✅", "refunded": "🔄", "expired": "❌", "review": "⚠️"}.get(state, "⏳")
        return f"{icon} {states.get(state, state)}"

    def paid_label(self, amount, currency):
        return f"{Decimal(amount) / 100:.2f} USDT" if currency == "usdt" else vnd(amount)

    def bank_order_status(self, chat, code):
        t = translator(self.store.language(chat))
        order = self.bank_orders.get(code, chat) if self.bank_orders else None
        if not order:
            self.send(chat, t("order_not_found"))
            return
        paid = order["charged"] if order["charged"] is not None else order["amount"]
        lines = [f"📊 <b>{t('order_title')}</b>\n", f"🔖 {t('order_code')}: <code>{code}</code>",
                 f"🛍 {t('order_product')}: {escape(self.local(chat, order['title']))}", f"➕ {t('quantity')}: {order['quantity']}",
                 f"💵 {t('order_total')}: {self.paid_label(paid, order['currency'])}",
                 f"📌 {t('order_status')}: {self.order_state(t, order)}",
                 f"🗓 {t('order_time')}: {datetime.fromtimestamp(order['created'], VN_TIME):%d/%m/%Y %H:%M}"]
        if email := json.loads(order["purchase_data"]).get("customer_email"):
            lines.append(f"✉️ Email: {escape(email)}")
        if order["state"] == "review" and order["attempts"] > 0 and order["transaction_id"]:
            lines.append(t("bank_payment_review", amount=vnd(order["amount"])))  # only bank orders reach here
        rows = []
        content = order["delivery"] if order["state"] == "fulfilled" else None
        length = len((content or "").encode("utf-16-le"))
        if content and length <= 5600:
            accounts = [line for line in content.splitlines() if line.strip()]
            # one line per account is numbered; an account delivered on several lines stays as it came
            listed = content if len(accounts) != order["quantity"] else \
                "\n".join(f"{number}. {line}" for number, line in enumerate(accounts, 1))
            lines.append(f"\n{t('order_accounts')}\n<pre><code class=\"language-copy\">{escape(listed)}</code></pre>")
            if length <= 512:
                rows.append([{"text": t("copy"), "copy_text": {"text": content}}])
        if order["state"] == "fulfilled":
            rows.append([button(t("warranty"), f"wq:{code}")])
        rows.append([button(t("orders"), "orders")])
        self.send(chat, "\n".join(lines), parse_mode="HTML", protect_content=True, reply_markup=keyboard(*rows))
        if not content:
            return
        if length > 5600:
            self.api.call("sendDocument", chat_id=chat, document=content.encode("utf-8"), parse_mode="HTML", protect_content=True,
                          caption=t("delivery_file", name=escape(self.local(chat, order["title"])), order=code))
        if guide := self.guide(order["product_id"]):
            first, *rest = message_parts(self.local(chat, guide))
            self.send(chat, f"<b>{t('usage_guide')}</b>\n{escape(first)}", parse_mode="HTML")
            for part in rest:
                self.send(chat, escape(part), parse_mode="HTML")

    def guide(self, product_id):
        """The usage guide sent with an order of an own or market product."""
        listing = product_id.removeprefix(MARKET_PREFIX)
        if self.market and product_id.startswith(MARKET_PREFIX) and listing.isdigit():
            return self.market.guide(int(listing), self.settings.market_account)
        own = product_id.startswith(OWN_PREFIX) and self.store.product(product_id.removeprefix(OWN_PREFIX))
        return own["guide"] if own else ""

    def order_history(self, chat):
        t = translator(self.store.language(chat))
        rows = []
        for row in self.bank_orders.activity(chat, HISTORY_BUTTONS):
            title = row["title"] or t("wallet_topup")
            label = (f"{row['code']} - {self.local(chat, title)[:40]} - {self.paid_label(row['paid'], row['currency'])} "
                     f"({datetime.fromtimestamp(row['created'], VN_TIME):%d/%m %H:%M})")
            rows.append([button(label, f"{'bo' if row['title'] else 'wt'}:{row['code']}",
                                icon=self.brand_icons.get(product_brand(title)) if row["title"] else None)])
        if not rows:
            self.send(chat, t("no_bank_orders"))
            return
        self.send(chat, f"📊 <b>{t('history_title')}</b>\n\n{t('history_choose')}", parse_mode="HTML",
                  reply_markup=keyboard(*rows, [button(t("history_excel"), "xls")]))

    def send_history_file(self, chat):
        t = translator(self.store.language(chat))
        rows = [t("history_columns").split("|")]
        for row in self.bank_orders.activity(chat):
            state = self.order_state(t, {**dict(row), "buyer": chat}).partition(" ")[2] if row["title"] else t("wallet_topup")
            rows.append([row["code"], self.local(chat, row["title"] or t("wallet_topup")), row["quantity"],
                         f"{Decimal(row['paid']) / 100:.2f}" if row["currency"] == "usdt" else row["paid"], row["currency"].upper(),
                         state, f"{datetime.fromtimestamp(row['created'], VN_TIME):%d/%m/%Y %H:%M}", row["delivery"] or ""])
        self.api.call("sendDocument", chat_id=chat, document=workbook(rows, (20, 45, 10, 14, 9, 28, 18, 60)),
                      file_name="lich-su-mua-hang.xlsx", protect_content=True, request_timeout=30)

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
        t = translator(self.store.language(chat))
        if self.bank_orders and not order_id:
            self.order_history(chat)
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
            self.send(chat, f"{self.menu_emoji('support', '💬')} {t('support_title')}\n\n"
                            f"{self.menu_emoji('telegram', '✈️')} Telegram: @{escape(self.settings.support_username)}\n\n{t('support_note')}",
                      parse_mode="HTML")

    def profile(self, chat, user, message_id=None):
        t = translator(self.store.language(chat))
        name = f"@{user['username']}" if user.get("username") else \
            " ".join(filter(None, (user.get("first_name"), user.get("last_name")))) or str(chat)
        text = f"{self.menu_emoji('profile', '👤')} {t('profile_title')}\n\n{t('profile_name', name=escape(name))}"
        if self.bank_orders:
            text += "\n" + t("profile_spent", amount=self.money(self.bank_orders.spent(chat)))
        settings = self.store.settings() if self.bank_orders else {}
        percent, amount = int(settings.get("referral_percent") or 0), int(settings.get("referral_amount") or 0)
        if percent or amount:
            invited, earned = self.store.db.execute("""
                SELECT (SELECT count(*) FROM bot_customers WHERE referrer=?),
                       (SELECT coalesce(sum(delta), 0) FROM wallet_ledger WHERE buyer=? AND kind='bonus' AND reference GLOB 'REF-*')
            """, (chat, chat)).fetchone()
            reward = vnd(amount) if amount else t("referral_share", percent=percent)
            text += "\n\n" + t("referral_link", reward=reward, link=f"https://t.me/{self.username}?start=ref{chat}",
                                invited=invited, earned=vnd(earned))
        rows = [[button(t("orders"), "orders")], [button(t("menu"), "home")]]
        self.show(chat, text, rows, message_id, parse_mode="HTML")

    def api_origin(self):
        """The web address of the partner API; "" for a bot without one."""
        return self.market.web_origin() if self.market and self.bank_orders else ""

    def api_access(self, chat, message_id=None, renew=False):
        """The customer's own partner API key, for its wallet of this bot, and where to use it."""
        language = self.store.language(chat)
        t, origin = translator(language), self.api_origin()
        key = origin and self.store.api_key(chat, self.settings.market_account, renew, self.bank_orders.currency)
        if not key:
            self.send(chat, t("api_unavailable"))
            return
        self.show(chat, t("api_text", secret=escape(key), url=f"{origin}/api/partner"), [
            [{"text": t("api_docs"), "url": f"{origin}/api-docs?lang={language}"}], [button(t("api_renew"), "apinew")],
            [button(t("menu"), "home")]], message_id, parse_mode="HTML")

    def warranty(self, chat):
        t = translator(self.store.language(chat))
        if not self.bank_orders:
            text = t("warranty_help")
            if self.settings.support_username:
                text += "\n" + t("contact_support", user=self.settings.support_username)
            self.send(chat, text)
            return
        self.show(chat, f"{self.menu_emoji('warranty', '🛡')} {t('warranty_title')}\n\n{t('warranty_menu')}",
                  [[self.menu_button(t, f"warranty_{action}", f"wm:{action}")] for action in ("report", "email", "history")],
                  parse_mode="HTML")

    def ask_warranty(self, chat, step, data, text, rows=None):
        """Ask for the next part of a warranty request; handle_warranty reads the answer."""
        markup = keyboard(*rows) if rows else {"force_reply": True}
        prompt = self.send(chat, text, reply_markup=markup, parse_mode="HTML")
        self.warranty_prompts[chat] = (step, data, monotonic() + 900, prompt.get("message_id") if isinstance(prompt, dict) else None)

    def warranty_action(self, chat, action):
        t = translator(self.store.language(chat))
        if action == "report":
            rows = [[button(f"🛠 {self.local(chat, row['title'])[:40]}", f"wq:{row['code']}")] for row in self.bank_orders.delivered(chat)[:6]]
            self.ask_warranty(chat, "accounts", None, f"{t('warranty_accounts', max=WARRANTY_ACCOUNTS)}\n\n"
                              f"🔍 {t('warranty_by_order')}", rows)
        elif action == "email":
            self.ask_warranty(chat, "old_email", None, f"✉️ {t('warranty_old_email')}")
        elif action == "history":
            rows = self.store.warranties(chat)[:WARRANTY_HISTORY]
            if not rows:
                self.send(chat, f"📊 {t('warranty_none')}")
                return
            entries = []
            for row in rows:
                state = "open" if row["state"] == "open" else row["outcome"] or "fixed"
                entry = (f"<b>{row['code']}</b> · {datetime.fromtimestamp(row['created'], VN_TIME):%d/%m/%Y}\n"
                         f"{escape(self.local(chat, row['title'] or '')[:60])}\n{t('warranty_state_' + state)}")
                # a replacement account is read in full from its order, so the reply is not repeated here
                if row["reply"] and state in {"fixed", "refunded"}:
                    entry += f": {escape(row['reply'][:200])}{'…' if len(row['reply']) > 200 else ''}"
                entries.append(f"{entry}\n/orders {row['order_code']}")
            self.send(chat, f"{t('warranty_history')}\n\n" + "\n\n".join(entries),
                      parse_mode="HTML", protect_content=True)

    def handle_warranty(self, chat, prompt, text, photo):
        step, data = prompt[:2]
        if step == "describe":
            self.submit_warranty(chat, data, text[:1000] or "(ảnh)", photo)
        elif step == "accounts":
            self.find_accounts(chat, text)
        elif step == "old_email":
            self.find_slot(chat, text)
        else:
            self.change_email(chat, *data, text)

    def find_accounts(self, chat, text):
        """The orders of the accounts the buyer listed; a wrong list leaves the question open for another try."""
        t = translator(self.store.language(chat))
        if BANK_ORDER.fullmatch(text.upper()):
            self.request_warranty(chat, text.upper())
            return
        keys = list(dict.fromkeys(account_key(line) for line in text.splitlines() if line.strip()))
        if not 1 <= len(keys) <= WARRANTY_ACCOUNTS:
            self.send(chat, t("warranty_limit", max=WARRANTY_ACCOUNTS))
            return
        orders = self.bank_orders.delivered(chat)
        found, missing, busy = {}, [], []
        for key in keys:
            code = next((order["code"] for order in orders if order_has(order, key)), None)
            if code is None:
                missing.append(key[:60])
            elif self.store.open_warranty(code):
                busy.append(code)
            else:
                found.setdefault(code, []).append(key)
        lines = []
        if missing:
            lines.append(t("warranty_not_found", accounts=escape(", ".join(missing))))
        if busy:
            lines.append(t("warranty_busy", orders=", ".join(dict.fromkeys(busy))))
        if not found:
            self.send(chat, "\n\n".join(lines), parse_mode="HTML")
            return
        accounts = [key for group in found.values() for key in group]
        lines.insert(0, t("warranty_found", count=len(accounts), accounts=escape(", ".join(key[:60] for key in accounts))))
        self.ask_warranty(chat, "describe", found, "\n\n".join([*lines, t("warranty_describe")]))

    def request_warranty(self, chat, code, account=None):
        """Ask what is wrong with an order: with one of its accounts (a delivery line number), or "all" of them."""
        t = translator(self.store.language(chat))
        order = self.bank_orders.get(code, chat) if self.bank_orders else None
        if not order or order["state"] != "fulfilled":
            self.send(chat, t("warranty_unavailable"))
            return
        if self.store.open_warranty(code):
            self.send(chat, t("warranty_exists", order=code))
            return
        keys = []
        if order["quantity"] > 1:  # a single account may itself be delivered on several lines
            keys = [account_key(line) for line in (order["delivery"] or "").splitlines()
                    if line.strip() and not line.startswith("Cấp bù WRM")]  # the heading of a replacement account
        if account is None and len(keys) > 1:
            rows = [[button(key[:40] or "—", f"wa:{code}:{index}")] for index, key in enumerate(keys[:WARRANTY_ACCOUNTS])]
            self.show(chat, t("warranty_pick", order=code), [*rows, [button(t("warranty_whole"), f"wa:{code}:all")]])
            return
        chosen = [keys[int(account)]] if account not in {None, "all"} and int(account) < len(keys) else []
        self.ask_warranty(chat, "describe", {code: chosen}, t("warranty_prompt", order=code))

    def find_slot(self, chat, text):
        t = translator(self.store.language(chat))
        email = text.casefold()
        # an email changed through an earlier request names the same slot
        changed = {row["order_code"] for row in self.store.warranties(chat) if row["state"] == "resolved"
                   and row["note"].startswith(EMAIL_CHANGE) and row["note"].casefold().endswith(f" → {email}")}
        order = next((order for order in self.bank_orders.delivered(chat) if order["code"] in changed
                      or json.loads(order["purchase_data"]).get("customer_email", "").casefold() == email), None) if email else None
        if order is None:
            self.send(chat, t("warranty_not_found", accounts=text[:100] or "—"))
        elif self.store.open_warranty(order["code"]):
            self.send(chat, t("warranty_exists", order=order["code"]))
        else:
            self.ask_warranty(chat, "new_email", (order["code"], text), "✉️ "
                              + t("warranty_new_email", email=escape(text), order=order["code"]))

    def change_email(self, chat, order_code, old, new):
        if not valid_purchase_input("customer_email", new, 1) or new.casefold() == old.casefold():
            self.send(chat, translator(self.store.language(chat))("warranty_bad_email"))
            return
        self.submit_warranty(chat, {order_code: []}, f"{EMAIL_CHANGE}{old} → {new}", None)

    def submit_warranty(self, chat, accounts, note, photo):
        """One request per order; accounts is order code -> the accounts with the problem, empty for the whole order."""
        t = translator(self.store.language(chat))
        self.warranty_prompts.pop(chat, None)
        sent, refused = [], []
        for order_code, keys in accounts.items():
            order = self.bank_orders.get(order_code, chat)
            named = f"Tài khoản: {', '.join(keys)}\n" if keys else ""
            if not order or order["state"] != "fulfilled":
                refused.append(t("warranty_unavailable"))
            elif code := self.store.create_warranty(order_code, chat, named + note, photo):
                sent.append((code, f"{code} · đơn {order_code} · {order['title']}\n{named}"))
            else:
                refused.append(t("warranty_exists", order=order_code))
        if sent:
            self.send(chat, t("warranty_sent", code=", ".join(code for code, _ in sent)))
        if refused:
            self.send(chat, "\n".join(dict.fromkeys(refused)))
        if sent and self.settings.notify_warranty:
            self.notify_admins(f"🛠 Yêu cầu bảo hành · khách {chat}\n\n{note}\n\n{''.join(line for _, line in sent)}"[:3900], photo)

    def process_warranty_notices(self):
        row = self.store.warranty_notice(self.bank_orders.currency if self.bank_orders else None)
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

    def process_wallet_notices(self):
        """Tell a customer that the shop added money to their wallet, or took some, by hand."""
        row = self.bank_orders.wallet_notice() if self.bank_orders else None
        if row is None:
            return False
        t = translator(self.store.language(row["buyer"]))
        try:
            self.send(row["buyer"], t("wallet_credited" if row["delta"] > 0 else "wallet_debited", amount=self.money(abs(row["delta"])),
                                      balance=self.money(self.bank_orders.balance(row["buyer"]))))
        except TelegramError as error:
            if error.code in {0, 429} or error.code >= 500:
                raise  # Telegram is unavailable: retry on a later loop
            # The customer blocked the bot or left: there is nobody to tell.
        self.bank_orders.wallet_told(row["id"])
        return True

    def process_shop_extras(self):
        """Referral rewards and new-stock alerts, at most once a minute."""
        if not self.bank_orders or monotonic() < self.extras_at:
            return
        self.extras_at = monotonic() + 60
        if self.market:
            self.market.release(due_only=True)  # held market money whose warranty period ended
            if self.settings.admin_ids:
                changes, balance = self.market.wallet_news(self.settings.market_account)
                for row in changes:
                    self.notify_admins(f"{'💰 Ví chợ được cộng' if row['delta'] > 0 else '➖ Ví chợ bị trừ'} {vnd(abs(row['delta']))}\n"
                                       + (f"{row['note']}\n" if row["note"] else "") + f"Số dư ví chợ: {vnd(balance)}")
            if self.settings.notify_orders and self.settings.admin_ids:
                for trade in self.market.new_waiting(self.settings.market_account):
                    self.notify_admins(f"{'🎟 Đơn slot' if trade['email'] else '⏳ Đơn giao tay'} từ chợ {trade['code']}\n"
                                       f"{trade['name']} ×{trade['quantity']} · bạn nhận {vnd(trade['cost'])}\n"
                                       + (f"Email: {trade['email']}\n" if trade["email"] else "")
                                       + "Giao hàng trong trang quản trị › Chợ › Đơn chờ giao.")
        settings = self.store.settings()
        for referrer, _, reward in self.bank_orders.reward_referrals(int(settings.get("referral_percent") or 0),
                                                                    int(settings.get("referral_amount") or 0)):
            try:
                self.send(referrer, translator(self.store.language(referrer))("referral_reward", amount=vnd(reward)))
            except TelegramError:
                pass  # the reward is already in the wallet; the message is only a courtesy
        if self.sync is None:
            return
        own = {OWN_PREFIX + row["sku"]: row["stock"] for row in self.store.products(include_hidden=True, limit=-1)
               if row["kind"] not in HANDMADE}
        market, source = self.market.stocked(self.settings.market_account) if self.market else ({}, ())
        added = self.store.stock_added(own, market, source)
        for product, _ in self.source_stock()[1] if added else ():
            product_id = product.product_id
            if product_id in added and settings.get("restock_notice" if product_id in own else "market_notice") == "1":
                self.store.create_stock_notice(product_id, product.name, added[product_id])

    def process_translations(self):
        """Ask ahead for the English of what a Global bot sells, so its buyers seldom see the original first."""
        if not self.global_bot or not self.translations or self.sync is None or monotonic() < self.translate_at:
            return
        self.translate_at = monotonic() + 300
        products = [product for product, _ in self.source_stock()[1]]
        for text in (*self.folder_names.values(), *(product.name for product in products),
                     *(product.description for product in products), *(self.guide(product.product_id) for product in products)):
            self.translations.english(text or "")

    def stock_notice(self, chat, product, count, added):
        """A message telling a customer that accounts were added to a product, with a button that opens it."""
        t = translator(self.store.language(chat))
        brand = self.natural_brands(product)[0]
        icon, marker = self.brand_icons.get(brand), BRAND_MARKERS.get(brand, "📦")
        mark = f'<tg-emoji emoji-id="{icon}">{marker}</tg-emoji>' if icon else marker
        price = self.money(self.bank_orders.price(product, buyer=chat))
        return {"text": f"{mark} {escape(self.local(chat, product.name))}\n{t('stock_added', added=added, stock=format_stock(count), price=price)}",
                "parse_mode": "HTML", "reply_markup": keyboard([button(t("buy_now"), f"si:{source_ref(product.product_id)}")])}

    def process_broadcast(self, budget=1.5):
        if self.broadcast_retry_at > monotonic():
            return True
        job = self.store.broadcast_work(GLOBAL_BOT if self.global_bot else VN_BOT)
        if job is None:
            return False
        targets = self.store.broadcast_targets(job, 20)
        if job["product_id"]:  # sold out again, not for sale in this bot, or old news: the bot was off
            entry = next((entry for entry in self.source_stock()[1] if entry[0].product_id == job["product_id"]), None) if self.sync else None
            if entry is None or self.bank_orders.price(entry[0]) is None or job["created"] < time() - 3600:
                targets = []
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
            text = job["text_en"] if job["text_en"] and self.store.language(user_id) == "en" else job["text"]
            try:
                if job["state"] == "unpinning":
                    self.api.call("unpinChatMessage", chat_id=user_id, message_id=target["message_id"])
                elif job["photo"] is not None:
                    sent = self.api.call("sendPhoto", chat_id=user_id, photo=file_id or job["photo"], caption=text)
                    if not file_id and isinstance(sent, dict) and sent.get("photo"):
                        file_id = sent["photo"][-1]["file_id"]
                        self.store.keep_broadcast_file(job["id"], file_id)
                else:
                    message = self.stock_notice(user_id, *entry, job["added"]) if job["product_id"] else {"text": text}
                    sent = self.api.call("sendMessage", chat_id=user_id, link_preview_options={"is_disabled": True}, **message)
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
        allowed = private_message and (not self.store.is_blocked(chat) or chat in self.settings.admin_ids)
        to_join = self.places_to_join(chat) if allowed else []
        t = translator(self.store.language(chat))
        toast = ({"text": t("join_missing"), "show_alert": True} if to_join and action == "joined" else
                 {"text": t("refresh_products_loading")} if (refresh or action == "sourcerefresh") and not to_join else {})
        self.api.call("answerCallbackQuery", callback_query_id=query["id"], **toast)
        if not allowed:
            return
        self.warranty_prompts.pop(chat, None)
        self.store.remember_customer(query["from"], GLOBAL_BOT if self.global_bot else VN_BOT)
        if to_join:
            # the join message itself is edited to what is left; any other message stays as it was
            self.ask_to_join(chat, to_join, value if action == "joined" else "", message_id if action == "joined" else None)
            return
        if refresh:
            self.refresh_source_listing(chat, message_id, refresh)
            return
        self.catalog_refreshes.pop((chat, message_id), None)
        if action == "home" or (action == "joined" and not value):
            self.home(chat, message_id)
        elif action == "joined":
            self.update({"message": {"chat": message["chat"], "from": query["from"], "text": f"/start {value}"}})
        elif action == "lang":
            if not value:
                self.language_menu(chat, message_id)
            elif value in LANGUAGES:
                self.store.set_language(chat, value)
                self.home(chat, message_id, language_changed=True)
        elif action == "shop" and re.fullmatch(r"[0-9]{1,7}", value):
            self.catalog_groups(chat, message_id, int(value))
        elif action == "all" and re.fullmatch(r"[0-9]{1,7}", value):
            self.catalog(chat, message_id, page=int(value))
        elif action == "category" and re.fullmatch(r"[0-9]{1,18}:[0-9]{1,7}", value):
            category_id, page = map(int, value.split(":"))
            self.catalog(chat, message_id, category_id, page)
        elif action == "item" and SKU.fullmatch(value):
            self.show_product(chat, value)
        elif action == "buy" and SKU.fullmatch(value):
            self.invoice(chat, value)
        elif action == "profile":
            self.profile(chat, query["from"], message_id)
        elif action == "api":
            self.api_access(chat, message_id)
        elif action == "apinew" and value == "yes":
            self.api_access(chat, message_id, renew=True)
        elif action == "apinew":
            self.show(chat, t("api_renew_ask"), [[button(t("api_renew_yes"), "apinew:yes")], [button(t("back"), "api")]], message_id)
        elif action == "orders":
            self.purchases(chat, "")
        elif action == "xls" and self.bank_orders:
            self.send_history_file(chat)
        elif action == "wallet":
            self.wallet(chat)
        elif action == "walletrefresh":
            self.wallet(chat, message_id)
        elif action == "topup":
            self.prompt_topup(chat)
        elif action == "bt" and value in BINANCE_CHANNELS:
            self.prompt_crypto_topup(chat, value)
        elif action == "wo" and TOPUP_ID.fullmatch(value):
            self.prompt_reference(chat, value)
        elif action in {"wt", "wr"} and TOPUP_ID.fullmatch(value):
            self.topup_status(chat, value, resend=action == "wr")
        elif action == "support":
            self.support(chat)
        elif action == "warranty":
            self.warranty(chat)
        elif action == "wm" and self.bank_orders:
            self.warranty_action(chat, value)
        elif action == "wq" and BANK_ORDER.fullmatch(value):
            self.request_warranty(chat, value)
        elif action == "wa" and (choice := re.fullmatch(r"(TMS[0-9A-F]{12}):([0-9]{1,2}|all)", value)):
            self.request_warranty(chat, choice[1], choice[2])
        elif action in {"source", "sourceopen", "sourcenew", "sourcerefresh"}:
            if not value or SOURCE_PAGE.fullmatch(value):
                self.source_catalog(chat, None if action == "sourcenew" else message_id, int(value or 0))
        elif action in {"sourcetypes", "sourcetypesnew"}:
            target = message_id if action == "sourcetypes" else None
            self.source_catalog(chat, target, by_type=True)
        elif action == "sourcefind":
            self.source_search(chat)
        elif action == "b" and (value in BRANDS or CUSTOM_FOLDER.fullmatch(value)):
            self.source_listing(chat, "b", value, message_id=message_id)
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
                self.source_detail(chat, reference, return_path, message_id if back else None)
        elif action == "sourcegroup":
            group, _, page = value.partition(":")
            if group in GROUPS and re.fullmatch(r"[0-9]{1,7}", page):
                self.source_listing(chat, "t", group, message_id=message_id)
        elif action in {"sc", "sq"} and re.fullmatch(r"[a-f0-9]{24}", value):
            self.source_invoice(chat, value, checkout_message=message_id)
        elif action == "pn" and (choice := re.fullmatch(r"([a-f0-9]{24}):([0-9]{1,4})", value)):
            self.choose_quantity(chat, choice[1], choice[2])
        elif action in {"wc", "wp", "qp"} and type(message_id) is int and (choice := PAYMENT_CHOICE.fullmatch(value)):
            method = {"wc": "wallet_preview", "wp": "wallet", "qp": "bank"}[action]
            (self.source_invoice if action == "wc" else self.pay)(
                chat, choice[1], method=method, price=int(choice[2]), checkout_message=int(choice[3]) if choice[3] else message_id)
        elif action == "qx" and type(message_id) is int and (choice := DIRECT_CHOICE.fullmatch(value)):
            self.pay(chat, choice[2], method=choice[1], price=int(choice[3]),
                     checkout_message=int(choice[4]) if choice[4] else message_id)
        elif action in {"pc", "pb", "pw", "px"} and ORDER_ID.fullmatch(value.rpartition(":")[2]):
            channel, _, token = value.rpartition(":")
            draft = self.purchase_drafts.get(chat)
            if not draft or draft.token != token or draft.prompt_id is not None or draft.expires <= monotonic():
                self.send(chat, translator(self.store.language(chat))("purchase_expired"))
                return
            if action == "px":
                method = channel if channel in BINANCE_CHANNELS else None
            else:
                method = draft.method if action == "pc" else "wallet" if action == "pw" or len(draft.emails) > 1 else "bank"
            if method and (action == "pc" or draft.quantity is not None):
                self.pay(chat, source_ref(draft.product.product_id), method=method, price=draft.price,
                         # a chosen quantity is paid once from the message that sums it up
                         checkout_message=message_id if draft.method is None else draft.checkout_message,
                         inputs=draft.inputs, quantity=draft.quantity, emails=draft.emails)
        elif action == "bo" and re.fullmatch(r"TMS[0-9A-F]{12}", value):
            self.bank_order_status(chat, value)
        elif action == "sourceitem" and re.fullmatch(r"[a-f0-9]{24}", value):
            self.source_detail(chat, value, message_id=message_id)
        elif action == "sepay" and message.get("chat", {}).get("type") == "private":
            self.admin(chat, "/sepay", "")

    def update(self, update):
        if "pre_checkout_query" in update:
            self.precheckout(update["pre_checkout_query"])
            return
        if "callback_query" in update:
            self.callback(update["callback_query"])
            return
        if "my_chat_member" in update:
            self.added_to_chat(update["my_chat_member"])
            return
        message = update.get("message", {})
        if message.get("chat", {}).get("type") != "private":
            return
        chat = message["chat"]["id"]
        if self.store.is_blocked(chat) and chat not in self.settings.admin_ids:
            return
        sender = message.get("from") or message["chat"]
        if sender.get("id") == chat:
            self.store.remember_customer(sender, GLOBAL_BOT if self.global_bot else VN_BOT)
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
        if self.bank_orders and (inviter := re.fullmatch(r"/start ref([0-9]{1,15})", text)):
            self.bank_orders.refer(chat, int(inviter[1]))
        if to_join := self.places_to_join(chat):
            start = re.fullmatch(r"/start ((?:buy|item|source)_\S+)", text)
            self.ask_to_join(chat, to_join, start[1] if start else "")
            return
        replied = message.get("reply_to_message", {})
        sender = replied.get("from", {})
        bot_reply = sender.get("is_bot") and sender.get("username", "").casefold() == self.username.casefold()
        warranty_prompt = self.warranty_prompts.get(chat)
        note = (message.get("text") or message.get("caption") or "").strip()
        photo = message.get("photo")
        if note.startswith("/") and not note.startswith("/huy"):
            self.warranty_prompts.pop(chat, None)  # another command leaves the warranty questions
        elif (warranty_prompt and warranty_prompt[2] > monotonic() and (note or photo) and not note.startswith("/")
                and (not replied or (bot_reply and replied.get("message_id") == warranty_prompt[3]))):
            self.handle_warranty(chat, warranty_prompt, note, photo[-1]["file_id"] if photo else None)
            return
        crypto_prompt = self.crypto_topup_prompts.get(chat)
        if (text and not text.startswith("/") and crypto_prompt and crypto_prompt[1] > monotonic()
                and (not replied or (bot_reply and replied.get("message_id") == crypto_prompt[2]))):
            self.create_crypto_topup(chat, crypto_prompt[0], text)
            return
        reference_prompt = self.reference_prompts.get(chat)
        if (text and not text.startswith("/") and reference_prompt and reference_prompt[1] > monotonic()
                and (not replied or (bot_reply and replied.get("message_id") == reference_prompt[2]))):
            self.submit_reference(chat, reference_prompt[0], text)
            return
        draft = self.purchase_drafts.get(chat)
        if text and not text.startswith("/") and draft and draft.prompt_id is not None:
            prompted_reply = bot_reply and replied.get("message_id") == draft.prompt_id
            # other words typed after looking at a product are not an answer to it
            answer = "@" in text if self.asks_emails(draft.product) else text.isdecimal()
            quantity_entry = (draft.method is None and answer and not replied and draft.expires > monotonic()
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
            self.reference_prompts.pop(chat, None)
            t = translator(self.store.language(chat))
            self.send(chat, t("purchase_cancelled" if cancelled_purchase else
                              "warranty_cancelled" if cancelled_warranty else "topup_cancelled"))
        elif command == "/warranty":
            self.warranty(chat)
        elif command == "/api":
            self.api_access(chat)
        elif command == "/id":
            t = translator(self.store.language(chat))
            self.send(chat, f"{t('your_id')}\n{chat}")
        elif command in {"/admin", "/product", "/restock", "/announce", "/hide", "/refund", "/sepay"}:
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
                if (self.market and job["product_id"].startswith(MARKET_PREFIX)
                        and not self.market.settle_source(self.settings.market_account, job, result)):
                    result = Fulfillment("sending", delay=30)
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
                if self.settings.notify_orders and notice["state"] == "review":  # only what needs the shop, not every sale
                    self.notify_admins(f"⚠️ Đơn cần đối soát {notice['code']}\n{notice['title']} ×{notice['quantity']} · "
                                       f"{vnd(notice['amount'])}\nKhách {notice['buyer']}")
        deposit = self.bank_orders.topup_notice()
        if deposit:
            try:
                if deposit["purchase"] and deposit["state"] == "credited":
                    self.buy_paid(deposit)
                else:
                    self.topup_status(deposit["buyer"], deposit["code"])
            except (TelegramError, CatalogError):  # tried again in a minute
                self.bank_orders.topup_notified(deposit["code"], False)
            else:
                self.bank_orders.topup_notified(deposit["code"], True)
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
                if product and product["kind"] in HANDMADE:
                    if self.bank_orders.hold_for_shop(job) and self.settings.notify_orders:
                        email = json.loads(job["purchase_data"]).get("customer_email", "")
                        head = f"🎟 Đơn slot {job['code']}" if product["kind"] == "slot" else f"⏳ Đơn giao tay {job['code']}"
                        self.notify_admins(f"{head}\n{job['title']} · {vnd(job['amount'])}\n" + (f"Email: {email}\n" if email else "")
                                           + "Làm xong bấm Đã xong trong trang quản trị › Đơn hàng.")
                    return True
                if not self.bank_orders.deliver_stock(job):
                    self.bank_orders.finish(job, Fulfillment("rejected"))
                elif self.settings.notify_soldout and not self.store.product(job["product_id"].removeprefix(OWN_PREFIX))["stock"]:
                    self.notify_admins(f"📦 Hết hàng: {job['title']}\nNhập thêm tài khoản trong trang quản trị › Sản phẩm.")
                return True
            elif job.get("product_id", "").startswith(MARKET_PREFIX):
                listing = self.market.source_listing(job["product_id"]) if self.market else None
                if listing is None:
                    delivery = self.market.deliver(self.settings.market_account, job) if self.market else None
                    if delivery is WAITING:
                        # the seller hands a "manual" product over by hand: look again in a minute
                        self.bank_orders.finish(job, Fulfillment("supplier_pending", delay=60))
                        return True
                    self.bank_orders.finish(job, Fulfillment("fulfilled", delivery) if delivery else Fulfillment("rejected"))
                    return True
                taken = self.bank_orders.source_codes() | self.market.source_codes()
                if kind := provider_kind(listing["sku"]):
                    work = self.executor.submit(fulfill_provider, kind, self.market.provider_key(kind),
                                                {**job, "product_id": listing["sku"], "source_name": listing["name"],
                                                 "taken": taken}, self.market.deposit_settings()["rate"],
                                                self.settings.test)
                    self.bank_job = (job, work)
                    return True
                # The order's cost is the market price the shop pays; the source is asked for its own price.
                source = self.market.source_products().get(listing["sku"])
                paid = sale_cost(source, quantity=job["quantity"]) or job["cost"]
                work = self.executor.submit(fulfill_order, self.catalog_source()[0],
                                            {**job, "product_id": listing["sku"], "cost": paid,
                                             "source_name": source.name if source else listing["name"],
                                             "taken": taken}, self.settings.test)
            else:
                work = self.executor.submit(fulfill_order, self.settings.supplier_key,
                                            {**job, "source_name": job["title"], "taken": self.bank_orders.source_codes()}, self.settings.test)
            self.bank_job = (job, work)
        return bool(self.bank_job)

    def catalog_source(self):
        """(key, seconds) the catalog syncs with: the admin's source key, refreshed here only at checkout, when the
        bot sells through the market; else the bot's own key and timer."""
        if self.market:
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

    def with_admins(self, settings):
        """Settings whose admin IDs include those of the admins named by @username who have written to the bot, and
        whose Support contact is an admin's username even when every admin is given by ID."""
        found = self.store.user_ids(settings.admin_usernames)
        if found - settings.admin_ids:
            settings = replace(settings, admin_ids=settings.admin_ids | found)
        if not settings.support_username and (name := self.store.username(settings.admin_ids)):
            settings = replace(settings, support_username=name)
        return settings

    def run(self, reload_settings=None, *, on_ready=None, refresh_branding=None):
        offset = 0
        poll_timeout = 0
        while True:
            try:
                if reload_settings is not None:
                    settings = self.with_admins(reload_settings(self.settings))
                    if settings.token != self.settings.token:
                        self.api = Telegram(settings)
                    if refresh_branding and (settings.brand_logos, settings.admin_ids) != (self.settings.brand_logos, self.settings.admin_ids):
                        self.brand_icons, self.menu_icons = refresh_branding(settings, self.api)
                    self.api.animated = bool(self.menu_icons)
                    self.settings = settings
                    if self.bank_orders and self.bank_orders.currency == "usdt":
                        self.bank_orders.rate = settings.binance.rate if settings.binance else 0
                if self.sync and (source := self.catalog_source()) != (self.sync.key, self.sync.seconds):
                    if self.sync.future is not None:
                        self.sync.future.cancel()
                    self.sync.configure(*source)
                updates = self.api.call("getUpdates", offset=offset, timeout=poll_timeout, limit=30, request_timeout=15,
                                        allowed_updates=["message", "callback_query", "pre_checkout_query", "my_chat_member"])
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
                # The Vietnam bot of a shop runs its shared chores (Stars, referrals, restock) once for both bots; each bot
                # sends its own broadcasts, to the customers who chat with it.
                poll_timeout = 0 if not self.global_bot and self.process_payment_work() else 8
                sepay_pending = self.process_sepay_lookup()
                self.process_catalog_sync()
                self.process_translations()
                broadcast_pending = self.process_broadcast()
                warranty_pending = self.process_warranty_notices()
                wallet_pending = self.process_wallet_notices()
                if not self.global_bot:
                    self.process_shop_extras()
                if (bank_pending or sepay_pending or broadcast_pending or warranty_pending or wallet_pending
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
            LOG.warning("Telegram chưa thực hiện được yêu cầu (%s): %s", error.code, error.description)
