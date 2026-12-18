import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.bot.handlers import ShopBot, TelegramError
from app.config import Settings
from app.services.shop import RESERVATION_SECONDS, ShopStore


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.fail = None

    def call(self, method, **params):
        self.calls.append((method, params))
        if method == self.fail:
            raise TelegramError(503, "Unavailable")
        return True

    def sent(self, method):
        return [params for name, params in self.calls if name == method]


class ShopFlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "orders.sqlite3"
        self.store = ShopStore(self.path)
        self.addCleanup(self.store.close)
        self.telegram = FakeTelegram()
        settings = Settings("", frozenset({100}), "Tiệm Kiểm Thử", "@mock_channel", "", True)
        self.bot = ShopBot(self.telegram, self.store, settings, "ExampleShopBot")

    def message(self, chat, **fields):
        self.bot.update({"message": {"chat": {"id": chat, "type": "private"}, **fields}})

    def stock(self):
        self.message(100, text="/product mau | 15 | Bộ mẫu học tập")
        self.message(100, text="/restock mau\nDEMO<&>\nDEMO<&>")

    def buy(self, chat):
        self.message(chat, text="/start buy_mau")
        invoice = self.telegram.sent("sendInvoice")[-1]
        self.assertEqual(invoice["currency"], "XTR")
        self.assertEqual(invoice["prices"][0]["amount"], 15)
        return invoice["payload"]

    def checkout(self, chat, payload, price=15, query_id=None):
        self.bot.update({"pre_checkout_query": {
            "invoice_payload": payload, "id": query_id or f"query-{chat}",
            "from": {"id": chat}, "currency": "XTR", "total_amount": price,
        }})
        return self.telegram.sent("answerPreCheckoutQuery")[-1]["ok"]

    def pay(self, chat, payload, charge):
        self.message(chat, successful_payment={
            "invoice_payload": payload, "currency": "XTR", "total_amount": 15,
            "telegram_payment_charge_id": charge,
        })

    def test_admin_stock_announcement_and_private_purchase(self):
        self.message(200, text="/product mau | 15 | Mạo danh")
        self.assertIsNone(self.store.product("mau"))
        self.stock()
        announcement = [call for call in self.telegram.sent("sendMessage") if call["chat_id"] == "@mock_channel"][0]
        self.assertIn("Thêm: 1", announcement["text"])
        self.assertIn("Tồn kho hiện tại: 1", announcement["text"])
        self.assertNotIn("DEMO", announcement["text"])
        self.assertEqual(announcement["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://t.me/ExampleShopBot?start=buy_mau")
        self.message(200, text="/shop")
        self.bot.update({"callback_query": {
            "id": "item", "data": "item:mau", "from": {"id": 200}, "message": {"chat": {"id": 200}},
        }})
        self.assertIn("Mua ngay", self.telegram.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.bot.update({"callback_query": {
            "id": "buy", "data": "buy:mau", "from": {"id": 200}, "message": {"chat": {"id": 200}},
        }})
        order = self.telegram.sent("sendInvoice")[-1]["payload"]
        self.assertFalse(self.checkout(201, order))
        self.assertFalse(self.checkout(200, order, price=14))
        self.assertTrue(self.checkout(200, order))
        self.assertFalse(self.checkout(200, order, query_id="second-attempt"))
        self.assertFalse(self.bot.process_payment_work())
        self.pay(200, order, "charge-1")
        self.pay(200, order, "charge-1")
        self.assertTrue(self.bot.process_payment_work())
        self.assertFalse(self.bot.process_payment_work())
        delivery = self.telegram.sent("sendMessage")[-1]
        self.assertEqual(delivery["chat_id"], 200)
        self.assertIn("DEMO&lt;&amp;&gt;", delivery["text"])
        self.assertTrue(delivery["protect_content"])
        self.assertEqual(delivery["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"], "DEMO<&>")
        self.message(201, text=f"/orders {order}")
        self.assertEqual(self.telegram.sent("sendMessage")[-1]["text"], "Chưa có đơn tương ứng.")
        self.message(200, text=f"/orders {order}")
        self.assertIn("DEMO&lt;&amp;&gt;", self.telegram.sent("sendMessage")[-1]["text"])

    def test_support_button_shows_the_configured_admin(self):
        self.bot.home(200)
        buttons = self.telegram.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertFalse(any("url" in button for row in buttons for button in row))
        self.bot.settings = replace(self.bot.settings, support_username="HelpExample")
        self.bot.home(200)
        buttons = self.telegram.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertFalse(any("url" in button for row in buttons for button in row))  # it shows the name, no jump
        self.assertIn("support", [button.get("callback_data") for row in buttons for button in row])
        self.bot.callback({"id": "q", "from": {"id": 200}, "message": {"chat": {"id": 200}, "message_id": 1}, "data": "support"})
        self.assertIn("Hỗ trợ nhanh:\n\n✈️ Telegram: @HelpExample", self.telegram.sent("sendMessage")[-1]["text"])

    def test_last_code_reserved_once_and_late_payment_refunded(self):
        self.stock()
        first_order = self.buy(200)
        second_order = self.buy(201)
        self.assertTrue(self.checkout(200, first_order))
        self.assertEqual(self.store.product("mau")["stock"], 0)
        self.assertFalse(self.checkout(201, second_order))

        created = self.store.order(first_order)["created"]
        later = created + RESERVATION_SECONDS + 2
        with patch("app.services.shop.time", return_value=later):
            self.assertEqual(self.store.product("mau")["stock"], 1)
            self.assertTrue(self.checkout(201, second_order))
            self.pay(201, second_order, "charge-on-time")
            self.pay(200, first_order, "charge-late")
            self.assertTrue(self.bot.process_payment_work())
            self.assertTrue(self.bot.process_payment_work())
            self.assertTrue(self.bot.process_payment_work())
        self.assertEqual(self.telegram.sent("refundStarPayment"), [
            {"user_id": 200, "telegram_payment_charge_id": "charge-late"},
        ])
        self.assertEqual(self.store.purchases(200)[0]["status"], "refunded")
        self.assertEqual(self.store.purchases(201)[0]["content"], "DEMO<&>")
        self.assertEqual(self.store.product("mau")["stock"], 0)

    def test_delivery_survives_restart_after_telegram_error(self):
        self.stock()
        order = self.buy(200)
        self.assertTrue(self.checkout(200, order))
        self.pay(200, order, "charge-persisted")
        self.telegram.fail = "sendMessage"
        with self.assertLogs("shop", level="WARNING"):
            self.assertTrue(self.bot.process_payment_work())
        self.assertFalse(self.bot.process_payment_work())

        reopened_store = ShopStore(self.path)
        self.addCleanup(reopened_store.close)
        restarted_api = FakeTelegram()
        restarted = ShopBot(restarted_api, reopened_store, self.bot.settings, self.bot.username)
        delay = self.store.order(order)["created"] + 90
        with patch("app.services.shop.time", return_value=delay):
            self.assertTrue(restarted.process_payment_work())
            self.assertFalse(restarted.process_payment_work())
        self.assertIn("DEMO&lt;&amp;&gt;", restarted_api.sent("sendMessage")[-1]["text"])


if __name__ == "__main__":
    unittest.main()
