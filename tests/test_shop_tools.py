from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.bot.handlers import TelegramError
from app.services.supplier import OWN_PREFIX, Fulfillment, SupplierCatalog, SupplierProduct, source_ref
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
