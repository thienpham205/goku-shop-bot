import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from app.services.payments.binance import BinanceTopups
from app.services.payments.sepay import Sepay


APP_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = os.environ.get("GOKU_BOT_ROOT")
ROOT = Path(INSTANCE_DIR).resolve() if INSTANCE_DIR else APP_DIR.parent
DATA = ROOT / "data"
DOTENV = ROOT / ".env"
# A Global bot shares its shop with a Vietnam bot: that bot's .env first, then its own (token and region).
SHARED_DOTENV = Path(os.environ["GOKU_SHARED_ENV"]) if os.environ.get("GOKU_SHARED_ENV") else None


# The group and the channel customers must join before they can use the bot. Each bot has its own.
JOIN_KEYS = {"JOIN_GROUP": "group", "JOIN_CHANNEL": "channel"}


def join_place(value):
    """(link, chat Telegram can be asked about) of a public link or @name, or of an invite link followed by the chat's ID."""
    site = r"(?:https?://)?(?:t|telegram)\.me/"
    if found := re.fullmatch(rf"(?:{site}|@)([A-Za-z][A-Za-z0-9_]{{3,31}})/?", value):
        return f"https://t.me/{found[1]}", f"@{found[1]}"
    found = re.fullmatch(rf"{site}(?:\+|joinchat/)([A-Za-z0-9_-]{{8,64}})/?(?:\s+(-[0-9]{{5,16}}))?", value)
    if not found:
        raise ValueError("Link chưa đúng. Dán link dạng https://t.me/ten_nhom.")
    if not found[2]:
        raise ValueError("Link mời kín cần thêm ID ở phía sau, ví dụ https://t.me/+AbCdEf123456 -1001234567890.")
    return f"https://t.me/+{found[1]}", int(found[2])


def read_config():
    values = {}
    for path in (SHARED_DOTENV, DOTENV):
        if path == DOTENV:
            for key in JOIN_KEYS:
                values.pop(key, None)
        if path and path.exists():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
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
    welcome: str = ""
    brand_logos: bool = True
    notify_orders: bool = True
    notify_warranty: bool = True
    notify_soldout: bool = True
    market_db: str = ""
    market_account: str = ""
    # "vn" sells in VND by bank transfer; "global" sells in USDT, topped up through Binance Pay or BEP20.
    region: str = "vn"
    # SePay or Pay2S (PAYMENT_PROVIDER) calls the web admin's webhook with the key for each transfer; an older
    # setup with a SePay bank account UUID has the bot ask SePay instead (sepay.ready).
    bank_webhook: bool = False
    admin_usernames: frozenset = frozenset()
    join: tuple = ()  # (kind, link, chat) customers must join first

    @classmethod
    def load(cls):
        values = read_config()
        token = values.get("BOT_TOKEN", "").strip()
        if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token):
            raise ValueError("Điền token của bot mới từ @BotFather vào BOT_TOKEN trong .env.")
        # ADMIN_IDS: Telegram IDs or @usernames; the bot finds a username's ID once that admin has written to it
        entries = [value.strip() for value in values.get("ADMIN_IDS", "").split(",") if value.strip()]
        if not all(re.fullmatch(r"[0-9]+|@[A-Za-z0-9_]{5,32}", value) for value in entries):
            raise ValueError("ADMIN_IDS phải là ID số hoặc @username, phân cách bằng dấu phẩy.")
        admins = frozenset(int(value) for value in entries if value.isdigit())
        admin_usernames = frozenset(value[1:].lower() for value in entries if value.startswith("@"))
        chat = values.get("ANNOUNCE_CHAT", "").strip()
        if re.fullmatch(r"-?[0-9]+", chat):
            chat = int(chat)
        elif chat and not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", chat):
            raise ValueError("ANNOUNCE_CHAT phải là @username hoặc ID số của kênh.")
        # The Support button names the first admin given by @username (an ID-only admin is looked up by the bot).
        support = next((value[1:] for value in entries if value.startswith("@")), "")
        name = values.get("SHOP_NAME", "").strip() or "Tiệm Mã Số"
        test = values.get("TELEGRAM_TEST", "0") == "1"
        seconds = values.get("CANBOSO_SYNC_SECONDS", "900").strip()
        if not re.fullmatch(r"[0-9]{1,9}", seconds):
            raise ValueError("CANBOSO_SYNC_SECONDS phải là số giây nguyên từ 0 trở lên.")
        try:
            welcome = json.loads(values.get("BOT_WELCOME", '""'))
        except ValueError:
            raise ValueError("BOT_WELCOME phải là chuỗi JSON.") from None
        if not isinstance(welcome, str) or len(welcome) > 600:
            raise ValueError("BOT_WELCOME phải là văn bản tối đa 600 ký tự.")
        join = tuple((kind, *join_place(value)) for key, kind in JOIN_KEYS.items() if (value := values.get(key, "").strip()))
        pay2s = values.get("PAYMENT_PROVIDER", "").strip() == "pay2s"
        bank_webhook = bool(values.get("PAY2S_TOKEN" if pay2s else "SEPAY_API_TOKEN", "").strip())
        return cls(token, admins, name[:64], chat or None, support, test,
                   values.get("CANBOSO_API_KEY", "").strip(), int(seconds),
                   None if pay2s else Sepay(values.get("SEPAY_API_TOKEN", "").strip(),
                                            values.get("SEPAY_BANK_ACCOUNT_ID", "").strip(),
                                            values.get("SEPAY_SANDBOX", "0") == "1"),
                   values.get("SEPAY_QR_ACCOUNT", "").strip(), values.get("SEPAY_QR_BANK", "").strip(),
                   values.get("SEPAY_QR_PREFIX", "").strip(), None if test else BinanceTopups.from_config(values),
                   welcome, values.get("CATALOG_BRAND_LOGOS", "1") == "1",
                   values.get("NOTIFY_ORDERS", "1") == "1", values.get("NOTIFY_WARRANTY", "1") == "1",
                   values.get("NOTIFY_SOLDOUT", "1") == "1", values.get("MARKET_DB", "").strip(),
                   values.get("MARKET_ACCOUNT", "").strip(),
                   "global" if values.get("BOT_REGION", "").strip().lower() == "global" else "vn", bank_webhook, admin_usernames,
                   join)
