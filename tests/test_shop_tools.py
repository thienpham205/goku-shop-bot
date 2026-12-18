import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError

from app.bot.handlers import TelegramError
from app.config import Settings
from app.main import catalog_path
from app.services.market import Market
from app.services.shop import ShopStore
from app.services.supplier import (
    MARKET_PREFIX, OWN_PREFIX, CatalogError, Fulfillment, SupplierCatalog, SupplierProduct, fetch_balance, source_ref,
)
from tests import test_wallet


class ReplyingTelegram:
    """Answers like Telegram does, so message ids and uploaded photo ids can be followed."""

    def __init__(self, refuse=()):
        self.calls = []
        self.refuse = set(refuse)

    def call(self, method, **params):
        self.calls.append((method, params))
        if method.startswith("send") and params.get("chat_id") in self.refuse:
            raise TelegramError(403, "Forbidden: bot was blocked by the user")
        return {"message_id": len(self.calls), "photo": [{"file_id": "small"}, {"file_id": "uploaded-photo"}]}

    def sent(self, method):
        return [params for name, params in self.calls if name == method]


class ShopToolsTests(TestCase):
    setUp = test_wallet.WalletTests.setUp
    message = test_wallet.WalletTests.message
    click = test_wallet.WalletTests.click

    def paid_order(self, buyer=200):
        order = self.orders.create(buyer, self.product, supplier_balance=1_000_000)
        self.orders.record_transfer(order["code"], (f"paid-{order['code']}", 40_000, order["created"]))
        return order

    def delivered_order(self):
        order = self.paid_order()
        self.orders.finish(self.orders.next_job(), Fulfillment("fulfilled", "user:pass", "PROVIDER1"))
        return order

    def test_cancelled_orders_refund_paid_money_and_expire_unpaid_ones(self):
        unpaid = self.orders.create(202, self.product, supplier_balance=1_000_000)
        paid = self.paid_order()
        busy = self.orders.create(201, self.product, supplier_balance=1_000_000)
        self.orders.db.execute("UPDATE bank_orders SET state='sending' WHERE code=?", (busy["code"],))
        self.assertTrue(self.orders.request_cancel(unpaid["code"]))
        self.assertTrue(self.orders.request_cancel(paid["code"]))
        self.assertFalse(self.orders.request_cancel(busy["code"]))  # a supplier purchase may be under way
        self.bot.process_bank_work()
        self.assertEqual(self.orders.get(unpaid["code"], 202)["state"], "expired")
        self.assertEqual(self.orders.get(paid["code"], 200)["state"], "refunded")
        self.assertEqual(self.orders.get(busy["code"], 201)["state"], "sending")
        self.assertEqual(self.orders.balance(200), 40_000)
        self.assertEqual(self.orders.apply_cancellations(), 0)  # nothing is refunded twice
        self.assertEqual(self.orders.balance(200), 40_000)
        self.assertIn("Đã hoàn ví", self.api.sent("sendMessage")[-1]["text"])

    def fund(self, amount, buyer=200):
        deposit = self.orders.create_topup(buyer, amount)
        self.orders.record_topup(deposit["code"], (f"fund-{deposit['code']}", amount, deposit["created"]))

    def test_shop_price_is_charged_while_the_source_price_stays_the_cost(self):
        self.orders.save_offer(self.product.product_id, 40_000, None, sale_price=55_000)
        reference = source_ref(self.product.product_id)
        self.bot.source_listing(200, "t", "all")
        self.assertIn("Gói GPT | 55k", str(self.api.calls[-1]))
        self.bot.source_detail(200, reference, message_id=12)
        self.assertIn("55.000", self.api.sent("editMessageText")[-1]["text"])
        self.fund(60_000)
        self.click(f"wp:{reference}:40000:12", message_id=13)  # the source price no longer buys it
        self.assertEqual(self.orders.balance(200), 60_000)
        self.click(f"wp:{reference}:55000:12", message_id=13)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"]), (55_000, 40_000))
        self.assertEqual(self.orders.balance(200), 5_000)
        self.orders.save_offer(self.product.product_id, 40_000, None)  # back to the source price
        self.assertEqual(self.orders.price(self.product), 40_000)

    def test_own_stock_sells_through_the_wallet_and_delivers_from_inventory(self):
        self.store.upsert_product("netflix", "Netflix 1 tháng", 30_000)
        self.store.add_stock("netflix", ["acc1|pw1", "acc2|pw2"])
        self.store.set_details("netflix", "Canva", "Dùng riêng 1 thiết bị", "Đăng nhập <b>web</b> rồi đổi mật khẩu")
        own = OWN_PREFIX + "netflix"
        _, stock = self.bot.source_stock()
        self.assertIn((own, 2), [(product.product_id, count) for product, count in stock])
        product = next(product for product, _ in stock if product.product_id == own)
        # The chosen category wins over the brand guessed from the name.
        self.assertEqual((self.bot.item_brands(product), product.description), (("canva",), "Dùng riêng 1 thiết bị"))
        self.fund(70_000)
        reference = source_ref(own)
        self.click(f"wp:{reference}:30000:12", message_id=13)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"], order["state"]), (30_000, 0, "paid"))
        # A paid order holds its account before delivery, so it cannot be sold twice.
        self.assertIn((own, 1), [(product.product_id, count) for product, count in self.bot.source_stock()[1]])
        self.bot.process_bank_work()
        delivered = self.orders.get(order["code"], 200)
        self.assertEqual((delivered["state"], delivered["delivery"]), ("fulfilled", "acc1|pw1"))
        self.assertEqual(self.store.product("netflix")["stock"], 1)
        self.bot.process_bank_work()  # the buyer hears about the delivery on the next pass
        guide = [m for m in self.api.sent("sendMessage") if "Hướng dẫn sử dụng" in m["text"]]
        self.assertEqual([(m["chat_id"], m["text"].split("\n")[1]) for m in guide],
                         [(200, "Đăng nhập &lt;b&gt;web&lt;/b&gt; rồi đổi mật khẩu")])
        self.assertFalse([m for m in self.api.sent("sendMessage") if "Hết hàng" in m["text"]])
        self.click(f"wp:{reference}:30000:14", message_id=15)
        second = self.orders.history(200)[0]
        self.store.db.execute("INSERT INTO orders (id, buyer, sku, name, price, created, item_id) "
                              "VALUES ('sold-elsewhere', 1, 'netflix', 'x', 1, 0, 2)")
        self.store.db.commit()
        self.bot.process_bank_work()  # the last account went elsewhere: the buyer is refunded
        self.assertEqual(self.orders.get(second["code"], 200)["state"], "refunded")
        self.assertEqual(self.orders.balance(200), 40_000)
        self.store.db.execute("DELETE FROM orders WHERE id='sold-elsewhere'")
        self.store.db.commit()
        self.click(f"wp:{reference}:30000:16", message_id=17)
        self.bot.process_bank_work()
        alert = [m for m in self.api.sent("sendMessage") if "Hết hàng" in m["text"]]
        self.assertEqual([m["chat_id"] for m in alert], [100])  # the admin hears the stock ran out

    def test_market_resale_delivers_from_the_seller_and_moves_market_money(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix 1 tháng", 50_000)
        seller.set_details("nf", "Netflix", "Dùng riêng", "")
        seller.add_stock("nf", ["a1|p", "a2|p"])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        listing = market.listings()[0]
        market.resell(listing["id"], "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(listing["id"])
        self.orders.save_offer(product_id, 30_000, None, sale_price=40_000)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me")
        _, stock = self.bot.source_stock()
        product, count = next(entry for entry in stock if entry[0].product_id == product_id)
        self.assertEqual((count, product.description, self.bot.item_brands(product)), (2, "Dùng riêng", ("netflix",)))
        self.orders.save_offer(product_id, 30_000, None, sale_price=34_000)  # under the seller's minimum
        self.assertNotIn(product_id, [entry[0].product_id for entry in self.bot.source_stock()[1]])
        self.orders.save_offer(product_id, 30_000, None, sale_price=40_000)
        reference = source_ref(product_id)
        self.fund(100_000)
        self.click(f"wp:{reference}:40000:12", message_id=13)
        self.assertIn("tạm dừng nhận thanh toán", self.api.sent("sendMessage")[-1]["text"])  # the market wallet is empty
        self.assertEqual(self.orders.balance(200), 100_000)
        # Opting into private Canboso must not bypass the market for another seller's stock.
        self.bot.settings = replace(self.bot.settings, canboso_direct=True)
        self.click(f"wp:{reference}:40000:12", message_id=13)
        self.assertFalse(self.orders.history(200))
        market.adjust("me", 50_000, "Nạp tiền mặt")
        self.click(f"wp:{reference}:40000:12", message_id=13)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"]), (40_000, 30_000))
        self.bot.process_bank_work()
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "a1|p")
        self.assertEqual((market.balance("me"), market.balance("seller"), seller.product("nf")["stock"]), (20_000, 30_000, 1))
        job = {"code": order["code"], "quantity": 1, "product_id": product_id}
        self.assertEqual(market.deliver("me", job), "a1|p")  # a repeated delivery hands over the same account, once
        self.assertEqual(market.balance("me"), 20_000)
        market.adjust("me", 30_000, "Nạp thêm")
        self.click(f"wp:{reference}:40000:14", message_id=15)
        second = self.orders.history(200)[0]
        seller.db.execute("INSERT INTO orders (id, buyer, sku, name, price, created, item_id) VALUES ('x', 1, 'nf', 'x', 1, 0, 2)")
        seller.db.commit()
        self.bot.process_bank_work()  # the seller sold its last account elsewhere: everyone gets their money back
        self.assertEqual(self.orders.get(second["code"], 200)["state"], "refunded")
        self.assertEqual((market.balance("me"), market.balance("seller"), self.orders.balance(200)), (50_000, 30_000, 60_000))
        with self.assertRaises(ValueError):
            market.adjust("seller", -40_000, "Rút quá số dư")

    def test_admin_source_goods_are_market_goods_bought_with_the_admin_key(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        source = [SupplierProduct("src1", "ChatGPT Plus 1 tháng", "account", "40000", "VND", 5, "Dùng riêng"),
                  SupplierProduct("usd1", "Gói USD", "account", "3", "USD", 5, "")]
        self.assertIsNone(market.sync_source())  # no key saved yet
        market.configure_source("admin-key", "admin")
        with patch("app.services.market.fetch_products", return_value=source) as fetch:
            self.assertEqual(market.sync_source(), 2)
        fetch.assert_called_once_with("admin-key")
        listing = market.listings()[0]
        self.assertEqual((len(market.listings()), listing["seller"], listing["price"], listing["min_price"], market.stock(listing)),
                         (1, "admin", 40_000, 40_000, 5))  # the USD product cannot be quoted in VND
        market.resell(listing["id"], "me", "ExampleBot")
        product_id, reference = MARKET_PREFIX + str(listing["id"]), source_ref(MARKET_PREFIX + str(listing["id"]))
        self.bot.market, self.bot.sync = market, SimpleNamespace(catalog=market.source)  # the bot reads the shared catalog
        self.bot.settings = replace(self.bot.settings, market_account="me")
        self.assertEqual(self.bot.catalog_source(), ("admin-key", 0))
        listed = lambda: {product.product_id: count for product, count in self.bot.source_stock()[1]}
        self.orders.save_offer(product_id, 40_000, None, sale_price=39_000)  # under the source price
        self.assertEqual(listed(), {})
        self.orders.save_offer(product_id, 40_000, None, sale_price=50_000)
        self.assertEqual(listed(), {product_id: 5})  # the source itself is not listed beside the market
        market.configure_source("", "admin")
        self.assertEqual(listed(), {})  # without the admin's key the bot cannot buy at the source
        market.configure_source("admin-key", "admin")

        # An empty seller wallet must never prompt a buyer to fund their own wallet.
        for action in ("wc", "qp", "wp"):
            self.click(f"{action}:{reference}:50000:12", message_id=13)
            notice = self.api.sent("sendMessage")[-1]
            self.assertIn("không cần nạp thêm", notice["text"])
            self.assertNotIn("40.000", notice["text"])
            self.assertNotIn("reply_markup", notice)
        self.assertFalse(self.orders.history(200))
        self.click(f"wc:{reference}:50000:12", buyer=100, message_id=13)
        self.assertIn("thiếu 40.000 ₫", self.api.sent("sendMessage")[-1]["text"])
        self.fund(100_000)
        market.adjust("me", 39_999, "Nạp tiền mặt")
        self.click(f"wp:{reference}:50000:12", message_id=13)
        self.assertIn("tạm dừng nhận thanh toán", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(200), 100_000)
        self.assertFalse(self.orders.history(200))
        market.adjust("me", 1, "Đủ giá vốn")
        self.click(f"wp:{reference}:50000:12", message_id=13)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"]), (50_000, 40_000))
        self.assertEqual(self.orders.balance(200), 50_000)
        market.adjust("me", 60_000, "Nạp thêm")
        bought = []

        def buy(key, job, test):
            bought.append((key, job["product_id"]))
            return Fulfillment("fulfilled", "acc|pw", "SRC-1")

        with patch("app.bot.handlers.fulfill_order", side_effect=buy):
            self.bot.process_bank_work()
            self.bot.process_bank_work()
        self.assertEqual(bought, [("admin-key", "src1")])  # bought at the source with the admin's key
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "acc|pw")
        self.assertEqual((market.balance("me"), market.balance("admin")), (60_000, 40_000))
        job = {"code": order["code"], "product_id": product_id, "cost": 40_000, "quantity": 1}
        market.settle_source("me", job, Fulfillment("fulfilled", "acc|pw", "SRC-1"))
        self.assertEqual((market.balance("me"), market.balance("admin")), (60_000, 40_000))  # charged once
        market.settle_source("me", job, Fulfillment("rejected", provider_code="SRC-1"))
        market.settle_source("me", job, Fulfillment("rejected", provider_code="SRC-1"))
        self.assertEqual((market.balance("me"), market.balance("admin")), (100_000, 0))  # the source cancelled: paid back once
        self.assertEqual(market.trades("me")[0]["state"], "failed")

        source[0] = replace(source[0], amount="55000")
        with patch("app.services.market.fetch_products", return_value=source):
            market.sync_source()
        self.assertIn("Giá chợ: 40.000 → 55.000", market.changes("me")[0]["note"])
        self.assertEqual(listed(), {})  # 50.000 is now under the source price

    def direct_shop(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        market.configure_source("admin-key", "admin")
        with patch("app.services.market.fetch_products", return_value=[self.product]):
            market.sync_source()
        listing = market.listings()[0]
        market.resell(listing["id"], "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(listing["id"])
        self.orders.save_offer(product_id, 40_000, None, sale_price=50_000)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me", canboso_direct=True,
                                    test=False, supplier_key="private-key")
        self.bot.sync.checkout_snapshot = self.bot.sync.catalog.load
        return source_ref(product_id)

    def test_private_source_requires_key_and_isolated_catalog(self):
        values = {"BOT_TOKEN": "1:test"}
        with patch("app.config.read_config", return_value=values):
            self.assertFalse(Settings.load().canboso_direct)
            values["CANBOSO_DIRECT"] = "1"
            with self.assertRaises(ValueError):
                Settings.load()
            values["CANBOSO_API_KEY"] = "private-key"
            self.assertTrue(Settings.load().canboso_direct)
        shared = catalog_path("private-key", False, "market.sqlite3", "me")
        private = catalog_path("private-key", True, "market.sqlite3", "me")
        self.assertNotEqual(shared, private)
        self.assertNotEqual(private, catalog_path("other", True))
        self.assertNotIn("private-key", str(private))

    @patch("app.bot.handlers.fetch_balance", return_value=40_000)
    def test_direct_wallet_uses_only_private_key_and_delivers_once(self, balance):
        ref = self.direct_shop()
        self.fund(100_000)
        market = self.bot.market
        market.configure_source("", "admin")
        self.assertEqual(self.bot.catalog_source(), ("private-key", 900))
        self.click(f"wc:{ref}:50000:12", message_id=13)
        self.click(f"wp:{ref}:50000:12", message_id=13)
        self.click(f"wp:{ref}:50000:12", message_id=13)
        balance.assert_called_once_with("private-key")
        order, = self.orders.history(200)
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertNotIn("private-key", self.orders.get(order["code"], 200)["purchase_data"])
        with patch("app.services.supplier.fetch_products", return_value=[self.product]), \
                patch("app.services.supplier.build_opener") as opener:
            send = opener.return_value.open
            send.return_value.__enter__.return_value.read.return_value = json.dumps({
                "success": True, "order": {"status": "completed", "orderCode": "SRC1"},
                "delivery": {"accounts": [{"user": "example"}]}})
            self.bot.process_bank_work()
            self.bot.process_bank_work()
            send.assert_called_once()
            self.assertEqual(json.loads(send.call_args.args[0].data),
                             {"key": "private-key", "product_id": "gpt1", "quantity": 1})
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "fulfilled")
        self.assertFalse(market.trades("me"))
        self.assertEqual((market.balance("me"), market.balance("admin")), (0, 0))

    @patch("app.bot.handlers.fetch_balance", return_value=40_000)
    def test_direct_qr_reserves_only_its_wallet_and_keeps_route_after_restart(self, balance):
        ref = self.direct_shop()
        product = self.bot.source_stock()[1][0][0]
        self.assertIsNotNone(self.orders.create(201, product, supplier_balance=40_000))  # existing market QR
        with patch.object(self.bot, "send_bank_qr") as qr:
            self.click(f"qp:{ref}:50000:12", message_id=13)
            self.click(f"qp:{ref}:50000:12", message_id=13)
            self.assertEqual(qr.call_count, 2)
            self.click(f"qp:{ref}:50000:14", buyer=202, message_id=15)
            self.assertFalse(self.orders.history(202))
            self.assertEqual(qr.call_count, 2)
        order, = self.orders.history(200)
        self.orders.record_transfer(order["code"], ("tx1", 50_000, order["created"]))
        self.bot.settings = replace(self.bot.settings, canboso_direct=False)
        with patch("app.bot.handlers.fulfill_order", return_value=Fulfillment("fulfilled", "example")) as buy:
            self.bot.process_bank_work()
            self.bot.process_bank_work()
            self.assertEqual(buy.call_args.args[0], "private-key")
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "fulfilled")
        self.assertFalse(self.bot.market.trades("me"))

    def test_direct_checkout_fails_closed_when_balance_unknown_or_key_changes(self):
        ref = self.direct_shop()
        self.fund(50_000)
        with patch("app.bot.handlers.fetch_balance", side_effect=CatalogError("offline")) as balance:
            for method in ("wp", "qp"):
                self.click(f"{method}:{ref}:50000:12", message_id=13)
                self.assertIn("Chưa kiểm tra được số dư", self.api.sent("sendMessage")[-1]["text"])
            balance.assert_called_once()
        self.assertFalse(self.orders.history(200))
        self.assertEqual(self.orders.balance(200), 50_000)
        self.bot.balance_retry_after = 0
        with patch("app.bot.handlers.fetch_balance", return_value=40_000):
            self.click(f"wp:{ref}:50000:12", message_id=13)
        self.bot.settings = replace(self.bot.settings, supplier_key="changed")
        with patch("app.bot.handlers.fulfill_order") as buy:
            self.bot.process_bank_work()
            buy.assert_not_called()
        self.assertEqual(self.orders.history(200)[0]["state"], "review")
        self.assertFalse(self.bot.market.trades("me"))

    @patch("app.services.supplier.build_opener")
    def test_balance_retry_only_on_transient_error(self, opener):
        request = opener.return_value.open
        response = request.return_value
        response.__enter__.return_value.read.return_value = b'{"success":true,"currency":"VND","balance":618600}'
        request.side_effect = [TimeoutError(), response]
        self.assertEqual(fetch_balance("test"), 618600)
        self.assertEqual(request.call_count, 2)
        request.reset_mock()
        request.side_effect = HTTPError("url", 429, "limit", {"Retry-After": "90"}, None)
        with self.assertRaises(CatalogError) as caught:
            fetch_balance("test")
        self.assertEqual(caught.exception.retry_after, 90)
        self.assertEqual(request.call_count, 1)

    def test_legacy_paid_order_keeps_market_route_after_enabling_direct(self):
        self.direct_shop()
        market = self.bot.market
        market.adjust("me", 40_000, "seed")
        product = self.bot.source_stock()[1][0][0]
        order = self.orders.create(200, product, supplier_balance=40_000)
        self.orders.record_transfer(order["code"], ("tx-old", 50_000, order["created"]))
        with patch("app.bot.handlers.fulfill_order", return_value=Fulfillment("fulfilled", "example")) as buy:
            self.bot.process_bank_work()
            self.bot.process_bank_work()
            self.assertEqual(buy.call_args.args[0], "admin-key")
        self.assertEqual((market.balance("me"), market.balance("admin")), (0, 40_000))

    def test_market_keeps_part_of_a_sale_for_the_warranty_period(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix 1 tháng", 50_000)
        seller.add_stock("nf", ["a1|p", "a2|p", "a3|p"])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        listing = market.listings()[0]
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 32_000, 35_000)
        market.resell(listing["id"], "me", "ExampleBot")
        self.assertEqual([row["note"] for row in market.changes("me")], ["Giá chợ: 30.000 → 32.000"])
        market.configure_holds(50, 7)
        market.adjust("me", 100_000, "seed")
        job = {"product_id": MARKET_PREFIX + str(listing["id"]), "quantity": 1}
        market.deliver("me", job | {"code": "TMS1"})
        self.assertEqual((market.balance("seller"), market.held("seller")), (16_000, 16_000))
        self.assertEqual(market.release(due_only=True), 0)  # not yet due
        self.assertEqual(market.refund_hold("me", "TMS1"), 16_000)  # a warranty refund takes it back for the reseller
        self.assertEqual(market.refund_hold("me", "TMS1"), 0)
        self.assertEqual(market.balance("me"), 100_000 - 32_000 + 16_000)
        market.deliver("me", job | {"code": "TMS2"})
        self.assertEqual(market.release(seller="seller"), 1)  # the operator releases it early
        self.assertEqual((market.balance("seller"), market.held("seller")), (48_000, 0))
        market.trust("seller", True)
        market.deliver("me", job | {"code": "TMS3"})
        self.assertEqual((market.balance("seller"), market.held("seller")), (80_000, 0))  # trusted: paid in full
        self.assertEqual([(row["code"], row["hold_state"]) for row in market.trades("seller")],
                         [("TMS3", None), ("TMS2", "released"), ("TMS1", "refunded")])
        self.assertEqual([(row["name"], row["sold"]) for row in market.ranking()], [("Netflix 1 tháng", 3)])

    def test_market_deposits_wait_for_the_operator(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        txid = "0x" + "ab" * 32
        with self.assertRaises(ValueError):  # nowhere to send USDT yet
            market.request_deposit("me", "bep20", txid, 10_000_000)
        market.configure_deposits("0x" + "12" * 20, "", 25_000)
        with self.assertRaises(ValueError):
            market.request_deposit("me", "binance_pay", "12345678", 10_000_000)
        first = market.request_deposit("me", "bep20", txid, 10_000_000)
        with self.assertRaises(ValueError):  # one transfer, one deposit
            market.request_deposit("other", "bep20", txid, 10_000_000)
        self.assertEqual(market.balance("me"), 0)
        market.settle_deposit(first, False, "Sai số tiền")
        second = market.request_deposit("me", "bep20", txid, 4_500_000)  # a rejected TxID can be sent again
        market.settle_deposit(second, True)
        with self.assertRaises(ValueError):
            market.settle_deposit(second, True)
        self.assertEqual(market.balance("me"), 112_500)
        self.assertEqual([(row["state"], row["amount"]) for row in market.deposits("me")], [("approved", 112_500), ("rejected", 250_000)])

    def test_market_withdrawals_hold_the_money_until_the_operator_pays(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        address = "0x" + "34" * 20
        with self.assertRaises(ValueError):  # no rate yet
            market.request_withdrawal("me", "bep20", address, 1_000_000)
        market.configure_deposits("", "", 25_000)
        market.adjust("me", 100_000, "seed")
        with self.assertRaises(ValueError):  # 125 000 ₫ is more than the wallet holds
            market.request_withdrawal("me", "bep20", address, 5_000_000)
        first = market.request_withdrawal("me", "bep20", address, 2_000_000)
        second = market.request_withdrawal("me", "binance_pay", "12345678", 2_000_000)
        self.assertEqual(market.balance("me"), 0)  # pending withdrawals cannot be spent or withdrawn twice
        with self.assertRaises(ValueError):
            market.request_withdrawal("me", "bep20", address, 1_000_000)
        market.settle_withdrawal(first, True, "0x" + "cd" * 32)
        market.settle_withdrawal(second, False, "Sai ID")
        with self.assertRaises(ValueError):
            market.settle_withdrawal(second, True)
        self.assertEqual(market.balance("me"), 50_000)
        self.assertEqual([(row["state"], row["amount"]) for row in market.withdrawals("me")],
                         [("rejected", 50_000), ("paid", 50_000)])
        market.configure_binance("key", "secret")
        self.assertEqual(market.binance_keys(), ("key", "secret"))
        self.assertNotIn("secret", str(market.deposit_settings()))

    def test_warranty_can_refund_the_order_once_or_replace_the_account(self):
        order = self.delivered_order()
        self.bot.process_bank_work()  # the delivery notice
        code = self.store.create_warranty(order["code"], 200, "Không đăng nhập được")
        self.assertEqual(self.orders.refund_warranty(code, "Shop hoàn tiền"), 40_000)
        self.assertEqual(self.orders.balance(200), 40_000)
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "refunded")
        self.assertIsNone(self.orders.notice())  # the warranty reply tells the buyer, not a second order notice
        again = self.store.create_warranty(order["code"], 200, "Lại lỗi")
        self.assertIsNone(self.orders.refund_warranty(again, "Hoàn lần hai"))
        self.assertEqual(self.orders.balance(200), 40_000)
        self.assertTrue(self.bot.process_warranty_notices())
        self.assertIn("Shop hoàn tiền", self.api.sent("sendMessage")[-1]["text"])

        self.store.upsert_product("netflix", "Netflix 1 tháng", 30_000)
        self.store.add_stock("netflix", ["acc1|pw1", "acc2|pw2"])
        self.click(f"wp:{source_ref(OWN_PREFIX + 'netflix')}:30000:12", message_id=13)  # paid from the refund
        self.bot.process_bank_work()
        own = self.orders.history(200)[0]
        self.assertEqual(self.orders.get(own["code"], 200)["delivery"], "acc1|pw1")
        first = self.store.create_warranty(own["code"], 200, "Sai mật khẩu")
        self.assertEqual(self.orders.replace_warranty(first, "Đổi tài khoản"), "acc2|pw2")
        self.assertEqual(self.store.product("netflix")["stock"], 0)
        second = self.store.create_warranty(own["code"], 200, "Lại lỗi")
        self.assertIsNone(self.orders.replace_warranty(second, "Hết kho"))  # no spare account left
        self.assertEqual(self.orders.replace_warranty(second, "Tài khoản mới", "acc9|pw9"), "acc9|pw9")
        self.assertIsNone(self.orders.replace_warranty(second, "lần hai", "x"))
        delivery = self.orders.get(own["code"], 200)["delivery"]
        self.assertEqual(delivery.splitlines()[0], "acc1|pw1")
        self.assertIn("acc2|pw2", delivery)
        self.assertIn("acc9|pw9", delivery)
        rows = self.store.db.execute("SELECT code, outcome, reply FROM warranty_requests ORDER BY created, rowid").fetchall()
        self.assertEqual([(row["outcome"], row["reply"]) for row in rows][-2:],
                         [("replaced", "Đổi tài khoản\n\nacc2|pw2"), ("replaced", "Tài khoản mới\n\nacc9|pw9")])
        self.assertTrue(self.store.resolve_warranty(again, "Đã sửa"))
        self.assertEqual(self.store.db.execute("SELECT outcome FROM warranty_requests WHERE code=?", (again,)).fetchone()[0], "fixed")

    def test_slot_products_wait_for_the_shop_and_can_be_cancelled(self):
        self.store.upsert_product("yt", "YouTube slot 1 năm", 50_000)
        self.store.set_kind("yt", "slot")
        slot = next(product for product, _ in self.bot.source_stock()[1] if product.product_id == OWN_PREFIX + "yt")
        self.assertEqual((slot.group, slot.stock_label()), ("slot", "∞"))  # listed with no inventory at all
        self.fund(100_000)
        status, order = self.orders.create_wallet_order(200, slot, 50_000, None, inputs={"customer_email": "a@b.vn"})
        self.assertEqual(status, "created")
        self.bot.process_bank_work()
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "manual")
        self.assertIn("🎟 Đơn slot", self.api.sent("sendMessage")[-1]["text"])
        self.assertIn("a@b.vn", self.api.sent("sendMessage")[-1]["text"])
        self.assertTrue(self.orders.complete_manual(order["code"], "Đã thêm a@b.vn vào gia đình"))
        self.assertFalse(self.orders.complete_manual(order["code"], "lần hai"))
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "Đã thêm a@b.vn vào gia đình")
        _, second = self.orders.create_wallet_order(200, slot, 50_000, None, inputs={"customer_email": "c@d.vn"})
        self.bot.process_bank_work()
        self.assertTrue(self.orders.request_cancel(second["code"]))  # a slot the shop has not done yet can be cancelled
        self.orders.apply_cancellations()
        self.assertEqual(self.orders.balance(200), 50_000)

    def test_ctv_customers_pay_the_ctv_price(self):
        self.store.remember_customer({"id": 200, "first_name": "CTV"})
        self.orders.save_offer(self.product.product_id, 40_000, None, sale_price=55_000, ctv_price=45_000)
        self.assertEqual(self.orders.price(self.product, buyer=200), 55_000)
        self.assertTrue(self.store.set_ctv(200, True))
        self.assertEqual((self.orders.price(self.product, buyer=200), self.orders.price(self.product)), (45_000, 55_000))
        self.fund(100_000)
        self.assertEqual(self.orders.create_wallet_order(200, self.product, 55_000, None, supplier_balance=10**6)[0], "price")
        status, order = self.orders.create_wallet_order(200, self.product, 45_000, None, supplier_balance=10**6)
        self.assertEqual((status, order["amount"]), ("created", 45_000))

    def test_topups_earn_the_running_bonus(self):
        self.store.save_settings({"topup_bonus_percent": 10, "topup_bonus_min": 100_000, "topup_bonus_until": 0})
        self.fund(50_000)
        self.assertEqual(self.orders.balance(200), 50_000)  # under the minimum
        self.fund(200_000)
        self.assertEqual(self.orders.balance(200), 270_000)
        self.store.save_settings({"topup_bonus_until": 1})  # the promotion has ended
        self.fund(200_000)
        self.assertEqual(self.orders.balance(200), 470_000)
        self.click("wallet")
        self.assertIn("Thưởng", self.api.sent("sendMessage")[-1]["text"])

    def test_inviters_earn_once_from_the_first_delivered_order(self):
        for user in (200, 300, 301):
            self.store.remember_customer({"id": user, "first_name": f"K{user}"})
        self.message("/start ref300", buyer=301)
        self.assertFalse(self.orders.refer(301, 200))  # the first inviter keeps the customer
        self.assertFalse(self.orders.refer(300, 300))
        self.store.save_settings({"referral_percent": 10})
        self.assertEqual(self.orders.reward_referrals(10), [])  # nothing bought yet
        order = self.paid_order(buyer=301)
        self.orders.finish(self.orders.next_job(), Fulfillment("fulfilled", "user:pass", "P1"))
        self.bot.process_shop_extras()
        self.assertEqual(self.orders.balance(300), 4_000)
        self.assertEqual(self.api.sent("sendMessage")[-1]["chat_id"], 300)
        self.assertEqual(self.orders.reward_referrals(10), [])  # once per invited customer
        self.click("profile", buyer=300)
        self.assertIn("start=ref300", self.api.sent("editMessageText")[-1]["text"])
        self.assertIn("Đã mời: 1", self.api.sent("editMessageText")[-1]["text"])
        self.assertEqual(self.orders.get(order["code"], 301)["state"], "fulfilled")

    def test_shop_orders_the_brand_folders(self):
        self.store.upsert_product("cv", "Canva Pro", 20_000)
        self.store.add_stock("cv", ["c|1"])
        def folders():
            self.bot.source_catalog(200)
            rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
            return [entry["callback_data"] for row in rows for entry in row if entry["callback_data"].startswith("b:")]
        self.assertEqual(folders(), ["b:canva", "b:other"])  # featured brands first by default
        self.store.save_settings({"brand_order": "other,canva"})
        self.assertEqual(folders(), ["b:other", "b:canva"])

    def test_new_own_stock_is_announced_once(self):
        self.store.upsert_product("nf", "Netflix riêng", 30_000)
        self.store.add_stock("nf", ["a|1"])
        self.store.save_settings({"restock_notice": 1})
        self.bot.process_shop_extras()  # the first look only remembers what is there
        self.assertIsNone(self.store.broadcast_work())
        self.store.upsert_product("cv", "Canva Pro", 20_000)
        self.store.add_stock("cv", ["c|1"])
        self.bot.extras_at = 0
        self.bot.process_shop_extras()
        self.assertIn("• Canva Pro", self.store.broadcast_work()["text"])
        self.assertNotIn("Netflix", self.store.broadcast_work()["text"])
        self.store.finish_broadcast(self.store.broadcast_work()["id"])
        self.bot.extras_at = 0
        self.bot.process_shop_extras()
        self.assertIsNone(self.store.broadcast_work())

    def test_blocked_customers_are_ignored_until_unblocked(self):
        self.store.set_blocked(200, True)
        self.store.set_blocked(100, True)
        self.message("/start")
        self.click("home")
        self.assertEqual(self.api.sent("sendMessage"), [])
        self.assertEqual(len(self.api.sent("answerCallbackQuery")), 1)  # the button still stops spinning
        self.message("/start", buyer=100)  # a shop admin cannot lock themselves out
        self.assertEqual(self.api.sent("sendMessage")[-1]["chat_id"], 100)
        self.store.set_blocked(200, False)
        self.message("/start")
        self.assertEqual(self.api.sent("sendMessage")[-1]["chat_id"], 200)

    def test_warranty_request_reaches_the_admin_and_the_reply_reaches_the_customer(self):
        order = self.delivered_order()
        self.bot.process_bank_work()
        self.assertIn("🛒 Đơn mới", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.api.sent("sendMessage")[-1]["chat_id"], 100)
        self.click("warranty")
        menu = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(menu[0][0]["callback_data"], f"wq:{order['code']}")
        self.click(f"wq:{order['code']}")
        self.assertIn("Mô tả lỗi", self.api.sent("sendMessage")[-1]["text"])
        self.bot.update({"message": {"chat": {"id": 200, "type": "private"}, "caption": "Không đăng nhập được",
                                     "photo": [{"file_id": "thumb"}, {"file_id": "screenshot"}]}})
        request = self.store.db.execute("SELECT * FROM warranty_requests").fetchone()
        self.assertEqual((request["order_code"], request["note"], request["photo"]),
                         (order["code"], "Không đăng nhập được", "screenshot"))
        self.assertIn(request["code"], self.api.sent("sendMessage")[-1]["text"])
        alert = self.api.sent("sendPhoto")[-1]
        self.assertEqual((alert["chat_id"], alert["photo"]), (100, "screenshot"))
        self.click(f"wq:{order['code']}")
        self.assertIn("đang có yêu cầu", self.api.sent("sendMessage")[-1]["text"])
        self.message("chỉ là tin nhắn thường")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM warranty_requests").fetchone()[0], 1)

        self.assertFalse(self.bot.process_warranty_notices())
        self.assertTrue(self.store.resolve_warranty(request["code"], "Tài khoản mới: <b>abc</b>"))
        self.assertFalse(self.store.resolve_warranty(request["code"], "lần hai"))
        self.assertTrue(self.bot.process_warranty_notices())
        reply = self.api.sent("sendMessage")[-1]
        self.assertEqual(reply["chat_id"], 200)
        self.assertIn("Tài khoản mới: &lt;b&gt;abc&lt;/b&gt;", reply["text"])
        self.assertFalse(self.bot.process_warranty_notices())

    def test_broadcast_reaches_each_unblocked_customer_once_and_can_be_unpinned(self):
        api = ReplyingTelegram(refuse={201})
        self.bot.api = api
        for user in (200, 201, 202, 203):
            self.store.remember_customer({"id": user, "first_name": f"Khách {user}"})
        self.store.set_blocked(202, True)
        job = self.store.create_broadcast("Sản phẩm mới", photo=b"\x89PNG fixture", pin=True)
        while self.bot.process_broadcast():
            pass
        photos = api.sent("sendPhoto")
        self.assertEqual([params["chat_id"] for params in photos], [200, 201, 203])
        self.assertEqual(photos[0]["photo"], b"\x89PNG fixture")
        self.assertEqual(photos[-1]["photo"], "uploaded-photo")  # uploaded once, then reused
        self.assertEqual([params["chat_id"] for params in api.sent("pinChatMessage")], [200, 203])
        row = self.store.db.execute("SELECT state, sent, failed, photo FROM broadcasts WHERE id=?", (job,)).fetchone()
        self.assertEqual(tuple(row), ("done", 2, 1, b""))
        self.assertFalse(self.bot.process_broadcast())
        self.assertTrue(self.store.request_unpin(job))
        while self.bot.process_broadcast():
            pass
        self.assertEqual([params["chat_id"] for params in api.sent("unpinChatMessage")], [200, 203])
        self.assertEqual(self.store.db.execute("SELECT state FROM broadcasts").fetchone()[0], "unpinned")
        self.assertFalse(self.store.request_unpin(job))

    def test_broadcast_waits_when_telegram_asks_to_slow_down(self):
        api = ReplyingTelegram()
        self.bot.api = api
        self.store.remember_customer({"id": 200, "first_name": "Khách"})
        self.store.create_broadcast("Xin chào")
        original = api.call
        api.call = lambda method, **params: (_ for _ in ()).throw(TelegramError(429, "Too Many Requests", 30))
        self.assertTrue(self.bot.process_broadcast())
        api.call = original
        self.assertTrue(self.bot.process_broadcast())  # still waiting, nothing sent
        self.assertEqual(api.calls, [])
        self.bot.broadcast_retry_at = 0
        while self.bot.process_broadcast():
            pass
        self.assertEqual(len(api.sent("sendMessage")), 1)

    def test_featured_products_sit_under_the_brands(self):
        self.orders.save_offer(self.product.product_id, 40_000, None, featured=True)
        self.orders.save_offer(self.product.product_id, 40_000, 2)  # editing the limit keeps it featured
        self.assertEqual(self.orders.featured(), [self.product.product_id])
        self.bot.source_catalog(200)
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        reference = source_ref(self.product.product_id)
        brands = next(index for index, row in enumerate(rows) if row[0]["callback_data"].startswith("b:"))
        featured = next(index for index, row in enumerate(rows) if row[0]["callback_data"] == f"si:{reference}:source")
        self.assertLess(brands, featured)
        self.assertEqual(rows[featured][0]["text"], "Gói GPT | 40k | 📦 2")
        self.click(f"si:{reference}:source")
        self.assertIn("Gói GPT", str(self.api.calls[-1]))
        self.orders.save_offer(self.product.product_id, 40_000, 2, featured=False)
        self.assertEqual(self.orders.featured(), [])


class CatalogEventTests(TestCase):
    def test_changes_are_recorded_after_the_first_snapshot(self):
        with TemporaryDirectory() as directory:
            catalog = SupplierCatalog(Path(directory) / "catalog.sqlite3")
            try:
                gpt = SupplierProduct("gpt", "Gói GPT", "account", "40000", "VND", 3, "")
                canva = SupplierProduct("canva", "Canva", "account", "20000", "VND", 1, "")
                unlimited = SupplierProduct("gemini", "Gemini", "account", "30000", "VND", None, "")
                catalog.save([gpt, canva, unlimited])
                self.assertEqual(catalog.events(), [])
                catalog.save([SupplierProduct("gpt", "Gói GPT Plus", "account", "45000", "VND", 0, ""),
                              SupplierProduct("veo", "Veo", "account", "90000", "VND", 5, ""), unlimited])
                kinds = {kind: detail for _, _, kind, _, _, detail, _ in catalog.events()}
                self.assertEqual(set(kinds), {"renamed", "price", "soldout", "added", "removed"})
                self.assertIn("40.000", kinds["price"])
                self.assertEqual(catalog.unseen(), 5)
                catalog.mark_seen()
                self.assertEqual(catalog.unseen(), 0)
            finally:
                catalog.close()
