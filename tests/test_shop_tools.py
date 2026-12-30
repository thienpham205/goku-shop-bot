import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

from app.bot.handlers import TelegramError, can_use_button_logos, message_parts
from app.bot.navigation import BRANDS
from app.config import Settings, join_place, read_config
from app.services.market import MONTH, Market, term_months
from app.services.payments.sepay_orders import BankOrders, SupplierFundsUnavailable
from app.services.shop import GLOBAL_BOT, ShopStore
from app.services.supplier import MARKET_PREFIX, OWN_PREFIX, Fulfillment, SupplierCatalog, SupplierProduct, source_ref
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

    def test_quantity_promotions_price_the_order_and_add_bonus_accounts(self):
        self.store.upsert_product("netflix", "Netflix 1 tháng", 30_000)
        self.store.add_stock("netflix", [f"acc{n}|pw" for n in range(1, 8)])
        own = OWN_PREFIX + "netflix"
        product = next(product for product, _ in self.bot.source_stock()[1] if product.product_id == own)
        self.orders.save_promotions(own, 30_000, [{"kind": "percent", "min": 2, "percent": 10},
                                                  {"kind": "percent", "min": 4, "percent": 20},
                                                  {"kind": "price", "min": 3, "price": 25_000},
                                                  {"kind": "bonus", "min": 3, "bonus": 1}])
        # Only the highest tier of a kind counts, and the lower of the percent and per-unit prices wins.
        self.assertEqual([self.orders.price(product, quantity) for quantity in (1, 2, 3, 4)], [30_000, 54_000, 75_000, 96_000])
        self.fund(80_000)
        status, order = self.orders.create_wallet_order(200, product, 75_000, 30, quantity=3)
        self.assertEqual((status, order["quantity"], order["amount"]), ("created", 4, 75_000))
        self.bot.process_bank_work()
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"].count("acc"), 4)
        self.assertEqual(self.store.product("netflix")["stock"], 3)
        # The bonus stops at what the stock still covers.
        product = next(product for product, _ in self.bot.source_stock()[1] if product.product_id == own)
        self.assertEqual(self.orders.bonus(product, 3, self.orders.offer(own)), 0)
        self.assertIn("Từ 3 sản phẩm: tặng thêm 1", "\n".join(self.bot.promotion_labels(product, lambda key, **kw: {
            "promotion_minimum": "Từ {quantity} sản phẩm: ", "promotion_bonus": "tặng thêm {quantity}",
            "promotion_percent": "giảm {percent}%", "promotion_price": "đơn giá {price}"}[key].format(**kw))))

    def test_a_long_guide_goes_out_in_messages_telegram_accepts(self):
        self.assertEqual(message_parts("ngắn\ngọn"), ["ngắn\ngọn"])
        for text in ("🔥" * 5000, "\n".join(f"• Bước {number}: đăng nhập" for number in range(800))):
            parts = message_parts(text)
            self.assertTrue(all(0 < len(part.encode("utf-16-le")) // 2 <= 4000 for part in parts))
            self.assertEqual("".join(parts).replace("\n", ""), text.replace("\n", ""))  # nothing is lost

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

    def test_reseller_names_a_market_product_its_own_way(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix 1 tháng", 50_000)
        seller.set_details("nf", "Netflix", "Dùng riêng", "Đăng nhập trên TV")
        seller.add_stock("nf", ["a1|p"])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        listing = market.listings()[0]
        market.resell(listing["id"], "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(listing["id"])
        self.orders.save_offer(product_id, 30_000, None, sale_price=40_000)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me")
        self.assertEqual(market.guide(listing["id"], "me"), "Đăng nhập trên TV")  # the seller's guide by default
        self.assertTrue(market.rename(listing["id"], "me", "Netflix Premium riêng", "Spotify", "Mô tả của shop", "Hướng dẫn của shop"))
        product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
        self.assertEqual((product.name, product.description, self.bot.item_brands(product)),
                         ("Netflix Premium riêng", "Mô tả của shop", ("spotify",)))
        self.assertEqual(market.guide(listing["id"], "me"), "Hướng dẫn của shop")
        self.assertEqual(market.listing(listing["id"])["name"], "Netflix 1 tháng")  # other resellers keep the seller's
        market.rename(listing["id"], "me", "", "", "", "")
        product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
        self.assertEqual((product.name, product.description), ("Netflix 1 tháng", "Dùng riêng"))
        self.assertFalse(market.rename(listing["id"], "other", "x", "", "", ""))  # only a shop that resells it
        # The web's form is filled in with the seller's texts: what the shop leaves as it is follows the seller's edits.
        market.rename(listing["id"], "me", "Netflix 1 tháng", "", "Mô tả của shop", "")
        seller.upsert_product("nf", "Netflix 1 tháng BH 15 ngày", 50_000)
        seller.set_details("nf", "Netflix", "Dùng chung", "")
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
        self.assertEqual((product.name, product.description), ("Netflix 1 tháng BH 15 ngày", "Mô tả của shop"))

    def test_a_price_at_a_margin_follows_the_market_and_never_sells_at_a_loss(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix", 50_000)
        seller.add_stock("nf", [f"a{number}|p" for number in range(20)])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        put = lambda price, minimum: market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), price, minimum)
        put(30_000, 31_000)
        listing = market.listings()[0]["id"]
        market.resell(listing, "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(listing)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me")

        def price(quantity=None, buyer=None):
            product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
            return self.orders.price(product, quantity, buyer)
        save = lambda margin: self.orders.save_offer(product_id, 30_000, None, sale_price=40_000, margin=margin)
        save("percent:1250")
        self.assertEqual(price(), 33_750)
        put(40_001, 40_001)
        self.assertEqual(price(), 45_002)  # rounded up
        put(20_000, 26_000)
        self.assertEqual(price(), 26_000)  # down as well, but not under the seller's minimum
        save("amount:30000")
        self.assertEqual(price(), 50_000)
        self.orders.save_offer(product_id, 30_000, None, True, 50_000)  # another setting keeps the margin
        self.orders.save_promotions(product_id, 0, [{"kind": "price", "min": 5, "price": 35_000}, {"kind": "bonus", "min": 5, "bonus": 1}])
        product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
        self.assertEqual((price(5), self.orders.bonus(product, 5, self.orders.offer(product_id))), (175_000, 1))
        put(60_000, 60_000)  # the promotion's price is now under what the market charges
        product = next(item for item, _ in self.bot.source_stock()[1] if item.product_id == product_id)
        self.assertEqual((price(), price(5), self.orders.bonus(product, 5, self.orders.offer(product_id))), (90_000, 300_000, 0))
        save(None)
        put(20_000, 20_000)
        self.assertEqual(price(), 40_000)  # fixed again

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

    def test_every_source_sells_in_one_market_and_is_bought_where_it_came_from(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        market.configure_deposits("", "", 25_000)
        plus = {"sku": "7", "name": "ChatGPT Plus", "stock": 3}
        for kind, price in (("sson", "2"), ("chipiti", "60000")):
            market.configure_provider(kind, kind + "-key", "admin")
            with patch("app.services.market.fetch_provider", return_value=(Decimal(9), [plus | {"price": Decimal(price)}])):
                market.sync_provider(kind)
        self.assertEqual([(row["sku"], row["seller"], row["price"], market.supply(row)[1]) for row in market.listings()],
                         [("sson:7", "admin", 50_000, 3), ("chipiti:7", "admin", 60_000, 3)])
        listing = market.listings()[0]
        self.assertEqual(market.set_source_price(listing["id"], 55_000), 55_000)
        market.resell(listing["id"], "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(listing["id"])
        self.bot.market, self.bot.sync = market, SimpleNamespace(catalog=market.source)  # the main source has no key
        self.bot.settings = replace(self.bot.settings, market_account="me", test=False)
        self.orders.save_offer(product_id, 55_000, None, sale_price=70_000)
        market.adjust("me", 100_000, "Nạp")
        self.fund(200_000)
        click = f"wp:{source_ref(product_id)}:70000:"
        with patch("app.services.market.fetch_provider_balance", return_value=Decimal(1)):  # 25.000 đ left at the source
            self.click(click + "12", message_id=13)
        self.assertEqual(self.orders.balance(200), 200_000)
        self.bot.balance_retry_after = 0
        # an unpaid order for another source holds nothing at this one, one for the same source does
        elsewhere = replace(self.product, product_id=MARKET_PREFIX + str(market.listings()[1]["id"]))
        self.assertTrue(self.orders.create(201, elsewhere))
        with patch("app.services.market.fetch_provider_balance", return_value=Decimal("2.2")):  # exactly this order's 55.000 đ
            self.click(click + "14", message_id=15)
        order = self.orders.history(200)[0]
        sson = [(55_000, market.bought_at("sson"))]
        self.assertRaises(SupplierFundsUnavailable, self.orders.require_supplier_funds, sson, 1, int(time()))
        self.assertEqual((order["amount"], order["cost"]), (70_000, 55_000))
        bought = []
        with patch("app.bot.handlers.fulfill_provider", side_effect=lambda kind, key, job, rate, test: bought.append(
                (kind, key, job["product_id"], job["cost"], rate)) or Fulfillment("fulfilled", "acc|pw", "S-1", cost=51_000)):
            self.bot.process_bank_work()
            self.bot.process_bank_work()
        self.assertEqual(bought, [("sson", "sson-key", "sson:7", 55_000, 25_000)])
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "acc|pw")
        self.assertEqual((market.balance("me"), market.balance("admin")), (45_000, 55_000))
        self.assertEqual((market.trades("me")[0]["cost"], market.trades("me")[0]["source_cost"]), (55_000, 51_000))
        market.configure_provider("sson", "", "admin")
        self.assertEqual(market.supply(listing)[1], 0)  # no key: nothing to sell there

    def test_the_admins_percentage_follows_the_source_price(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        goods = lambda price, *skus: [SupplierProduct(sku, sku, "account", str(price), "VND", 5, "") for sku in skus]
        market.configure_source("admin-key", "admin")
        market.configure_provider("chipiti", "chipiti-key", "admin")

        def sync(price, *skus):
            with patch("app.services.market.fetch_products", return_value=goods(price, *skus)):
                market.sync_source()
            with patch("app.services.market.fetch_provider", return_value=(Decimal(9), [
                    {"sku": "9", "name": "other", "stock": 3, "price": Decimal(price)}])):
                market.sync_provider("chipiti")
            return {row["sku"]: row["price"] for row in market.listings()}

        self.assertEqual(sync(40_000, "a", "b", "c", "d"), dict.fromkeys(("a", "b", "c", "d", "chipiti:9"), 40_000))
        ids = {row["sku"]: row["id"] for row in market.listings()}
        for listing_id in ids.values():
            market.resell(listing_id, "me", "ExampleBot")
        market.set_source_markup(None, 1_000)
        self.assertEqual(market.set_source_price(ids["b"], None, 1_250), 45_000)
        self.assertEqual(market.set_source_price(ids["c"], 43_000), 43_000)
        self.assertEqual(market.set_source_price(ids["d"], None, 0), 40_000)  # its own 0 %, not its source's 10 %
        self.assertEqual({row["sku"]: row["price"] for row in market.listings()},
                         {"a": 44_000, "b": 45_000, "c": 43_000, "d": 40_000, "chipiti:9": 40_000})  # one source, not the others
        # The source raises its price: each percentage follows at once, a fixed price only stays above it; new goods get it too.
        risen = {"a": 55_002, "b": 56_252, "c": 50_001, "d": 50_001, "chipiti:9": 50_001}
        self.assertEqual(sync(50_001, "a", "b", "c", "d", "new"), risen | {"new": 55_002})
        self.assertEqual({row["sku"]: product.amount for product, row in market.products("me")}, {k: str(v) for k, v in risen.items()})
        self.assertEqual(market.set_source_price(ids["b"], None), 55_002)  # back to its source's percentage
        market.set_source_markup("chipiti", 2_000)
        self.assertEqual(market.listing(ids["chipiti:9"])["price"], 60_002)
        market.set_source_markup(None, 0)
        self.assertEqual(market.listing(ids["a"])["price"], 50_001)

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
        self.assertEqual((len(market.listings()), listing["seller"], listing["price"], listing["min_price"], market.supply(listing)[1]),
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
        self.assertTrue(market.hide_source(listing["id"], True))
        market.list_source(market.source.load()[1])  # a sync does not bring it back
        self.assertEqual((listed(), market.resold("me")), ({}, []))
        market.hide_source(listing["id"], False)
        self.assertEqual(listed(), {product_id: 5})  # back at the price the reseller had set
        market.show_source("other", False)
        self.assertEqual(listed(), {product_id: 5})
        market.show_source("me", False)
        self.assertEqual((listed(), market.resold("me")), ({}, []))  # only the account it is off for
        market.show_source("me", True)
        self.assertEqual(listed(), {product_id: 5})

        self.fund(100_000)
        self.click(f"wp:{reference}:50000:12", message_id=13)
        self.assertIn("tạm dừng nhận thanh toán", self.api.sent("sendMessage")[-1]["text"])  # the market wallet is empty
        market.adjust("me", 100_000, "Nạp tiền mặt")
        self.click(f"wp:{reference}:50000:12", message_id=13)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"]), (50_000, 40_000))
        bought = []

        def buy(key, job, test):
            bought.append((key, job["product_id"], job["source_name"], job["taken"]))
            return Fulfillment("fulfilled", "acc|pw", "SRC-1")

        with patch("app.bot.handlers.fulfill_order", side_effect=buy):
            self.bot.process_bank_work()
            self.bot.process_bank_work()
        self.assertEqual(bought, [("admin-key", "src1", source[0].name, set())])  # bought at the source with the admin's key
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "acc|pw")
        self.assertEqual((market.balance("me"), market.balance("admin")), (60_000, 40_000))
        self.assertEqual(market.source_codes(), {"SRC-1"})  # no other shop's order may take it for its own
        self.assertEqual(market.trades("me")[0]["source_cost"], 40_000)  # not told by the purchase: the catalog's price
        job = {"code": order["code"], "product_id": product_id, "cost": 40_000, "quantity": 1}
        market.settle_source("me", job, Fulfillment("fulfilled", "acc|pw", "SRC-1"))
        self.assertEqual((market.balance("me"), market.balance("admin")), (60_000, 40_000))  # charged once
        # another shop that found the same source order gets neither the goods nor the charge
        self.assertFalse(market.settle_source("other", job, Fulfillment("supplier_pending", provider_code="SRC-1")))
        self.assertEqual(market.balance("other"), 0)
        market.settle_source("me", job, Fulfillment("rejected", provider_code="SRC-1"))
        market.settle_source("me", job, Fulfillment("rejected", provider_code="SRC-1"))
        self.assertEqual((market.balance("me"), market.balance("admin")), (100_000, 0))  # the source cancelled: paid back once
        self.assertEqual(market.trades("me")[0]["state"], "failed")

        # The admin sells it on the market for more: the shop pays that, the source still gets its own price.
        self.assertEqual(market.set_source_price(listing["id"], 45_000), 45_000)
        self.assertIn("Giá chợ: 40.000 → 45.000", market.changes("me")[0]["note"])
        self.assertEqual(market.set_source_price(listing["id"], 30_000), 40_000)  # never under the source price
        market.set_source_price(listing["id"], 45_000)
        with patch("app.services.market.fetch_products", return_value=source):
            market.sync_source()
        self.assertEqual(market.listing(listing["id"])["price"], 45_000)  # a sync keeps the admin's price
        self.click(f"wp:{reference}:50000:15", message_id=15)
        order = self.orders.history(200)[0]
        self.assertEqual((order["amount"], order["cost"]), (50_000, 45_000))
        bought.clear()
        with patch("app.bot.handlers.fulfill_order", side_effect=lambda key, job, test: bought.append(job["cost"]) or
                   Fulfillment("fulfilled", "acc2|pw", "SRC-2")):
            self.bot.process_bank_work()
            self.bot.process_bank_work()
        self.assertEqual(bought, [40_000])  # the source is asked for its price
        self.assertEqual((market.balance("me"), market.balance("admin")), (55_000, 45_000))  # the admin keeps 5.000 over it

        source[0] = replace(source[0], amount="55000")
        with patch("app.services.market.fetch_products", return_value=source):
            market.sync_source()
        self.assertIn("Giá chợ: 45.000 → 55.000", market.changes("me")[0]["note"])  # the source went over the admin price
        self.assertEqual(listed(), {})  # 50.000 is now under the source price

    def test_market_keeps_part_of_a_sale_for_the_warranty_period(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix 1 tháng", 50_000)
        seller.add_stock("nf", ["a1|p", "a2|p", "a3|p", "a4|p"])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        listing = market.listings()[0]
        with patch("app.services.market.time", return_value=time() - 60):  # before this shop took it: not its news
            market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 31_000, 35_000)
        market.resell(listing["id"], "me", "ExampleBot")
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 32_000, 35_000)
        self.assertEqual([row["note"] for row in market.changes("me")], ["Giá chợ: 31.000 → 32.000"])
        product = dict(seller.product("nf"))
        for text in ("Mô tả 1", "Mô tả 2"):  # the first description is not news, an edit keeps both texts
            market.put("seller", "SellerBot", root / "seller.sqlite3", product | {"description": text}, 32_000, 35_000)
        self.assertEqual([(row["note"], json.loads(row["detail"])) for row in market.changes("me")],
                         [("Đổi mô tả", [["Mô tả", "Mô tả 1", "Mô tả 2"]]),
                          ("Giá chợ: 31.000 → 32.000", [["Giá chợ", "31.000", "32.000"]])])
        market.put("seller", "SellerBot", root / "seller.sqlite3", product | {"description": "Mô tả 2", "guide": "Đổi mật khẩu"}, 32_000, 35_000)
        self.assertEqual(json.loads(market.changes("me")[0]["detail"]), [["Hướng dẫn sử dụng", "", "Đổi mật khẩu"]])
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
        market.set_trust(listing["id"], "me", True)
        market.deliver("me", job | {"code": "TMS2B"})
        self.assertEqual((market.balance("seller"), market.held("seller")), (80_000, 0))  # this reseller waived the hold
        market.set_trust(listing["id"], "me", False)
        market.adjust("me", 100_000, "seed again")
        market.trust("seller", True)
        market.deliver("me", job | {"code": "TMS3"})
        self.assertEqual((market.balance("seller"), market.held("seller")), (112_000, 0))  # trusted: paid in full
        self.assertEqual([(row["code"], row["hold_state"]) for row in market.trades("seller")],
                         [("TMS3", None), ("TMS2B", None), ("TMS2", "released"), ("TMS1", "refunded")])
        self.assertEqual([(row["name"], row["sold"]) for row in market.ranking()], [("Netflix 1 tháng", 4)])
        # a hold on a 12-month product pays the seller one share a month; a refund takes back only what is left
        with market.db:
            market.db.execute("INSERT INTO holds (reference, seller, amount, release_at, months) VALUES ('me:Y1', 'seller', 1200, ?, 12)",
                              (int(time()) - MONTH - 1,))
        self.assertEqual(market.release(due_only=True), 1)
        self.assertEqual(market.held("seller"), 1000)  # two of twelve shares are due
        self.assertEqual(market.refund_hold("me", "Y1"), 1000)
        self.assertEqual([term_months(name) for name in ("Capcut Pro Team 12 Tháng - BHF", "Canva 1 năm", "Outlook 6-36 Months", "Gmail")],
                         [12, 12, 1, 1])
        market.remove("seller", listing["id"])  # a reseller still hears about a listing taken off the market
        self.assertEqual([(row["kind"], row["name"], row["bot"]) for row in market.changes("me")][0], ("removed", "Netflix 1 tháng", "SellerBot"))

    def test_market_manual_product_waits_for_the_seller_to_hand_it_over(self):
        root = Path(self.directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("yt", "YouTube nâng cấp chính chủ", 50_000)
        seller.set_kind("yt", "manual")
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("yt"), 30_000, 35_000)
        listing = market.listings()[0]
        market.resell(listing["id"], "me", "ExampleBot")
        product_id, reference = MARKET_PREFIX + str(listing["id"]), source_ref(MARKET_PREFIX + str(listing["id"]))
        self.orders.save_offer(product_id, 30_000, None, sale_price=40_000)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me")
        self.assertIn(product_id, [entry[0].product_id for entry in self.bot.source_stock()[1]])  # no stock, still sold
        self.fund(100_000)
        market.adjust("me", 100_000, "seed")

        def again():  # the bot looks at a waiting order again once its minute is up
            with self.orders.db:
                self.orders.db.execute("UPDATE bank_orders SET checked_after=0")
            self.bot.process_bank_work()

        self.click(f"wp:{reference}:40000:12", message_id=13)
        first = self.orders.history(200)[0]
        self.bot.process_bank_work()
        again()
        self.assertEqual(self.orders.get(first["code"], 200)["state"], "supplier_pending")  # waits for the seller
        self.assertEqual((market.balance("me"), [row["code"] for row in market.waiting("seller")]), (70_000, [first["code"]]))
        self.assertEqual(market.ordered("me"), {first["code"]: "seller"})
        self.click(f"sourceitem:{reference}")
        self.assertIn("⏳ Tài khoản không có sẵn", self.api.sent("editMessageText")[-1]["text"])
        self.assertTrue(market.hand_over("seller", "me", first["code"], "yt-account|pw"))
        self.assertFalse(market.hand_over("seller", "me", first["code"], "again"))  # once
        again()
        self.assertEqual(self.orders.get(first["code"], 200)["delivery"], "yt-account|pw")
        self.assertEqual((market.balance("seller"), market.waiting("seller")), (30_000, []))

        self.click(f"wp:{reference}:40000:14", message_id=15)
        second = self.orders.history(200)[0]
        self.bot.process_bank_work()
        self.assertTrue(market.hand_over("seller", "me", second["code"], None))  # the seller cancels it
        again()
        self.assertEqual(self.orders.get(second["code"], 200)["state"], "refunded")
        self.assertEqual((market.balance("me"), self.orders.balance(200)), (70_000, 60_000))

        # A slot asks the buyer for an email, the seller sees it, and is told about the order once.
        seller.set_kind("yt", "slot")
        self.click(f"sourceitem:{reference}")
        self.message("khach@example.com")
        pay = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.click(next(entry["callback_data"] for row in pay for entry in row if entry["callback_data"].startswith("pw:")), message_id=16)
        third = next(row for row in self.orders.history(200) if row["code"] not in {first["code"], second["code"]})
        self.bot.process_bank_work()
        self.assertEqual([(row["code"], row["email"]) for row in market.waiting("seller")], [(third["code"], "khach@example.com")])
        self.assertEqual((market.balance("me"), market.balance("seller")), (40_000, 30_000))  # paid once it is handed over
        self.bot.settings = replace(self.bot.settings, market_account="seller", notify_orders=True)  # now the seller's bot
        for _ in range(2):
            self.bot.extras_at = 0
            self.bot.process_shop_extras()
        told = [params for params in self.api.sent("sendMessage") if params["chat_id"] == 100 and third["code"] in params["text"]]
        self.assertEqual(len(told), 1)
        self.assertIn("Email: khach@example.com", told[0]["text"])
        self.bot.settings = replace(self.bot.settings, market_account="me")
        self.assertTrue(market.hand_over("seller", "me", third["code"], "Đã thêm vào gói"))
        again()
        self.assertEqual(self.orders.get(third["code"], 200)["delivery"], "Đã thêm vào gói")
        self.assertEqual(market.balance("seller"), 60_000)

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

    def test_a_fee_transfer_buys_days_not_wallet_money(self):
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        self.assertEqual((market.fee("me"), market.fee_units()), (None, None))
        market.configure_deposits("0x" + "12" * 20, "", 26_000)
        self.assertEqual(market.fee_units(), 7_700_000)  # 200 000 / 26 000 = 7.6923, never under the fee
        market.charge_fee("me", True)
        self.assertEqual(market.fee("me"), {"paid_until": 0, "due": True})
        pay = lambda txid: market.request_deposit("me", "bep20", txid, market.fee_units(), fee=True)
        market.settle_deposit(pay("0x01"), False)
        self.assertTrue(market.fee("me")["due"])
        market.settle_deposit(pay("0x01"), True)
        month, first = 30 * 86400, market.fee("me")
        self.assertFalse(first["due"])
        self.assertAlmostEqual(first["paid_until"], time() + month, delta=5)
        market.settle_deposit(pay("0x02"), True)
        self.assertEqual(market.fee("me")["paid_until"], first["paid_until"] + month)  # paid days add up
        market.charge_fee("me", False)
        self.assertIsNone(market.fee("me"))
        market.charge_fee("me", True)
        self.assertEqual(market.fee("me")["paid_until"], first["paid_until"] + month)  # and survive a switch off and on
        with market.db:
            market.db.execute("UPDATE fees SET paid_until=?", (int(time()) - 10 * 86400,))
        self.assertTrue(market.fee("me")["due"])
        market.settle_deposit(pay("0x03"), True)
        self.assertAlmostEqual(market.fee("me")["paid_until"], time() + month, delta=5)  # late days are not charged
        self.assertEqual((market.balance("me"), {row["amount"] for row in market.deposits("me")}), (0, {200_000}))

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

    def test_hand_delivered_products_ask_nothing_and_wait_for_the_shop(self):
        self.store.upsert_product("gpt", "ChatGPT Plus giao tay", 60_000)
        self.store.set_kind("gpt", "manual")
        self.assertEqual(self.store.product("gpt")["kind"], "manual")
        product = next(product for product, _ in self.bot.source_stock()[1] if product.product_id == OWN_PREFIX + "gpt")
        self.assertEqual((product.group, product.stock_label()), ("account", "∞"))  # no email asked, no inventory needed
        self.fund(100_000)
        status, order = self.orders.create_wallet_order(200, product, 60_000, None)
        self.assertEqual(status, "created")
        self.bot.process_bank_work()
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "manual")
        self.assertIn("⏳ Đơn giao tay", self.api.sent("sendMessage")[-1]["text"])
        self.assertNotIn("Email", self.api.sent("sendMessage")[-1]["text"])
        self.assertTrue(self.orders.complete_manual(order["code"], "user|pass"))
        self.store.set_kind("gpt", "nonsense")
        self.assertEqual(self.store.product("gpt")["kind"], "account")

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

    def test_customers_join_the_shops_group_and_channel_first(self):
        group, channel = ("group", "https://t.me/nhom_shop", "@nhom_shop"), ("channel", "https://t.me/+AbCdEf123", -1001234567890)
        self.store.remember_customer({"id": 300, "first_name": "Mời"})
        members = {}
        reply = self.api.call

        def call(method, **params):
            if method != "getChatMember":
                return reply(method, **params)
            status = members.get(params["chat_id"], "left")
            if isinstance(status, TelegramError):
                raise status
            return {"status": status}
        self.api.call = call
        self.message("/start", buyer=301)
        self.assertNotIn("joined:", str(self.api.calls[-1]))  # nothing asked while neither link is filled in
        self.bot.settings = replace(self.bot.settings, join=(group, channel))
        self.message("/start", buyer=100)  # nor of an admin
        self.assertNotIn("joined:", str(self.api.calls[-1]))

        self.message("/start ref300", buyer=301)
        asked = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0].get("url") for row in asked], [group[1], channel[1], None])
        self.assertFalse(self.orders.refer(301, 200))  # who invited them is kept already
        self.message("/start item_gpt", buyer=301)
        self.assertEqual(self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "joined:item_gpt")
        self.click("shop:0", buyer=301)
        self.assertIn("joined:", str(self.api.calls[-1]))
        members["@nhom_shop"] = "member"
        self.click("joined:item_gpt", buyer=301)  # only one of the two
        self.assertTrue(self.api.sent("answerCallbackQuery")[-1]["show_alert"])
        self.assertEqual([row[0].get("url") for row in self.api.sent("editMessageText")[-1]["reply_markup"]["inline_keyboard"]],
                         [channel[1], None])
        members[-1001234567890] = "member"
        with patch.object(self.bot, "show_product") as product:
            self.click("joined:item_gpt", buyer=301)
        product.assert_called_once_with(301, "gpt")
        self.click("joined:", buyer=301)
        self.assertIn("shop:0", str(self.api.sent("editMessageText")[-1]))

        # A place the bot may not look into keeps nobody out, and the admins hear of it once.
        members["@nhom_shop"] = TelegramError(400, "Bad Request: member list is inaccessible")
        for buyer in (302, 303):
            self.message("/start", buyer=buyer)
            self.assertIn("shop:0", str(self.api.sent("sendMessage")[-1]))
        self.assertEqual(sum("không kiểm tra được" in sent["text"] for sent in self.api.sent("sendMessage")), 1)
        self.bot.update({"my_chat_member": {"chat": {"id": -1009, "type": "channel", "title": "Kênh"}, "from": {"id": 100},
                                            "new_chat_member": {"status": "administrator"}}})
        self.assertIn("<code>-1009</code>", self.api.sent("sendMessage")[-1]["text"])

    def test_join_links(self):
        for value in ("https://t.me/nhom_shop", "t.me/nhom_shop/", "@nhom_shop"):
            self.assertEqual(join_place(value), ("https://t.me/nhom_shop", "@nhom_shop"))
        self.assertEqual(join_place("https://t.me/+AbCdEf123456 -1001234567890"), ("https://t.me/+AbCdEf123456", -1001234567890))
        for value in ("https://t.me/+AbCdEf123456", "https://evil.example/nhom_shop", "https://t.me/c/123/4", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                join_place(value)
        with TemporaryDirectory() as folder:
            shared, own = Path(folder) / "shared", Path(folder) / "own"
            shared.write_text("SHOP_NAME=A\nJOIN_GROUP=@nhom_viet\n", encoding="utf-8")
            own.write_text("JOIN_CHANNEL=@global_news\n", encoding="utf-8")
            with patch("app.config.SHARED_DOTENV", shared), patch("app.config.DOTENV", own):
                values = read_config()  # the Global bot asks for its own places only
            self.assertEqual((values["SHOP_NAME"], values.get("JOIN_GROUP"), values["JOIN_CHANNEL"]), ("A", None, "@global_news"))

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
        self.assertIn("thưởng 10% giá trị đơn", self.api.sent("editMessageText")[-1]["text"])
        self.assertEqual(self.orders.get(order["code"], 301)["state"], "fulfilled")
        # A fixed reward pays the same amount whatever the first order cost.
        self.store.remember_customer({"id": 302, "first_name": "K302"})
        self.assertTrue(self.orders.refer(302, 300))
        self.store.save_settings({"referral_amount": 15_000})
        self.paid_order(buyer=302)
        self.orders.finish(self.orders.next_job(), Fulfillment("fulfilled", "user:pass", "P2"))
        self.assertEqual(self.orders.reward_referrals(10, 15_000), [(300, 302, 15_000)])
        self.click("profile", buyer=300)
        self.assertIn("thưởng 15.000", self.api.sent("editMessageText")[-1]["text"])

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
        # The web admin's folder design: Canva moved into a folder of the shop's own, set in one row with Khác.
        self.store.save_settings({"folder_rows": '[["f1", "other"]]', "folder_names": '{"f1": "🔥 Hot", "other": "Khác nữa"}',
                                  "folder_assign": json.dumps({OWN_PREFIX + "cv": "f1"})})
        self.assertEqual(folders(), ["b:f1", "b:other"])
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([entry["text"] for entry in rows[0]], ["🔥 Hot", "📦 Khác nữa"])
        self.click("b:f1")
        self.assertIn("Canva Pro", str(self.api.sent("editMessageText")[-1]["reply_markup"]))
        self.assertIn("🔥 Hot", self.api.sent("editMessageText")[-1]["text"])
        # The shop's icon for a folder, and its order for the products inside one.
        self.store.upsert_product("cv2", "Canva Edu", 10_000)
        self.store.add_stock("cv2", ["c|2"])
        self.store.save_settings({"folder_icons": '{"f1": "netflix"}',
                                  "folder_order": json.dumps({"f1": [OWN_PREFIX + "cv", OWN_PREFIX + "cv2"]}),  # against A-Z
                                  "folder_assign": json.dumps({OWN_PREFIX + "cv": "f1", OWN_PREFIX + "cv2": "f1"})})
        self.bot.brand_icons = {"netflix": "42"}
        folders()
        self.assertEqual(self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["icon_custom_emoji_id"], "42")
        self.click("b:f1")
        listed = [entry["text"] for row in self.api.sent("editMessageText")[-1]["reply_markup"]["inline_keyboard"] for entry in row]
        self.assertLess(next(i for i, text in enumerate(listed) if "Canva Pro" in text), next(i for i, text in enumerate(listed) if "Canva Edu" in text))

    def test_added_stock_is_announced_with_a_buy_button(self):
        def look():
            self.bot.extras_at = 0
            self.bot.process_shop_extras()
            return self.store.broadcast_work()

        self.store.upsert_product("nf", "Netflix riêng", 30_000)
        self.store.add_stock("nf", ["a|1"])
        self.store.remember_customer({"id": 200, "first_name": "An"})
        self.store.remember_customer({"id": 201, "first_name": "Ben"})
        self.store.set_language(201, "en")
        self.store.save_settings({"restock_notice": 1})
        self.assertIsNone(look())  # the first look only remembers what is there
        self.store.add_stock("nf", ["a|2", "a|3"])
        self.assertEqual((look()["product_id"], look()["added"]), (OWN_PREFIX + "nf", 2))
        while self.bot.process_broadcast():
            pass
        an, ben = self.api.sent("sendMessage")
        self.assertEqual(an["text"], "🎬 Netflix riêng\n➕ Thêm: 2\n📊 Tồn kho hiện tại: 3\n💵 Giá: 30.000 ₫")
        self.assertIn("➕ Added: 2", ben["text"])
        self.assertIsNone(look())
        self.click(an["reply_markup"]["inline_keyboard"][0][0]["callback_data"])  # opens the product in a new message
        self.assertIn("Netflix riêng", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.api.sent("editMessageText"), [])

        with self.store.db:
            self.store.db.execute("DELETE FROM inventory WHERE content='a|1'")
        self.assertIsNone(look())  # a sale is not news
        self.store.add_stock("nf", ["a|4"])
        job = look()
        self.store.create_broadcast("Shop nghỉ Tết")
        self.assertEqual(self.store.broadcast_work()["text"], "Shop nghỉ Tết")  # the shop's own message goes first
        self.store.finish_broadcast(self.store.broadcast_work()["id"])
        sent = len(self.api.sent("sendMessage"))
        with self.store.db:
            self.store.db.execute("DELETE FROM inventory")
        self.bot.process_broadcast()  # sold out before it was sent
        self.assertEqual((len(self.api.sent("sendMessage")), self.store.broadcast_work()), (sent, None))
        self.assertEqual(job["added"], 1)
        self.store.save_settings({"restock_notice": 0})
        look()
        self.store.add_stock("nf", ["a|5"])
        self.assertIsNone(look())  # switched off

    def test_stock_added_by_sellers_and_the_source_is_announced(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        seller = ShopStore(root / "seller.sqlite3")
        self.addCleanup(seller.close)
        seller.upsert_product("nf", "Netflix chợ", 30_000)
        seller.add_stock("nf", ["n|1"])
        market = Market(root / "market.sqlite3")
        self.addCleanup(market.close)
        market.put("seller", "SellerBot", root / "seller.sqlite3", seller.product("nf"), 30_000, 35_000)
        number = market.listings()[0]["id"]
        self.assertEqual(market.stocked("me"), ({}, set()))
        market.resell(number, "me", "ExampleBot")
        product_id = MARKET_PREFIX + str(number)
        self.assertEqual(market.stocked("me"), ({product_id: 1}, set()))
        self.orders.save_offer(product_id, 30_000, None, sale_price=45_000)
        self.store.remember_customer({"id": 200, "first_name": "An"}, GLOBAL_BOT)
        self.bot.market = market
        self.bot.settings = replace(self.bot.settings, market_account="me")

        def look():
            self.bot.extras_at = 0
            self.bot.process_shop_extras()
            return [(row["added"], row["bot"]) for row in self.store.db.execute("SELECT * FROM broadcasts ORDER BY id")]

        self.store.save_settings({"restock_notice": 1})
        self.store.stock_added({}, {})
        self.assertEqual(look(), [])  # taken from the market just now: nothing was added
        seller.add_stock("nf", ["n|2"])
        self.assertEqual(look(), [])  # the market has its own switch
        self.store.save_settings({"market_notice": 1})
        seller.add_stock("nf", ["n|3", "n|4"])
        self.assertEqual(look(), [(2, GLOBAL_BOT)])  # only to bots that have customers

        added = lambda count: self.store.stock_added({}, {product_id: count}, {product_id})
        with patch("app.services.shop.time", return_value=1_000_000) as now:
            self.store.stock_added({}, {product_id: 5})
            now.return_value += 1900
            self.assertEqual(added(8), {product_id: 3})
            self.assertEqual((added(6), added(9), added(None), added(10)), ({}, {}, {}, {}))  # told a moment ago
            now.return_value += 1900
            self.assertEqual(added(10), {product_id: 4})  # what came since, in one message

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

    def test_customers_and_shops_hear_of_wallet_changes_made_by_hand_once(self):
        def change(reference, delta, currency="vnd"):
            with self.orders.db:
                self.orders.db.execute("INSERT INTO wallet_ledger(buyer,kind,reference,delta,created,currency) VALUES (200,?,?,?,1,?)",
                                       ("topup" if delta > 0 else "withdrawal", reference, delta, currency))

        change("ADMIN-old", 90_000)
        self.assertFalse(self.bot.process_wallet_notices())  # what happened before this feature is not announced
        change("ADMIN-1", 50_000)
        change("TMSW1", 10_000)  # a transfer has its own message
        change("ADMIN-2", -20_000)
        change("ADMIN-3", 700, "usdt")  # the Global bot's to tell
        while self.bot.process_wallet_notices():
            pass
        told = [params["text"] for params in self.api.sent("sendMessage") if params["chat_id"] == 200]
        self.assertEqual([text.split("\n")[0] for text in told],
                         ["💰 Shop đã cộng 50.000 ₫ vào ví của bạn.", "➖ Shop đã trừ 20.000 ₫ khỏi ví của bạn."])
        self.assertTrue(told[1].endswith("130.000 ₫"))

        change("ADMIN-4", 1_000)
        with patch.object(self.bot, "send", side_effect=TelegramError(500, "down")), self.assertRaises(TelegramError):
            self.bot.process_wallet_notices()
        self.assertTrue(self.bot.process_wallet_notices())  # Telegram was down: told on the next try

        with TemporaryDirectory() as directory:
            market = Market(Path(directory) / "market.sqlite3")
            try:
                market.adjust("me", 10_000, "cũ")
                self.assertEqual(market.wallet_news("me")[0], [])
                market.adjust("me", 100_000, "CK Vietcombank")
                market.adjust("me", -30_000, "")
                market.adjust("other", 5_000, "")
                rows, balance = market.wallet_news("me")
                self.assertEqual(([row["delta"] for row in rows], balance), ([100_000, -30_000], 80_000))
                self.assertEqual(market.wallet_news("me")[0], [])
                market.adjust("me", 1_000, "thưởng")
                self.bot.market = market
                self.bot.settings = replace(self.bot.settings, market_account="me")
                self.bot.extras_at = 0
                self.bot.process_shop_extras()
                self.assertEqual((self.api.sent("sendMessage")[-1]["chat_id"], self.api.sent("sendMessage")[-1]["text"]),
                                 (100, "💰 Ví chợ được cộng 1.000 ₫\nthưởng\nSố dư ví chợ: 81.000 ₫"))
            finally:
                market.close()

    def test_waiting_source_orders_are_asked_about_less_often_when_many_wait(self):
        for number in range(9):
            with self.orders.db:
                self.orders.db.execute("INSERT INTO bank_orders (code,buyer,product_id,title,amount,cost,created,state,checked_after) "
                                       "VALUES (?,200,'x','x',1,1,1,'supplier_pending',0)", (f"W{number}",))
        job = self.orders.next_job()
        self.orders.finish(job, Fulfillment("supplier_pending", provider_code="P", delay=30))
        self.assertAlmostEqual(self.orders.get(job["code"], 200)["checked_after"] - time(), 54, delta=3)

    def test_warranty_request_reaches_the_admin_and_the_reply_reaches_the_customer(self):
        order = self.delivered_order()
        self.bot.process_bank_work()
        self.assertEqual({params["chat_id"] for params in self.api.sent("sendMessage")}, {200})  # no admin notice for a plain sale
        self.click("warranty")
        menu = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0]["callback_data"] for row in menu], ["wm:report", "wm:email", "wm:history"])
        self.click("wm:history")
        self.assertIn("Bạn chưa có yêu cầu bảo hành nào.", self.api.sent("sendMessage")[-1]["text"])
        self.click("wm:report")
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

    def said(self):
        return self.api.sent("sendMessage")[-1]["text"]

    def deliver(self, delivery, buyer=200, *, quantity=1, email=None):
        order = self.paid_order(buyer)
        self.orders.finish(self.orders.next_job(), Fulfillment("fulfilled", delivery, f"P-{order['code']}"))
        data = {"quantity": quantity, **({"customer_email": email} if email else {})}
        with self.store.db as db:
            db.execute("UPDATE bank_orders SET quantity=?, purchase_data=? WHERE code=?", (quantity, json.dumps(data), order["code"]))
        return order["code"]

    def test_accounts_sent_for_warranty_are_matched_to_the_buyers_own_orders(self):
        first = self.deliver("2232448462|pw|x\nacc.two@example.com|pw", quantity=2)
        second = self.deliver("Email: Third@Example.com\nPass: pw")
        self.deliver("stranger@example.com|pw", buyer=201)
        requests = lambda: {row["order_code"]: row["note"] for row in self.store.db.execute("SELECT * FROM warranty_requests")}

        self.click("wm:report")
        self.message("\n".join(f"user{number}|pw" for number in range(21)))
        self.assertIn("tối đa 20", self.said())
        self.message("stranger@example.com|pw\n22324|pw\nwo@example.com|pw")  # not the buyer's, and only parts of a name
        self.assertIn("Không tìm thấy trong các đơn đã giao của bạn: stranger@example.com, 22324, wo@example.com", self.said())
        self.message("2232448462 | pw | khác\nACC.TWO@example.com\nthird@example.com | pw\nnobody | pw")  # the question is still open
        self.assertIn("Đã tìm thấy 3 tài khoản", self.said())
        self.assertIn("nobody", self.said())
        self.assertEqual(requests(), {})
        self.message("Sai mật khẩu")
        self.assertEqual(requests(), {first: "Tài khoản: 2232448462, ACC.TWO@example.com\nSai mật khẩu",
                                      second: "Tài khoản: third@example.com\nSai mật khẩu"})
        alerts = [call for call in self.api.sent("sendMessage") if call["chat_id"] == 100 and "bảo hành" in call["text"]]
        self.assertEqual(len(alerts), 1)  # one alert however many orders
        self.assertIn(second, alerts[0]["text"])
        self.assertNotIn("| pw", alerts[0]["text"])
        self.click("wm:report")
        self.message("2232448462")
        self.assertIn(f"Đơn đang có yêu cầu bảo hành chờ xử lý: {first}", self.said())
        self.message("/shop")  # another command leaves the questions
        self.message("2232448462")
        self.assertNotIn("bảo hành chờ xử lý", self.said())
        self.click("wm:history")
        self.assertIn("Đang chờ xử lý", self.said())
        self.assertIn(f"/orders {first}", self.said())

    def test_an_order_number_lets_the_buyer_choose_the_broken_account(self):
        order = self.deliver("a1111|pw\nb2222|pw", quantity=2)
        self.click("wm:report")
        self.message(order.lower())
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([(row[0]["text"], row[0]["callback_data"]) for row in rows],
                         [("a1111", f"wa:{order}:0"), ("b2222", f"wa:{order}:1"), ("Cả đơn", f"wa:{order}:all")])
        self.click(f"wa:{order}:1", buyer=201)
        self.assertIn("Chỉ đơn đã giao", self.said())  # somebody else's order
        self.click(f"wa:{order}:1")
        self.message("Bị khóa")
        self.assertEqual(self.store.warranties(200)[0]["note"], "Tài khoản: b2222\nBị khóa")

    def test_a_slot_email_is_changed_through_a_warranty_request(self):
        order = self.deliver("Đã thêm vào slot", email="old@example.com")
        self.click("wm:email")
        self.message("other@example.com")
        self.assertIn("Không tìm thấy", self.said())
        self.message("Old@Example.com")
        self.assertIn(f"(đơn {order})", self.said())
        for wrong in ("không phải email", "OLD@example.com"):
            self.message(wrong)
            self.assertIn("Email mới chưa đúng", self.said())
        self.message("new@example.com")
        request = self.store.warranties(200)[0]
        self.assertEqual((request["order_code"], request["note"]), (order, "Đổi email slot: Old@Example.com → new@example.com"))
        self.assertTrue(self.store.resolve_warranty(request["code"], "Đã đổi email"))
        self.click("wm:history")
        self.assertIn("Đã xử lý: Đã đổi email", self.said())
        self.click("wm:email")
        self.message("new@example.com")  # the slot is now known by its new email
        self.assertIn(f"(đơn {order})", self.said())

    def test_a_slot_is_bought_for_several_emails_all_or_none(self):
        self.product = replace(self.product, group="slot", available=None, purchase_requirements={"customerEmail": True})
        deposit = self.orders.create_topup(200, 100_000)
        self.orders.record_topup(deposit["code"], ("slots", 100_000, deposit["created"]))
        reference = source_ref(self.product.product_id)

        def choose(emails):
            self.click(f"si:{reference}")
            self.message(emails)
            return self.api.sent("sendMessage")[-1]
        self.assertIn("Email chưa đúng: sai@", choose("a@example.com\nsai@")["text"])
        self.assertIn("từ 1 đến 20 slot", choose("\n".join(f"u{n}@example.com" for n in range(21)))["text"])
        single = choose("a@example.com")["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0]["callback_data"][:3] for row in single], ["pb:", "pw:", "sq:"])
        three = choose("a@example.com\nb@example.com\nc@example.com")  # 120.000 with 100.000 in the wallet
        self.assertIn("120.000 ₫", three["text"])
        rows = three["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0]["callback_data"].partition(":")[0] for row in rows], ["pw", "topup", "sq"])
        self.click(rows[0][0]["callback_data"], message_id=70)
        self.assertIn("cần nạp thêm 20.000 ₫", self.said())
        self.assertEqual((self.orders.balance(200), len(self.orders.history(200))), (100_000, 0))  # none of the three
        two = choose("a@example.com, B@example.com\nb@example.com")["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.click(two, message_id=71)
        self.assertIn("Đã tạo 2 đơn", self.said())
        self.click(two, message_id=71)  # a second tap shows the order instead of buying again
        self.click(two.replace("pw:", "pb:"), message_id=72)  # a forged bank button cannot pay two orders with one transfer
        self.assertFalse(self.api.sent("sendPhoto"))
        self.assertEqual(self.orders.balance(200), 20_000)
        self.assertEqual(sorted(json.loads(row["purchase_data"])["customer_email"] for row in self.orders.history(200)),
                         ["a@example.com", "b@example.com"])

    def test_history_lists_orders_and_topups_and_exports_them(self):
        deposit = self.orders.create_topup(200, 70_000)
        self.orders.record_topup(deposit["code"], ("history", 70_000, deposit["created"]))
        order = self.deliver("=cmd|' /C calc'!A0\nb2222|<pw>", quantity=2)
        self.deliver("stranger|pw", buyer=201)
        self.message("/orders")
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertCountEqual([row[0]["callback_data"] for row in rows], [f"bo:{order}", f"wt:{deposit['code']}", "xls"])
        self.assertIn("40.000 ₫", str(rows))
        self.click(f"bo:{order}")
        card = self.api.sent("sendMessage")[-1]
        self.assertIn("Số lượng: 2\n💵 Thành tiền: 40.000 ₫\n📌 Trạng thái: ✅ Đã giao", card["text"])
        self.assertIn("2. b2222|&lt;pw&gt;</code></pre>", card["text"])
        self.assertEqual(card["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"], "=cmd|' /C calc'!A0\nb2222|<pw>")
        self.click(f"bo:{order}", buyer=201)
        self.assertIn("Không tìm thấy", self.said())

        self.click("xls")
        sent = self.api.sent("sendDocument")[-1]
        self.assertEqual((sent["chat_id"], sent["file_name"]), (200, "lich-su-mua-hang.xlsx"))
        with ZipFile(BytesIO(sent["document"])) as archive:
            for name in archive.namelist():
                ElementTree.fromstring(archive.read(name))  # every part is well formed
            sheet = archive.read("xl/worksheets/sheet1.xml").decode()
        self.assertEqual(sheet.count("<row>"), 3)  # the heading, the order and the top-up
        self.assertIn("=cmd|", sheet)
        self.assertNotIn("<f>", sheet)  # kept as text, never a formula
        self.assertNotIn("stranger", sheet)

        self.click("wm:report")
        self.message("2. b2222|<pw>")  # an account copied with its number from the order's details
        self.assertIn("Đã tìm thấy 1 tài khoản: b2222", self.said())

    def test_a_customer_takes_and_changes_its_own_api_key(self):
        self.store.remember_customer({"id": 200, "first_name": "An"})
        self.message("/api")
        self.assertIn("chưa sẵn sàng", self.api.sent("sendMessage")[-1]["text"])  # a bot without a web address
        market = Market(Path(self.directory.name) / "market.sqlite3")
        self.addCleanup(market.close)
        self.bot.market, self.bot.settings = market, replace(self.bot.settings, market_account="me")
        row = lambda: [button["callback_data"] for button in self.api.sent("editMessageText")[-1]["reply_markup"]["inline_keyboard"][2]]
        self.click("home")
        self.assertEqual(row(), ["wallet"])
        market.set_web_origin("https://shop.example")
        self.click("home")
        self.assertEqual(row(), ["wallet", "api"])
        self.message("/api")
        shown, key = self.api.sent("sendMessage")[-1], self.store.api_key(200, "me")
        self.assertTrue(key.startswith("me."))
        self.assertIn(f"<code>{key}</code>", shown["text"])
        self.assertIn("https://shop.example/api/partner", shown["text"])
        self.assertIn("https://shop.example/api-docs?lang=vi", str(shown["reply_markup"]))
        self.click("apinew")  # asks first
        self.assertEqual(self.store.api_key(200, "me"), key)
        self.click("apinew:yes")
        renewed = self.store.api_key(200, "me")
        self.assertNotEqual(renewed, key)
        self.assertIn(renewed, self.api.sent("editMessageText")[-1]["text"])
        self.assertIsNone(self.store.customer_by_key(key))
        dollars = self.store.api_key(200, "me", currency="usdt")  # the Global bot's customers have a key of their own
        self.assertEqual([(row["user_id"], currency) for row, currency in map(self.store.customer_by_key, (renewed, dollars))],
                         [(200, "vnd"), (200, "usdt")])

    def test_an_api_reference_buys_once_even_when_sent_at_the_same_time(self):
        self.fund(200_000)
        ask = lambda request: self.orders.create_wallet_order(200, self.product, 40_000, None, supplier_balance=1_000_000, api_request=("r1", request))
        status, order = ask("a")
        self.assertEqual(status, "created")
        self.assertEqual([(status, row["code"]) for status, row in (ask("a"), ask("b"))], [("existing", order["code"]), ("conflict", order["code"])])
        path = self.path

        def program(_):
            with closing(ShopStore(path)) as store:
                return BankOrders(store).create_wallet_order(200, self.product, 40_000, None, supplier_balance=1_000_000, api_request=("r2", "a"))[0]

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(sorted(executor.map(program, range(4))), ["created", "existing", "existing", "existing"])
        self.assertEqual(self.orders.balance(200), 120_000)

    def test_a_purchase_counts_the_stock_as_it_is_not_as_it_was_listed(self):
        self.fund(200_000)
        self.store.upsert_product("own", "Của shop", 40_000)
        self.store.add_stock("own", ["a|1", "b|2"])
        listed = SupplierProduct(OWN_PREFIX + "own", "Của shop", "account", "40000", "VND", 2, "")
        buy = lambda count: self.orders.create_wallet_order(200, listed, 40_000 * count, None, quantity=count)[0]
        self.assertEqual(buy(2), "created")
        self.assertTrue(self.orders.deliver_stock(self.orders.next_job()))  # delivered after the other program read the list
        self.assertEqual(buy(1), "stock")
        self.assertEqual(self.orders.balance(200), 120_000)

    def test_profile_shows_the_name_and_the_money_spent(self):
        self.deliver("a1111|pw")
        refunded = self.deliver("b2222|pw")
        self.orders.refund_warranty(self.store.create_warranty(refunded, 200, "Lỗi"), "Hoàn")
        self.bot.callback({"id": "c", "from": {"id": 200, "first_name": "An", "username": "an_example"}, "data": "profile",
                           "message": {"chat": {"id": 200, "type": "private"}, "message_id": 12}})
        self.assertIn("Tên: @an_example\nTổng đã giao dịch: 40.000 ₫", self.api.sent("editMessageText")[-1]["text"])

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

    def test_an_admin_named_by_username_counts_once_they_write_to_the_bot(self):
        with patch("app.config.read_config", return_value={"BOT_TOKEN": "1:abc", "ADMIN_IDS": "100, @Boss_Admin"}):
            settings = Settings.load()
        self.assertEqual((settings.admin_ids, settings.admin_usernames), (frozenset({100}), frozenset({"boss_admin"})))
        with patch("app.config.read_config", return_value={"BOT_TOKEN": "1:abc", "ADMIN_IDS": "@x"}), self.assertRaises(ValueError):
            Settings.load()
        self.assertEqual(self.bot.with_admins(settings).admin_ids, frozenset({100}))
        self.store.remember_customer({"id": 777, "first_name": "Boss", "username": "boss_admin"})
        self.assertEqual(self.bot.with_admins(settings).admin_ids, frozenset({100, 777}))
        # a username another account took later belongs to whoever was seen last
        self.store.db.execute("UPDATE bot_customers SET seen=1 WHERE user_id=777")
        self.store.remember_customer({"id": 778, "first_name": "New", "username": "Boss_Admin"})
        self.assertEqual(self.bot.with_admins(settings).admin_ids, frozenset({100, 778}))
        self.assertEqual(settings.support_username, "Boss_Admin")  # the Support button names the admin as typed
        with patch("app.config.read_config", return_value={"BOT_TOKEN": "1:abc", "ADMIN_IDS": "778"}):
            by_id = Settings.load()
        self.assertEqual((by_id.support_username, self.bot.with_admins(by_id).support_username), ("", "Boss_Admin"))

    def test_icons_show_when_any_admin_has_premium(self):
        premium = {2: True}
        api = SimpleNamespace(call=lambda method, chat_id, user_id: {"user": {"is_premium": premium.get(user_id, False)}})
        self.assertTrue(can_use_button_logos(api, {}, {1, 2}))
        self.assertFalse(can_use_button_logos(api, {}, {1, 3}))
        self.assertFalse(can_use_button_logos(api, {}, set()))
        self.assertTrue(can_use_button_logos(api, {"active_usernames": ["a", "b"]}, set()))

    def test_each_bot_broadcasts_to_the_customers_who_chat_with_it(self):
        api = ReplyingTelegram()
        self.bot.api = api
        self.store.remember_customer({"id": 200, "first_name": "Khách VN"})
        self.store.remember_customer({"id": 201, "first_name": "Global"}, GLOBAL_BOT)
        self.store.remember_customer({"id": 202, "first_name": "Cả hai"})
        self.store.remember_customer({"id": 202, "first_name": "Cả hai"}, GLOBAL_BOT)
        self.store.set_language(202, "en")  # a customer who chose English gets the translation
        self.store.create_broadcast("Xin chào", text_en="Hi")
        self.store.create_broadcast("Hello", bot=GLOBAL_BOT)
        while self.bot.process_broadcast():
            pass
        self.assertEqual([(params["chat_id"], params["text"]) for params in api.sent("sendMessage")], [(200, "Xin chào"), (202, "Hi")])
        self.bot.settings = replace(self.bot.settings, region="global")  # the Global bot sends only its own
        while self.bot.process_broadcast():
            pass
        self.assertEqual([(params["chat_id"], params["text"]) for params in api.sent("sendMessage")][2:], [(201, "Hello"), (202, "Hello")])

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

    def test_featured_products_stay_at_the_bottom_of_every_menu_page(self):
        brands = list(BRANDS)[:100]
        goods = [SupplierProduct(f"p{index}", f"Gói {index}", "account", "40000", "VND", 3, "") for index in range(len(brands))]
        self.bot.sync = SimpleNamespace(catalog=SimpleNamespace(load=lambda: (1, goods)))
        self.store.save_settings({"folder_assign": json.dumps({product.product_id: brand for product, brand in zip(goods, brands)})})
        for picks, pinned in ((4, 4), (30, 21)):  # past 20, the rest is one button away
            for product in goods[:picks]:
                self.orders.save_offer(product.product_id, 40_000, None, featured=True)
            seen, page, more = [], 0, True
            while more:
                self.bot.source_catalog(200, page=page)
                rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
                self.assertLessEqual(sum(map(len, rows)), 100)
                calls = [[each["callback_data"] for each in row] for row in rows]
                turn = next(index for index, row in enumerate(calls) if row[0].startswith("source:"))
                self.assertEqual([row[0] for row in calls[turn - pinned:turn]][:20],
                                 [f"si:{source_ref(pick)}:source" for pick in self.orders.featured()[:20]])
                seen += [each for row in calls[:turn - pinned] for each in row]
                page += 1
                more = f"source:{page}" in calls[turn]
            self.assertEqual((len(seen), len(set(seen))), (100, 100))
            self.assertGreater(page, 1)
        self.click("sl:f:0:0:all")
        self.assertIn("Trang 1/2", str(self.api.sent("editMessageText")[-1]))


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
