import json
from concurrent.futures import Future
from decimal import Decimal
from email.message import Message
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from app.bot.handlers import (
    CATALOG_BUTTON_LIMIT, CATALOG_PAGE, CatalogSync, ShopBot, load_icon_ids,
)
from app.bot.navigation import BRAND_MARKERS, BRANDS, product_brand
from app.config import Settings
from app.services.shop import ShopStore
from app.services.supplier import (
    AWAITING_SUPPLIER_FUNDS, GGPAY_PRODUCT_ID, CatalogError, SupplierCatalog, SupplierProduct,
    fetch_products, fulfill_order, parse_products, source_ref,
)
from tests.test_shop import FakeTelegram


def response(product_id="item-1", available=3):
    return {"success": True, "products": [{
        "productId": product_id,
        "name": "Tài khoản Canva mẫu",
        "productType": "slot",
        "description": "Nội dung mẫu",
        "price": {"amount": Decimal("50000"), "currency": "VND"},
        "availability": {"available": available, "sold": 12},
        "promotions": [{"type": "bulk_discount", "minQty": 3, "percent": Decimal("12.5")}],
        "purchaseRequirements": {"customerEmail": True, "quantityFixed": 1,
                                 "slotMonths": True, "allowedMonths": [3, 1, 3]},
    }]}


class CatalogTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.catalog = SupplierCatalog(Path(directory.name) / "catalog.sqlite3")
        self.addCleanup(self.catalog.close)

    @patch("app.services.supplier.build_opener")
    @patch("app.services.supplier.fetch_products")
    @patch("app.services.supplier.fetch_balance", side_effect=[10000, 20000])
    def test_retry_waits_for_funds_then_reuses_its_original_purchase_key(self, balance, fetch, opener):
        fetch.return_value = [SupplierProduct("item", "Trial", "account", "20000", "VND", 5, "")]
        job = {"state": AWAITING_SUPPLIER_FUNDS, "attempts": 1, "cost": 20000, "product_id": "item",
               "order_id": "TMS123456789ABC", "purchase_data": '{"quantity":1}'}
        retry = fulfill_order("fixture-key", job)
        self.assertEqual(retry.state, AWAITING_SUPPLIER_FUNDS)
        opener.assert_not_called()
        fetch.assert_not_called()
        call = opener.return_value.open
        call.return_value = BytesIO(b'{"success":true,"order":{"status":"completed","orderCode":"PROVIDER123"},"delivery":{"accounts":[{"user":"fixture"}]}}')
        self.assertEqual(fulfill_order("fixture-key", job).state, "fulfilled")
        self.assertEqual(call.call_args.args[0].get_header("Idempotency-key"), job["order_id"])

    @patch("app.services.supplier.build_opener")
    @patch("app.services.supplier.fetch_products")
    def test_ggpay_fulfills_every_purchased_unit(self, fetch, opener):
        fetch.return_value = [SupplierProduct(GGPAY_PRODUCT_ID, "GGPay", "account", "200000", "VND", 5, "")]
        payload = {"success": True, "order": {"orderCode": "SAMPLE123", "status": "completed"},
                   "delivery": {"accounts": [{"user": f"fixture-{i}"} for i in range(3)]}}
        call = opener.return_value.open
        call.return_value = BytesIO(json.dumps(payload).encode())
        order = {"state": "paid", "attempts": 1, "cost": 600000, "product_id": GGPAY_PRODUCT_ID,
                 "order_id": "TMS123456789ABC", "purchase_data": '{"quantity":3}'}
        fulfilled = fulfill_order("fixture-key", order)
        self.assertEqual(json.loads(call.call_args.args[0].data)["quantity"], 3)
        self.assertEqual(fulfilled.state, "fulfilled")
        self.assertEqual(fulfilled.content.count("fixture-"), 3)
        call.reset_mock()
        fetch.return_value = [SupplierProduct(GGPAY_PRODUCT_ID, "GGPay", "account", "200000", "VND", 2, "")]
        self.assertEqual(fulfill_order("fixture-key", order).state, "rejected")
        call.assert_not_called()

    @patch("app.services.supplier.build_opener")
    @patch("app.services.supplier.fetch_products")
    def test_upgrade_purchase_idempotency_and_read_only_completion(self, fetch, opener):
        product = SupplierProduct("locket-id", "Locket Gold", "upgrade_account", "60000", "VND", 2, "")
        fetch.return_value = [product]
        call = opener.return_value.open
        call.side_effect = [
            BytesIO(b'{"success":true,"order":{"orderCode":"UPGRADE123","status":"paid"}}'),
            BytesIO(b'{"success":true,"orders":[{"orderCode":"UPGRADE123","status":"completed"}]}'),
        ]
        job = {"state": "paid", "attempts": 1, "cost": 60000, "product_id": product.product_id,
               "order_id": "TMS123456789ABC", "purchase_data": '{"quantity":1,"customer_accounts":["example-id"]}'}
        accepted = fulfill_order("fixture", job)
        self.assertEqual((accepted.state, accepted.delay), ("supplier_pending", 30))  # asked about again soon
        request = call.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Idempotency-key"), job["order_id"])
        self.assertEqual(json.loads(request.data)["customer_accounts"], ["example-id"])
        completed = fulfill_order("fixture", job | {"state": "supplier_pending", "provider_code": accepted.provider_code})
        self.assertEqual(completed.state, "fulfilled")
        request = call.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {"orderCode": ["UPGRADE123"]})
        fetch.assert_called_once()

    @patch("app.services.supplier.build_opener")
    def test_a_purchase_whose_answer_was_lost_is_found_in_the_sources_orders(self, opener):
        def row(code="S1", name="Slot", amount=250_000, at="2026-12-26T11:18:20.807Z"):
            return {"orderCode": code, "productName": name, "status": "completed", "quantity": 1,
                    "payment": {"amount": amount, "currency": "VND"}, "createdAt": at}

        def ask(rows, **changes):
            refusal = HTTPError("https://x", 400, "", Message(), BytesIO(b'{"success":false,"message":"a@b.co already sent"}'))
            opener.return_value.open.side_effect = [refusal, BytesIO(json.dumps({"success": True, "orders": rows}).encode())]
            job = {"state": "sending", "attempts": 3, "cost": 250_000, "product_id": "slot", "order_id": "TMS1", "confirmed_at": 1798283894,
                   "purchase_data": '{"quantity":1,"customer_email":"a@b.co"}', "source_name": "Slot", "taken": {"OLD"}}
            with self.assertLogs("shop") as logs:
                result = fulfill_order("fixture", job | changes)
            self.assertNotIn("a@b.co", str(logs.output))
            return result.state, result.provider_code

        before = row("S0", at="2026-12-26T09:00:00.000Z")
        self.assertEqual(ask([row(), row("OLD"), row("S2", "Other"), before]), ("supplier_pending", "S1"))
        self.assertEqual(ask([row(), row("S2"), before]), ("sending", None))  # which one is ours?
        self.assertEqual(ask([row(amount=1), before]), ("sending", None))
        self.assertEqual(ask([before]), ("sending", None))
        self.assertEqual(ask([row()], attempts=2), ("sending", None))  # another shop's purchase may still be on its way
        with patch("app.services.supplier.fetch_balance", return_value=10**9), patch("app.services.supplier.fetch_products", return_value=[
                SupplierProduct("slot", "Slot", "slot", "250000", "VND", None, "", {"customerEmail": True})]):
            waiting = {"state": AWAITING_SUPPLIER_FUNDS}
            self.assertEqual(ask([row(), before], **waiting), ("supplier_pending", "S1"))  # not refunded: the source has the order
            self.assertEqual(ask([row(), row("S2"), before], **waiting)[0], "sending")
            self.assertEqual(ask([row("S9", "Other")], **waiting)[0], "sending")  # the list does not reach back far enough
            self.assertEqual(ask([before], **waiting)[0], "rejected")

    @patch("app.services.supplier.build_opener")
    def test_supplier_cancellation_cancels_the_shop_order(self, opener):
        opener.return_value.open.return_value = BytesIO(
            b'{"success":true,"orders":[{"orderCode":"UPGRADE123","status":"cancelled"}]}')
        job = {"state": "supplier_pending", "provider_code": "UPGRADE123"}
        self.assertEqual(fulfill_order("fixture", job).state, "rejected")

    @patch("app.services.supplier.build_opener")
    def test_calls_documented_get_and_parses_price_and_stock(self, opener):
        opener.return_value.open.return_value = BytesIO(b'''{
            "success": true, "products": [{
                "productId": "item-1", "name": "Sample", "productType": "slot",
                "price": {"amount": 0.96, "currency": "USD"}, "availability": {"available": null}
            }]
        }''')
        product, = fetch_products("mock+with/characters")
        request = opener.return_value.open.call_args.args[0]
        target = urlsplit(request.full_url)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(target.hostname, "canboso.com")
        self.assertEqual(target.path, "/api/v2/telegram-buyer/products")
        self.assertEqual(parse_qs(target.query), {"key": ["mock+with/characters"]})
        self.assertEqual(product.price_label(), "0,96 USD")
        self.assertIsNone(product.available)

    @patch("app.services.supplier.build_opener")
    def test_api_errors_keep_retry_delay_and_do_not_disclose_url(self, opener):
        opener.return_value.open.side_effect = HTTPError("https://example.com/?key=secret", 429, "secret",
                                                         {"Retry-After": "180"}, BytesIO())
        with self.assertRaises(CatalogError) as outcome:
            fetch_products("secret")
        self.assertEqual(outcome.exception.retry_after, 180)
        self.assertNotIn("secret", str(outcome.exception))

    @patch("app.services.supplier.build_opener")
    @patch("app.services.supplier.fetch_products")
    def test_null_stock_slot_fulfillment_rechecks_availability(self, fetch, opener):
        raw = response(available=None)
        item = raw["products"][0]
        item["purchaseRequirements"] = {"customerEmail": True, "quantityFixed": 1}
        products = parse_products(raw)
        self.catalog.save(products)
        fetch.return_value = self.catalog.load()[1]
        self.assertEqual(fetch.return_value[0].stock_label(), "∞")
        job = {"state": "paid", "attempts": 1, "cost": 50000, "product_id": "item-1",
               "order_id": "TMS123456789ABC",
               "purchase_data": '{"quantity":1,"customer_email":"buyer@example.test"}'}
        call = opener.return_value.open
        call.return_value = BytesIO(b'{"success":true,"order":{"orderCode":"SLOT123","status":"paid"}}')
        self.assertEqual(fulfill_order("fixture", job).state, "supplier_pending")
        self.assertEqual(json.loads(call.call_args.args[0].data)["customer_email"], "buyer@example.test")
        item["availability"]["available"] = 0
        fetch.return_value = parse_products(raw)
        self.assertEqual(fulfill_order("fixture", job).state, "rejected")
        call.assert_called_once()
        del item["availability"]["available"]
        with self.assertRaises(CatalogError):
            parse_products(raw)

    def test_sync_failure_keeps_last_snapshot_and_valid_refresh_replaces_it(self):
        self.catalog.save(parse_products(response()))
        executor = Mock()
        failure = Future()
        failure.set_exception(CatalogError("API tạm lỗi"))
        success = Future()
        success.set_result(parse_products(response("item-2", 0)))
        executor.submit.side_effect = [failure, success]
        sync = CatalogSync(self.catalog, executor, "mock", 0)
        sync.request(100)
        with self.assertLogs("shop", level="WARNING"):
            self.assertEqual(sync.tick(), (100, "API tạm lỗi"))
        self.assertEqual(self.catalog.load()[1][0].product_id, "item-1")
        sync.request(100)
        self.assertEqual(sync.tick(), (100, "Đã cập nhật 1 sản phẩm."))
        self.assertEqual(self.catalog.load()[1][0].available, 0)
        self.assertEqual(self.catalog.load()[1][0].product_id, "item-2")
        with self.assertRaises(CatalogError):
            parse_products({"success": True, "products": [{"productId": "broken"}]})

    def test_grouped_menu_source_card_and_admin_only_sync(self):
        self.catalog.save(parse_products(response()))
        with TemporaryDirectory() as directory:
            store = ShopStore(Path(directory) / "shop.sqlite3")
            try:
                store.upsert_product("local", "Gói tại chỗ", 20, "Học tập")
                store.upsert_product("local", "Gói nội bộ", 25)
                store.add_stock("local", ["LOCAL-1"])
                api = FakeTelegram()
                executor = Mock()
                sync = CatalogSync(self.catalog, executor, "mock", 0)
                bot = ShopBot(api, store, Settings("", frozenset({100}), "Tiệm", None, "", True), "ExampleBot", sync)

                bot.catalog_groups(101)
                groups = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
                group = groups[0][0]
                self.assertEqual(group["text"], "Học tập")
                bot.callback({"id": "group", "from": {"id": 101}, "message": {"chat": {"id": 101}},
                              "data": group["callback_data"]})
                listing = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
                self.assertIn("25 ⭐ · 📦 1", listing[0][0]["text"])

                bot.source_listing(101, "t", "slot")
                supplier_button = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]
                self.assertIn("| 50k | 📦 3", supplier_button["text"])
                bot.callback({"id": "source", "from": {"id": 101}, "message": {"chat": {"id": 101}},
                              "data": supplier_button["callback_data"]})
                card = api.sent("sendMessage")[-1]
                self.assertIn("Giá nguồn: 50.000 đ", card["text"])
                self.assertNotIn("Đã bán", card["text"])
                self.assertNotIn("Canboso", card["text"])
                self.assertNotIn("Mã nguồn", card["text"])
                self.assertIn("Từ 3 sản phẩm: giảm 12,5%", card["text"])
                self.assertIn("Cần email người nhận", card["text"])
                self.assertIn("Số lượng mỗi đơn: 1", card["text"])
                self.assertIn("Kỳ hạn: 1, 3 tháng", card["text"])
                self.assertNotIn("buy:", str(card["reply_markup"]))
            finally:
                store.close()

    def test_snapshot_from_earlier_schema_loads_with_optional_metadata(self):
        old = {"product_id": "old-1", "name": "Bản trước", "group": "account", "amount": "55",
               "currency": "USD", "available": 0, "description": ""}
        with self.catalog.db:
            self.catalog.db.execute("INSERT INTO supplier_catalog VALUES (1, ?, ?)", (1700000000, json.dumps([old])))
        _, products = self.catalog.load()
        self.assertEqual(products[0].stock_label(), "0")
        self.assertIsNone(products[0].sold)
        self.assertEqual(products[0].promotion_labels(), [])
        self.assertEqual(products[0].requirement_labels(), [])

    def test_buying_menu_opens_synced_groups_when_shop_stock_is_empty(self):
        self.catalog.save(parse_products(response()))
        with TemporaryDirectory() as directory:
            store = ShopStore(Path(directory) / "shop.sqlite3")
            try:
                api = FakeTelegram()
                sync = CatalogSync(self.catalog, Mock(), "mock", 0)
                bot = ShopBot(api, store, Settings("", frozenset({100}), "Tiệm", None, "", True), "ExampleBot", sync,
                              brand_icons={"canva": "5368324170671202286"},
                              menu_icons={"shop": "5451937962629544243", "stock": "5231200819986047254"})
                bot.home(101)
                home = api.sent("sendMessage")[-1]
                purchase = home["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(purchase["text"], "Mua hàng")
                self.assertEqual(purchase["icon_custom_emoji_id"], "5451937962629544243")
                self.assertIn('<tg-emoji emoji-id="5451937962629544243">🛍</tg-emoji>', home["text"])
                bot.callback({"id": "shop", "from": {"id": 101}, "message": {"chat": {"id": 101}, "message_id": 9},
                              "data": purchase["callback_data"]})
                opened = api.sent("editMessageText")[-1]
                self.assertTrue(opened["text"].startswith("🛍"))
                self.assertIn("b:canva", str(opened["reply_markup"]))
                self.assertIn("sourcetypes", str(opened["reply_markup"]))
                canva = opened["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(canva["text"], "Canva")
                self.assertEqual(canva["icon_custom_emoji_id"], "5368324170671202286")
                for view, key in (("b", "canva"), ("t", "all"), ("q", "canva")):
                    bot.source_listing(101, view, key)
                    listing = api.sent("sendMessage")[-1]
                    product = listing["reply_markup"]["inline_keyboard"][0][0]
                    self.assertEqual(product["icon_custom_emoji_id"], "5368324170671202286")
                    self.assertIn("| 📦 3", product["text"])
                    self.assertIn('<tg-emoji emoji-id="5231200819986047254">📊</tg-emoji>', listing["text"])

                fallback_api = FakeTelegram()
                fallback = ShopBot(fallback_api, store, bot.settings, bot.username, sync)
                fallback.catalog_groups(101)
                self.assertFalse(fallback_api.sent("sendPhoto"))
                catalog = fallback_api.sent("sendMessage")[-1]
                canva = catalog["reply_markup"]["inline_keyboard"][0][0]
                self.assertEqual(canva["text"], "🎨 Canva")
                # Buttons on previously sent photo catalogs still open the group.
                fallback.callback({"id": "select", "from": {"id": 101},
                                   "message": {"chat": {"id": 101}, "message_id": 9, "photo": [{}]},
                                   "data": "sl:b:0:0:canva"})
                listing = fallback_api.sent("sendMessage")[-1]
                self.assertIn("Canva", listing["text"])
                product = listing["reply_markup"]["inline_keyboard"][0][0]
                self.assertIn("📦 3", product["text"])
                self.assertNotIn("icon_custom_emoji_id", product)
                self.assertFalse(fallback_api.sent("editMessageText"))
            finally:
                store.close()

    def test_catalog_displays_78_brand_buttons_in_one_message(self):
        brands = [(key, label) for key, label in BRANDS.items() if product_brand(label) == key][:78]
        self.catalog.save([SupplierProduct(key, label, "account", "50000", "VND", 3, "") for key, label in brands])
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ShopStore(Path(directory.name) / "shop.sqlite3")
        self.addCleanup(store.close)
        api = FakeTelegram()
        sync = CatalogSync(self.catalog, Mock(), "mock", 0)
        icons = dict.fromkeys((key for key, _ in brands), "5368324170671202286")
        bot = ShopBot(api, store, Settings("", frozenset(), "Tiệm", None, "", True), "ExampleBot",
                      sync, brand_icons=icons)

        bot.source_catalog(101)

        message, = api.sent("sendMessage")
        rows = message["reply_markup"]["inline_keyboard"]
        self.assertEqual(sum(button["callback_data"].startswith("b:") for row in rows for button in row), 78)
        self.assertNotIn("Trang", str(rows))

        with patch("app.bot.handlers.CATALOG_BUTTON_LIMIT", 60):  # more folders than one message can hold
            bot.source_catalog(101)
        first = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        turn = next(row for row in first if "Trang 1/2" in str(row))
        bot.callback({"id": "turn", "from": {"id": 101}, "message": {"chat": {"id": 101}, "message_id": 9},
                      "data": turn[-1]["callback_data"]})
        self.assertEqual(turn[-1]["callback_data"], "source:1")

    def test_a_product_of_a_brand_with_a_logo_leaves_the_other_folder(self):
        for name, brand in {
            "🚀 Google Flow Ultra – 45.000 Credits": "gemini", "[Slot] Ultra 20x | 5K Credit": "gemini",
            "PRE - SLOT ULTRA X20 0 CREDIT 30D": "gemini", "Doulingo Super 12 Tháng": "duolingo",
            "Eleven Reader Ultra Plan 12M": "elevenlabs", "BM3 - FULL 3 TK - LIMIT 50$": "facebook",
            "3. CLONE REG NEW - VER MAIL": "facebook", "Ngoại Cổ - 1000XX - On2Fa": "facebook",
            "Instagram Clone On 2FA": "instagram", "Amazon prime Vedio 6m": "prime_video", "VTV Prime 1 tháng": "vtv_prime",
            "HBO MAX STANDARD PRIVATE": "hbo_max", "Raiway Hobby 12 Tháng": "railway", "iLovePdf Premium 1 Năm": "ilovepdf",
            "Tài Khoản Onlyfan 100$": "onlyfans", "Proxy VietNam Xoay IPV6": "other", "Gmail ngoại cổ": "gmail",
            "SLOT ULTRA + ANTIGRAVITY X20": "antigravity", "Twitter Ngoại Cổ - Very Hotmail": "outlook",
            "CLONE NGOẠI - VER HOTMAIL": "facebook",
        }.items():
            with self.subTest(name):
                self.assertEqual(product_brand(name), brand)
        self.assertEqual(set(load_icon_ids("emoji_ids")), set(BRANDS))
        self.assertEqual(set(BRAND_MARKERS), set(BRANDS))

    def test_brand_markers_are_emoji(self):
        # A product card wraps the marker in <tg-emoji>: Telegram refuses the card when it is not an emoji (✦, ◈, ◉).
        for key, marker in BRAND_MARKERS.items():
            with self.subTest(key):
                self.assertTrue(ord(marker[0]) >= 0x1F000 or "\ufe0f" in marker or marker in "⚡❓✅✨", marker)

    def test_refresh_without_a_key_shows_the_saved_catalog(self):
        with patch("app.services.supplier.time", return_value=10):  # synced long ago, by the server
            self.catalog.save(parse_products(response()))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ShopStore(Path(directory.name) / "shop.sqlite3")
        self.addCleanup(store.close)
        api = FakeTelegram()
        executor = Mock()
        bot = ShopBot(api, store, Settings("", frozenset(), "Tiệm", None, "", True), "ExampleBot",
                      CatalogSync(self.catalog, executor, "", 0))
        bot.source_catalog(101)
        rows = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        refresh, = rows[-2]
        self.assertIn("Cập nhật sản phẩm", refresh["text"])
        self.assertEqual(refresh["callback_data"], "sourcerefresh:0")
        bot.callback({"id": "main", "from": {"id": 101}, "data": refresh["callback_data"],
                      "message": {"chat": {"id": 101}, "message_id": 9}})
        self.assertEqual(api.sent("answerCallbackQuery")[-1]["text"], "Đang cập nhật sản phẩm…")
        self.assertEqual(api.sent("editMessageText")[-1]["reply_markup"]["inline_keyboard"], rows)

        bot.callback({"id": "list", "from": {"id": 101}, "data": "rs:b:0:0:canva",
                      "message": {"chat": {"id": 101}, "message_id": 9}})
        executor.submit.assert_not_called()
        self.assertNotIn("Chưa cập nhật được", api.sent("editMessageText")[-1]["text"])

    def test_refresh_product_list_shares_sync_and_edits_each_requested_message(self):
        with patch("app.services.supplier.time", return_value=10):
            self.catalog.save(parse_products(response()))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ShopStore(Path(directory.name) / "shop.sqlite3")
        self.addCleanup(store.close)
        api = FakeTelegram()
        pending = Future()
        executor = Mock()
        executor.submit.return_value = pending
        sync = CatalogSync(self.catalog, executor, "mock", 0)
        bot = ShopBot(api, store, Settings("", frozenset(), "Tiệm", None, "", True), "ExampleBot", sync)
        bot.source_listing(101, "b", "canva")
        refresh, = api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][-1]
        self.assertIn("Cập nhật sản phẩm", refresh["text"])
        self.assertEqual(refresh["callback_data"], "rs:b:0:0:canva")

        for chat, message_id in ((101, 9), (102, 10), (101, 9)):
            bot.callback({"id": "refresh", "from": {"id": chat}, "data": refresh["callback_data"],
                          "message": {"chat": {"id": chat}, "message_id": message_id}})
        executor.submit.assert_called_once_with(fetch_products, "mock")
        self.assertFalse(api.sent("editMessageText"))

        pending.set_result(parse_products(response(available=7)))
        bot.process_catalog_sync()

        edits = api.sent("editMessageText")
        self.assertEqual([(edit["chat_id"], edit["message_id"]) for edit in edits], [(101, 9), (102, 10)])
        for edit in edits:
            rows = edit["reply_markup"]["inline_keyboard"]
            self.assertIn("📦 7", rows[0][0]["text"])
            self.assertEqual(rows[-1], [refresh])
        self.assertFalse(bot.catalog_refreshes)
        self.assertEqual(len(api.sent("sendMessage")), 1)

    def test_a_long_product_list_turns_pages_inside_one_message(self):
        payload = response()
        payload["products"] = [response(f"item-{index}")["products"][0] for index in range(210)]
        other = response("gemini")["products"][0]
        other["name"] = "Gemini Pro"
        payload["products"].append(other)
        self.catalog.save(parse_products(payload))
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = ShopStore(Path(directory.name) / "shop.sqlite3")
        self.addCleanup(store.close)
        api = FakeTelegram()
        bot = ShopBot(api, store, Settings("", frozenset({100}), "Tiệm", None, "", True), "ExampleBot",
                      CatalogSync(self.catalog, Mock(), "mock", 0))

        def click(action):
            bot.callback({"id": "tap", "from": {"id": 101}, "message": {"chat": {"id": 101}, "message_id": 9}, "data": action})
            return api.sent("editMessageText")[-1]

        bot.catalog_groups(101)
        rows = api.sent("sendMessage")[0]["reply_markup"]["inline_keyboard"]
        group = next(button for row in rows for button in row if button["callback_data"] == "b:canva")
        self.assertEqual(group["text"], "🎨 Canva")
        self.assertFalse(any(button["callback_data"].startswith("si:") for row in rows for button in row))
        page, seen = click(group["callback_data"]), []
        for number in range(1, 12):
            self.assertIn("210 sản phẩm", page["text"])
            rows = page["reply_markup"]["inline_keyboard"]
            items = [row[0]["callback_data"] for row in rows if row[0]["callback_data"].startswith("si:")]
            self.assertLessEqual(len(items), CATALOG_PAGE)
            self.assertLessEqual(sum(map(len, rows)), CATALOG_BUTTON_LIMIT)
            seen += items
            turn = {button["text"]: button["callback_data"] for button in next(row for row in rows if "Trang" in str(row))}
            self.assertIn(f"Trang {number}/11", turn)
            self.assertEqual(("‹ Trước" in turn, "Sau ›" in turn), (number > 1, number < 11))
            if number < 11:
                page = click(turn["Sau ›"])
        self.assertEqual(len(set(seen)), 210)
        self.assertEqual(len(api.sent("sendMessage")), 1)  # every page edited the same message

        detail = click(seen[25])["reply_markup"]["inline_keyboard"][-1][0]  # a product of page 2 goes back to page 2
        self.assertEqual(detail["callback_data"], "sl:b:1:0:canva")
        self.assertIn("Trang 2/11", str(click(detail["callback_data"])["reply_markup"]))
        self.assertIn("Trang 11/11", str(click("sl:b:500:0:canva")["reply_markup"]))  # that page is gone: the last one

    def test_accented_search_stock_filter_and_detail_back_button(self):
        payload = response()
        payload["products"][0]["description"] = "<Nội dung> " + "a" * 250 + " Hết mô tả."
        payload["products"].extend(response("item-2", 0)["products"])
        self.catalog.save(parse_products(payload))
        with TemporaryDirectory() as directory:
            store = ShopStore(Path(directory) / "shop.sqlite3")
            try:
                api = FakeTelegram()
                sync = CatalogSync(self.catalog, Mock(), "mock", 0)
                bot = ShopBot(api, store, Settings("", frozenset({100}), "Tiệm", None, "", True), "ExampleBot", sync)
                bot.update({"message": {"chat": {"id": 101, "type": "private"}, "text": "/search tài khoản Canva"}})
                listing = api.sent("sendMessage")[-1]
                self.assertIn("1 sản phẩm còn hàng", listing["text"])
                self.assertNotIn(source_ref("item-2"), str(listing["reply_markup"]))
                self.assertNotIn("Hiện tất cả", str(listing["reply_markup"]))

                def click(action):
                    bot.callback({"id": "tap", "from": {"id": 101}, "message": {"chat": {"id": 101}, "message_id": 9},
                                  "data": action})
                    return api.sent("editMessageText")[-1]

                filtered = click("sl:q:0:1:tai khoan canva")
                self.assertIn("1 sản phẩm còn hàng", filtered["text"])
                stale = click(f"si:{source_ref('item-2')}:sl:q:0:0:tai khoan canva")
                self.assertIn("không còn hàng", stale["text"])
                details = filtered["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                product = click(details)
                self.assertIn("Tồn kho nguồn: 3", product["text"])
                self.assertIn("&lt;Nội dung&gt;", product["text"])
                self.assertIn("Hết mô tả.</blockquote>", product["text"])
                rows = product["reply_markup"]["inline_keyboard"]
                self.assertEqual(rows[-1][0]["callback_data"], "sl:q:0:0:tai khoan canva")
            finally:
                store.close()
