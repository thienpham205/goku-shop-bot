"""A shop's Global bot: same products, stock and orders as its Vietnam bot, but USDT prices and wallets."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from app.bot.handlers import ShopBot
from app.config import Settings
from app.services.payments.binance import BinanceTopups
from app.services.payments.sepay_orders import BankOrders
from app.services.shop import GLOBAL_BOT, ShopStore
from app.services.supplier import OWN_PREFIX, Fulfillment, source_ref
from tests.test_shop_tools import ReplyingTelegram
from tests.test_wallet import InlineExecutor

RATE = 25_000


class GlobalBotTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "shop.sqlite3"
        sync = SimpleNamespace(catalog=SimpleNamespace(load=lambda: (1, [])))
        binance = BinanceTopups("fake-key", "fake-secret", "12345678", True, RATE)
        self.bots = {}
        for region in ("vn", "global"):
            store = ShopStore(path)  # each bot opens the shared shop database itself
            self.addCleanup(store.close)
            if region == "global":
                store.default_language = "en"
            orders = BankOrders(store, *(("usdt", RATE) if region == "global" else ()))
            settings = Settings("test", frozenset({100}), "Shop", None, "", True, supplier_key="mock", binance=binance, region=region)
            self.bots[region] = ShopBot(ReplyingTelegram(), store, settings, "ExampleBot", sync,
                                        executor=InlineExecutor(), bank_orders=orders)
        self.vn, self.world = self.bots["vn"], self.bots["global"]
        self.vn.store.upsert_product("nf", "Netflix 1 tháng", 50_000)
        self.vn.store.add_stock("nf", ["acc1|pw1", "acc2|pw2"])

    def product(self, bot):
        return next(item for item, _ in bot.source_stock()[1] if item.product_id == OWN_PREFIX + "nf")

    def fund(self, buyer, usdt_units):
        orders = self.world.bank_orders
        row = orders.create_crypto_topup(buyer, usdt_units, "binance_pay", "12345678", RATE)
        orders.record_topup(row["code"], (f"tx-{row['code']}", 0, row["created"]), channel="binance_pay")

    def click(self, bot, value, buyer=300):
        bot.callback({"id": "click", "from": {"id": buyer}, "data": value,
                      "message": {"chat": {"id": buyer, "type": "private"}, "message_id": 12}})

    def test_gemini_logo_and_quantity_selection_in_both_shops(self):
        products = (("api50", "Gemini API 50$", 145_000), ("api30", "Gemini API 30$", 120_000),
                    ("veo", "VEO3 45000 Credits 1M", 118_000))
        for sku, name, price in products:
            self.vn.store.upsert_product(sku, name, price)
            self.vn.store.add_stock(sku, ["sample"])
            reference = source_ref(OWN_PREFIX + sku)
            for region, bot in self.bots.items():
                with self.subTest(region=region, sku=sku):
                    bot.brand_icons = {"gemini": "5436264767973014496"}
                    self.click(bot, f"si:{reference}:sl:b:0:0:gemini")
                    card = bot.api.sent("editMessageText")[-1]
                    self.assertIn('<tg-emoji emoji-id="5436264767973014496">🤖</tg-emoji>', card["text"])
                    choice = card["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                    self.assertEqual(choice, f"pn:{reference}:1")
                    self.click(bot, choice)
                    options = bot.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
                    self.assertTrue(any(row[0]["callback_data"].startswith("pw:") for row in options))

    def test_prices_convert_at_the_rate_unless_the_shop_sets_a_usdt_price(self):
        orders = self.world.bank_orders
        self.assertEqual(self.vn.bank_orders.price(self.product(self.vn)), 50_000)
        self.assertEqual(orders.price(self.product(self.world)), 200)  # 50.000 đ at 25.000 đ/USDT = 2.00 USDT
        self.vn.store.upsert_product("nf", "Netflix 1 tháng", 52_000)
        self.assertEqual(orders.price(self.product(self.world)), 208)  # rounded up: never under the VND price
        orders.save_offer(OWN_PREFIX + "nf", 52_000, None, usdt_price=150)
        self.assertEqual(orders.price(self.product(self.world)), 150)
        self.assertEqual(self.vn.bank_orders.price(self.product(self.vn)), 52_000)  # the Vietnam bot ignores it
        orders.rate = 0
        self.assertIsNone(BankOrders(self.world.store, "usdt", 0).price(self.product(self.world)))

    def test_each_bot_announces_new_stock_in_its_currency(self):
        self.vn.store.remember_customer({"id": 300, "first_name": "An"})
        self.vn.store.remember_customer({"id": 301, "first_name": "Ben"}, GLOBAL_BOT)
        self.vn.store.save_settings({"restock_notice": 1})
        self.vn.process_shop_extras()
        self.vn.store.add_stock("nf", ["acc3|pw3"])
        self.vn.extras_at = 0
        self.vn.process_shop_extras()
        for bot, buyer, price in ((self.vn, 300, "Giá: 50.000 ₫"), (self.world, 301, "Price: 2.00 USDT")):
            while bot.process_broadcast():
                pass
            sent, = bot.api.sent("sendMessage")
            self.assertEqual(sent["chat_id"], buyer)
            self.assertIn(price, sent["text"])
        with self.vn.store.db:
            self.vn.store.db.execute("UPDATE broadcasts SET state='sending', cursor=0, created=created-4000")
        self.world.process_broadcast()  # the Global bot was off for an hour: old news is dropped
        self.assertEqual((len(self.world.api.sent("sendMessage")), self.world.store.broadcast_work(GLOBAL_BOT)), (1, None))

    def test_each_bot_shows_only_its_own_top_ups_and_language(self):
        self.vn.wallet(300)
        self.world.wallet(300)
        vn_menu = str(self.vn.api.sent("sendMessage")[-1]["reply_markup"])
        world_menu = str(self.world.api.sent("sendMessage")[-1]["reply_markup"])
        self.assertIn("'topup'", vn_menu)
        self.assertNotIn("bt:", vn_menu)
        self.assertIn("bt:binance_pay", world_menu)
        self.assertIn("bt:binance_bep20", world_menu)
        self.assertNotIn("'topup'", world_menu)
        self.assertEqual((self.vn.store.language(300), self.world.store.language(300)), ("vi", "en"))
        self.assertIn("0.00 USDT", self.world.api.sent("sendMessage")[-1]["text"])

    def test_a_global_order_is_paid_in_usdt_and_handled_only_by_the_global_bot(self):
        self.fund(300, 5_000_000)
        orders = self.world.bank_orders
        self.assertEqual((orders.balance(300), self.vn.bank_orders.balance(300)), (500, 0))  # separate wallets
        reference = source_ref(OWN_PREFIX + "nf")
        self.world.source_detail(300, reference)
        buttons = str(self.world.api.sent("sendMessage")[-1]["reply_markup"])
        self.assertIn(f"pn:{reference}:1", buttons)
        self.click(self.world, f"pn:{reference}:1")
        buttons = self.world.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([row[0]["callback_data"][:3] for row in buttons], ["pw:", "sq:"])  # no bank transfer on the Global bot
        self.click(self.world, buttons[0][0]["callback_data"])
        order = self.world.store.db.execute("SELECT * FROM bank_orders").fetchone()
        self.assertEqual((order["currency"], order["charged"], order["amount"], order["state"]), ("usdt", 200, 50_000, "paid"))
        self.assertEqual(orders.balance(300), 300)

        self.vn.process_bank_work()  # the Vietnam bot leaves it alone
        self.assertEqual(orders.get(order["code"], 300)["state"], "paid")
        self.world.process_bank_work()
        self.assertEqual(orders.get(order["code"], 300)["delivery"], "acc1|pw1")
        self.world.process_bank_work()
        self.vn.process_bank_work()
        self.assertFalse(any(params.get("chat_id") == 300 and "acc1" in params.get("text", "")
                             for params in self.vn.api.sent("sendMessage")))
        self.assertTrue(any("acc1|pw1" in params.get("text", "") for params in self.world.api.sent("sendMessage")))

    def test_a_refund_goes_back_in_the_currency_paid(self):
        self.fund(300, 5_000_000)
        orders = self.world.bank_orders
        status, order = orders.create_wallet_order(300, self.product(self.world), 200, None)
        self.assertEqual(status, "created")
        orders.finish(orders.next_job(), Fulfillment("rejected"))
        self.assertEqual(orders.get(order["code"], 300)["state"], "refunded")
        self.assertEqual((orders.balance(300), self.vn.bank_orders.balance(300)), (500, 0))
        self.assertIsNone(self.vn.bank_orders.notice())
        self.assertEqual(orders.notice()["code"], order["code"])

    def test_vietnam_bot_keeps_its_bank_payments(self):
        reference = source_ref(OWN_PREFIX + "nf")
        self.vn.source_detail(300, reference)
        self.vn.settings = replace(self.vn.settings, bank_webhook=True, qr_account="0000000000", qr_bank="VietinBank")
        self.click(self.vn, f"pn:{reference}:1")
        self.assertIn("'pb:", str(self.vn.api.sent("sendMessage")[-1]["reply_markup"]))

    def test_english_buyers_read_english_and_the_order_keeps_the_original(self):
        words = {"Netflix 1 tháng": "Netflix 1 month", "Không đổi mật khẩu": "Do not change the password", "Mở app": "Open the app"}
        seen = []
        fake = SimpleNamespace(english=lambda text: seen.append(text) or words.get(text, text))
        self.vn.translations = self.world.translations = fake
        self.vn.store.upsert_product("nf", "Netflix 1 tháng", 50_000)
        self.vn.store.set_details("nf", "", "Không đổi mật khẩu", "Mở app")
        self.world.process_translations()
        self.assertLessEqual(set(words), set(seen))
        reference = source_ref(OWN_PREFIX + "nf")
        self.fund(300, 5_000_000)
        self.world.source_listing(300, "t", "all")
        self.assertIn("Netflix 1 month | ", str(self.world.api.sent("sendMessage")[-1]["reply_markup"]))
        self.world.source_listing(300, "q", "month")
        self.assertIn("Netflix 1 month | ", str(self.world.api.sent("sendMessage")[-1]["reply_markup"]))
        self.world.source_detail(300, reference)
        self.assertIn("Do not change the password", self.world.api.sent("sendMessage")[-1]["text"])
        self.click(self.world, f"pn:{reference}:1")
        token = self.world.purchase_drafts[300].token
        self.click(self.world, f"pw:{token}")
        code = self.world.bank_orders.activity(300)[0]["code"]
        self.world.process_bank_work()
        self.world.bank_order_status(300, code)
        sent = [message["text"] for message in self.world.api.sent("sendMessage")]
        self.assertIn("Open the app", sent[-1])
        self.assertIn("Netflix 1 month", sent[-2])
        self.assertIn("acc1|pw1", sent[-2])
        self.assertFalse([text for text in seen if "acc1" in text])  # an account never goes to the translator
        self.assertEqual(self.world.bank_orders.get(code, 300)["title"], "Netflix 1 tháng")
        self.vn.source_detail(300, reference)  # this buyer has not chosen a language: the Vietnam bot stays Vietnamese
        self.assertIn("Không đổi mật khẩu", self.vn.api.sent("sendMessage")[-1]["text"])
