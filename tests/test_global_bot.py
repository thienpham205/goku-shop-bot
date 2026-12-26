"""A shop's Global bot: same products, stock and orders as its Vietnam bot, but USDT prices and wallets."""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app.bot.handlers import ShopBot
from app.config import Settings
from app.services.payments.binance import BinanceTopups
from app.services.payments.sepay_orders import DIRECT_SECONDS, BankOrders
from app.services.shop import GLOBAL_BOT, ShopStore
from app.services.supplier import OWN_PREFIX, CatalogError, Fulfillment, source_ref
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
        self.assertEqual([row[0]["callback_data"][:3] for row in buttons], ["px:", "px:", "pw:", "sq:"])  # no bank transfer on the Global bot
        self.click(self.world, buttons[2][0]["callback_data"])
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

    def quote(self, action, message=12, buyer=300):
        """Press a direct payment button; returns the payment the bot asked for."""
        with patch.object(BinanceTopups, "destination", return_value=("12345678", 0)):
            self.world.callback({"id": "click", "from": {"id": buyer}, "data": action,
                                 "message": {"chat": {"id": buyer, "type": "private"}, "message_id": message}})
        return self.world.store.db.execute("SELECT * FROM wallet_topups ORDER BY rowid DESC LIMIT 1").fetchone()

    def pay(self, row, after=0):
        self.world.bank_orders.record_topup(row["code"], (f"tx-{row['code']}", row["crypto_units"], row["created"] + after),
                                            channel=row["channel"])
        with patch("app.bot.handlers.binance_transfer_for", return_value=None):
            for _ in range(3):
                self.world.process_bank_work()

    def choose(self, quantity=1, channel="binance_pay"):
        self.click(self.world, f"pn:{source_ref(OWN_PREFIX + 'nf')}:{quantity}")
        return f"px:{channel}:{self.world.purchase_drafts[300].token}"

    def orders(self):
        return self.world.store.db.execute("SELECT * FROM bank_orders ORDER BY rowid").fetchall()

    def test_a_direct_payment_buys_without_a_top_up(self):
        self.vn.store.save_settings({"topup_bonus_percent": 50})
        orders = self.world.bank_orders
        action = self.choose(2)
        row = self.quote(action)
        self.assertEqual((row["channel"], row["crypto_units"] // 10_000), ("binance_pay", 400))
        asked = self.world.api.sent("sendMessage")[-1]["text"]
        self.assertIn("Netflix 1 tháng × 2", asked)
        self.assertEqual(self.quote(action)["code"], row["code"])  # pressed twice, still one payment
        self.assertNotEqual(orders.create_crypto_topup(300, 4_000_000, "binance_pay", "12345678", RATE)["code"], row["code"])
        self.assertEqual(self.orders(), [])
        self.pay(row)
        order, = self.orders()
        self.assertEqual((order["state"], order["charged"], order["delivery"]), ("fulfilled", 400, "acc1|pw1\nacc2|pw2"))
        self.assertEqual(orders.balance(300), 0)  # no top-up bonus, nothing left over
        sent = str(self.world.api.sent("sendMessage"))
        self.assertIn("Received 4.00 USDT", sent)
        self.assertIn("acc2|pw2", sent)

    def test_the_buyer_sees_at_once_that_a_payment_is_being_made(self):
        action = self.choose()
        before = len(self.world.api.calls)
        self.quote(action)
        made = [(name, params) for name, params in self.world.api.calls[before:] if name != "answerCallbackQuery"]
        self.assertEqual([name for name, _ in made], ["sendMessage", "sendMessage", "deleteMessage"])
        self.assertIn("Creating your payment", made[0][1]["text"])
        self.assertIn("Pay with Binance Pay", made[1][1]["text"])
        note = next(number for number, (_, params) in enumerate(self.world.api.calls, 1) if params is made[0][1])
        self.assertEqual(made[2][1]["message_id"], note)

    def test_a_source_that_does_not_answer_is_asked_again(self):
        product = replace(self.product(self.world), product_id="src")
        self.world.settings = replace(self.world.settings, test=False)
        self.world.sync.checkout_snapshot = lambda: None
        self.world.source_stock = lambda snapshot=None: (None, [(product, 2)])
        self.click(self.world, f"pn:{source_ref('src')}:1")
        action = f"px:binance_pay:{self.world.purchase_drafts[300].token}"
        lost = CatalogError("lost")
        with patch("app.bot.handlers.fetch_balance", side_effect=[lost, 100_000]):
            row = self.quote(action)  # one lost answer is not the buyer's concern
        self.assertIsNotNone(row)
        with patch("app.bot.handlers.fetch_balance", side_effect=lost) as fetch:
            self.click(self.world, action)
            self.assertIn("about 10 seconds", self.world.api.sent("sendMessage")[-1]["text"])
            self.assertEqual(fetch.call_count, 2)
            self.pay(row)  # the money is here but the source does not answer: the order waits, nothing is said yet
            self.assertEqual((self.orders(), self.world.bank_orders.topup(row["code"], 300)["notified"]), ([], 0))
            self.assertNotIn(row["code"], self.world.api.sent("sendMessage")[-1]["text"])
        self.world.balance_retry_after = 0
        with patch("app.bot.handlers.fetch_balance", return_value=100_000):
            self.world.buy_paid(self.world.bank_orders.topup(row["code"], 300))
        self.assertEqual([order["state"] for order in self.orders()], ["paid"])

    def test_one_checkout_paid_twice_buys_once(self):
        action = self.choose()
        first, second = self.quote(action), self.quote(action.replace("binance_pay", "binance_bep20"))
        self.assertEqual(second["channel"], "binance_bep20")
        self.pay(first)
        self.pay(second)
        self.assertEqual(len(self.orders()), 1)
        self.assertEqual(self.world.bank_orders.balance(300), 200)
        self.assertIn(second["code"], self.world.api.sent("sendMessage")[-1]["text"])

    def test_a_direct_payment_that_cannot_buy_stays_in_the_wallet(self):
        orders = self.world.bank_orders
        sold_out, repriced, late = self.quote(self.choose(2)), self.quote(self.choose(), 13), self.quote(self.choose(), 14)
        self.pay(late, DIRECT_SECONDS)
        self.vn.store.upsert_product("nf", "Netflix 1 tháng", 60_000)
        self.pay(repriced)
        self.assertIn("price has changed", str(self.world.api.sent("sendMessage")[-2]["text"]))
        self.vn.store.upsert_product("nf", "Netflix 1 tháng", 50_000)
        self.vn.bank_orders.save_offer(OWN_PREFIX + "nf", 50_000, 1)
        self.pay(sold_out)
        self.assertEqual(self.orders(), [])
        self.assertEqual(orders.balance(300), 800)
        self.assertIn("8.00 USDT", self.world.api.sent("sendMessage")[-1]["text"])

    def test_no_direct_payment_is_asked_for_what_cannot_be_sold(self):
        action = self.choose(2)
        self.vn.bank_orders.save_offer(OWN_PREFIX + "nf", 50_000, 1)
        self.assertIsNone(self.quote(action))
        self.click(self.vn, f"pn:{source_ref(OWN_PREFIX + 'nf')}:1")
        self.assertNotIn("px:", str(self.vn.api.sent("sendMessage")[-1]["reply_markup"]))
        self.vn.source_invoice(300, source_ref(OWN_PREFIX + "nf"), method="binance_pay", price=50_000, quantity=1, inputs={})
        self.assertIsNone(self.world.store.db.execute("SELECT * FROM wallet_topups").fetchone())

    def test_slots_for_several_emails_are_paid_directly_at_once(self):
        self.vn.store.set_kind("nf", "slot")
        reference = source_ref(OWN_PREFIX + "nf")
        self.click(self.world, f"sq:{reference}")
        self.world.accept_slot_emails(300, self.world.purchase_drafts[300], "a@example.com b@example.com")
        row = self.quote(f"px:binance_pay:{self.world.purchase_drafts[300].token}")
        self.assertEqual(row["crypto_units"] // 10_000, 400)
        self.pay(row)
        self.assertEqual([json.loads(order["purchase_data"])["customer_email"] for order in self.orders()],
                         ["a@example.com", "b@example.com"])
        self.assertEqual(self.world.bank_orders.balance(300), 0)

    def test_a_product_that_asks_for_details_is_paid_directly_after_them(self):
        product = replace(self.product(self.world), product_id="up", group="upgrade_account", available=5,
                          purchase_requirements={"customerAccounts": True})
        self.world.source_stock = lambda snapshot=None: (None, [(product, 5)])
        self.world.sync.checkout_snapshot = lambda: None
        reference = source_ref("up")
        self.click(self.world, f"sc:{reference}")
        buttons = self.world.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["callback_data"], f"qx:binance_pay:{reference}:200:12")
        self.assertLessEqual(len(f"qx:binance_bep20:{reference}:99999999:9999999999"), 64)
        self.click(self.world, buttons[0][0]["callback_data"])
        draft = self.world.purchase_drafts[300]
        self.world.accept_purchase_input(300, draft, "my-account")
        self.assertIn("Confirm payment", str(self.world.api.sent("sendMessage")[-1]["reply_markup"]))
        row = self.quote(f"pc:{draft.token}")
        self.world.bank_orders.record_topup(row["code"], ("tx", row["crypto_units"], row["created"]), channel="binance_pay")
        self.world.buy_paid(self.world.bank_orders.topup_notice())
        order, = self.orders()
        self.assertEqual((json.loads(order["purchase_data"])["customer_accounts"], order["state"]), (["my-account"], "paid"))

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
