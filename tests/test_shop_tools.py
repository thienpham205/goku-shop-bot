from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app.bot.handlers import TelegramError
from app.services.supplier import Fulfillment, SupplierCatalog, SupplierProduct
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

    def test_featured_products_lead_the_catalog(self):
        self.orders.save_offer(self.product.product_id, 40_000, None, featured=True)
        self.orders.save_offer(self.product.product_id, 40_000, 2)  # editing the limit keeps it featured
        self.assertEqual(self.orders.featured(), [self.product.product_id])
        self.bot.source_catalog(200)
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[0][0]["callback_data"], "sl:f:0:0:all")
        self.click("sl:f:0:0:all")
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
