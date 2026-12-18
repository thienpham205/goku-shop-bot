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


def read_config():
    values = {}
    if DOTENV.exists():
        for line in DOTENV.read_text(encoding="utf-8-sig").splitlines():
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
    canboso_direct: bool = False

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
        direct = values.get("CANBOSO_DIRECT", "0").strip()
        key = values.get("CANBOSO_API_KEY", "").strip()
        if direct not in {"0", "1"} or (direct == "1" and not key):
            raise ValueError("CANBOSO_DIRECT phải là 0 hoặc 1. Khi bật cần có CANBOSO_API_KEY riêng của shop.")
        seconds = values.get("CANBOSO_SYNC_SECONDS", "900").strip()
        if not re.fullmatch(r"[0-9]{1,9}", seconds):
            raise ValueError("CANBOSO_SYNC_SECONDS phải là số giây nguyên từ 0 trở lên.")
        try:
            welcome = json.loads(values.get("BOT_WELCOME", '""'))
        except ValueError:
            raise ValueError("BOT_WELCOME phải là chuỗi JSON.") from None
        if not isinstance(welcome, str) or len(welcome) > 600:
            raise ValueError("BOT_WELCOME phải là văn bản tối đa 600 ký tự.")
        return cls(token, admins, name[:64], chat or None, support, test,
                   key, int(seconds),
                   Sepay(values.get("SEPAY_API_TOKEN", "").strip(),
                         values.get("SEPAY_BANK_ACCOUNT_ID", "").strip(),
                         values.get("SEPAY_SANDBOX", "0") == "1"),
                   values.get("SEPAY_QR_ACCOUNT", "").strip(), values.get("SEPAY_QR_BANK", "").strip(),
                   values.get("SEPAY_QR_PREFIX", "").strip(), None if test else BinanceTopups.from_config(values),
                   welcome, values.get("CATALOG_BRAND_LOGOS", "1") == "1",
                   values.get("NOTIFY_ORDERS", "1") == "1", values.get("NOTIFY_WARRANTY", "1") == "1",
                   values.get("NOTIFY_SOLDOUT", "1") == "1", values.get("MARKET_DB", "").strip(),
                   values.get("MARKET_ACCOUNT", "").strip(), direct == "1")
