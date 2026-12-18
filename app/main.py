import argparse
import logging
import os
from pathlib import Path
import sys
from concurrent.futures import ThreadPoolExecutor

from app.bot.handlers import (
    LOG, CatalogSync, ShopBot, Telegram, TelegramError, can_use_button_logos, load_icon_ids,
)
from app.bot.navigation import BRANDS
from app.config import DATA, DOTENV, INSTANCE_DIR, ROOT, Settings, read_config
from app.services.payments.sepay_orders import BankOrders
from app.services.shop import ShopStore
from app.services.supplier import CatalogError, SupplierCatalog, fetch_products, source_ref


def catalog_path(key, direct, market_db="", market_account=""):
    if direct:
        # Never overwrite the shared market catalog with a shop's private prices.
        return DATA / f"canboso-{source_ref(key)}.sqlite3"
    if market_db and market_account:
        return Path(market_db).with_name("source.sqlite3")
    return DATA / "canboso.sqlite3"


def config_revision():
    try:
        stat = DOTENV.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def configuration_reloader(revision, bot_id):
    def reload_settings(previous):
        nonlocal revision
        current = config_revision()
        if current is None or current == revision:
            return previous
        try:
            settings = Settings.load()
        except OSError:
            LOG.warning("Chưa đọc được tệp cấu hình mới. Bot sẽ thử lại.")
            return previous
        except ValueError:
            revision = current
            LOG.warning("Cấu hình mới chưa hợp lệ. Bot tiếp tục dùng cấu hình đang chạy.")
            return previous
        revision = current
        if (settings.canboso_direct != previous.canboso_direct
                or (settings.canboso_direct and settings.supplier_key != previous.supplier_key)):
            LOG.warning("Cần khởi động lại bot để đổi nguồn mua hoặc khóa Canboso riêng.")
            return previous
        try:
            if settings.test != previous.test or settings.token.partition(":")[0] != str(bot_id):
                LOG.warning("Cấu hình mới đổi bot hoặc môi trường. Cần khởi động lại để đổi cơ sở dữ liệu.")
                return previous
            if settings.token != previous.token and Telegram(settings).call("getMe")["id"] != bot_id:
                LOG.warning("Token mới không thuộc bot đang chạy.")
                return previous
        except TelegramError:
            LOG.warning("Telegram chưa xác thực được token mới. Bot tiếp tục dùng token đang chạy.")
            return previous
        LOG.info("Đã cập nhật cấu hình từ .env.")
        return settings

    return reload_settings


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Cửa hàng Telegram")
    parser.add_argument("--sync-products", action="store_true", help="Đồng bộ danh mục và thoát")
    args = parser.parse_args()
    try:
        if args.sync_products:
            values = read_config()
            key = values.get("CANBOSO_API_KEY", "").strip()
            products = fetch_products(key)
            DATA.mkdir(exist_ok=True)
            catalog = SupplierCatalog(catalog_path(key, values.get("CANBOSO_DIRECT", "0").strip() == "1"))
            try:
                catalog.save(products)
            finally:
                catalog.close()
            LOG.info("Đã cập nhật %s sản phẩm.", len(products))
            return 0
        revision = config_revision()
        settings = Settings.load()
        api = Telegram(settings)
        identity = api.call("getMe")
        expected = os.environ.get("GOKU_BOT_ID")
        if expected and str(identity["id"]) != expected:
            raise ValueError("Token không thuộc bot đã kết nối với cửa hàng này.")
        api.call("setMyCommands", commands=[
            {"command": "start", "description": "Mở cửa hàng"},
            {"command": "shop", "description": "Danh mục sản phẩm"},
            {"command": "search", "description": "Tìm sản phẩm theo tên"},
            {"command": "orders", "description": "Đơn hàng và mã đã mua"},
            {"command": "vi", "description": "Xem số dư ví"},
            {"command": "nap", "description": "Nạp tiền"},
            {"command": "lang", "description": "Ngôn ngữ / Language"},
        ])
        DATA.mkdir(exist_ok=True)
        path = DATA / (f"shop-test-{identity['id']}.sqlite3" if settings.test else f"shop-{identity['id']}.sqlite3")
        catalog = SupplierCatalog(catalog_path(settings.supplier_key, settings.canboso_direct,
                                               settings.market_db, settings.market_account))
        store = ShopStore(path)
        try:
            LOG.info("@%s đã chạy. Ctrl+C để dừng.", identity["username"])
            if not settings.admin_ids:
                LOG.info("Gửi /id trong chat với bot rồi điền ADMIN_IDS vào .env và khởi động lại.")
            with ThreadPoolExecutor(max_workers=3) as executor:
                sync = CatalogSync(catalog, executor, settings.supplier_key, settings.sync_seconds)

                def branding(current, client):
                    if not current.brand_logos:
                        return {}, {}
                    brand = load_icon_ids("emoji_ids", keys=BRANDS)
                    menu = load_icon_ids("menu_emoji_ids")
                    if (brand or menu) and not can_use_button_logos(client, identity, current.admin_ids):
                        return {}, {}
                    return brand, menu

                brand_icons, menu_icons = branding(settings, api)
                def ready():
                    (ROOT / ".polling-ready").touch()

                ShopBot(api, store, settings, identity["username"], sync,
                        brand_icons=brand_icons, menu_icons=menu_icons, executor=executor,
                        bank_orders=BankOrders(store)).run(configuration_reloader(revision, identity["id"]),
                                                          on_ready=ready if INSTANCE_DIR else None, refresh_branding=branding)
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
