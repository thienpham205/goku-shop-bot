from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.bot.handlers import CatalogSync, ShopBot
from app.config import Settings
from app.services.payments.sepay_orders import (
    FULFILL_GIVE_UP_SECONDS, QUOTE_SECONDS, VN_TIME, BankOrders, SupplierFundsUnavailable,
)
from app.services.shop import ShopStore
from app.services.supplier import AWAITING_SUPPLIER_FUNDS, GGPAY_PRODUCT_ID, Fulfillment, SupplierProduct, source_ref
from tests.test_shop import FakeTelegram


class InlineExecutor:
    def submit(self, fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future


class WalletTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "shop.sqlite3"
        self.store = ShopStore(self.path)
        self.addCleanup(self.store.close)
        self.orders = BankOrders(self.store)
        self.product = SupplierProduct("gpt1", "Gói GPT", "account", "40000", "VND", 3, "")
        self.payments = []
        self.sepay = SimpleNamespace(ready=True, transactions=lambda **kwargs: self.payments)
        self.api = FakeTelegram()
        settings = Settings("test", frozenset({100}), "Tiệm", None, "", True,
                            supplier_key="mock", sepay=self.sepay,
                            qr_account="0000000000", qr_bank="VietinBank", qr_prefix="SEVQR")
        sync = SimpleNamespace(catalog=SimpleNamespace(load=lambda: (1, [self.product])))
        self.bot = ShopBot(self.api, self.store, settings, "ExampleBot", sync,
                           executor=InlineExecutor(), bank_orders=self.orders)

    def message(self, text, buyer=200):
        self.bot.update({"message": {"chat":{"id":buyer, "type":"private"}, "text":text}})

    def click(self, value, buyer=200, message_id=12):
        self.bot.callback({"id":"click", "from":{"id":buyer}, "data":value,
                           "message":{"chat":{"id":buyer, "type":"private"}, "message_id":message_id}})

    def purchase_reply(self, text, prompt_id):
        self.bot.update({"message": {"chat": {"id": 200, "type": "private"}, "text": text,
                                    "reply_to_message": {"message_id": prompt_id,
                                                         "from": {"is_bot": True, "username": "ExampleBot"}}}})

    @patch("app.bot.handlers.fetch_balance", return_value=10_000)
    @patch("app.bot.handlers.fetch_qr_image")
    def test_supplier_shortage_stops_both_customer_payment_methods(self, qr, _):
        self.bot.settings = replace(self.bot.settings, test=False)
        self.bot.sync.checkout_snapshot = self.bot.sync.catalog.load
        deposit = self.orders.create_topup(200, 90_000)
        self.orders.record_topup(deposit["code"], ("funds-test", 90_000, deposit["created"]))
        ref = source_ref(self.product.product_id)
        for action in ("qp", "wp"):
            self.click(f"{action}:{ref}:40000")
            self.assertIn("tạm dừng nhận thanh toán", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(200), 90_000)
        self.assertFalse(self.orders.history(200))
        qr.assert_not_called()

    def test_open_qr_reserves_supplier_funds_and_rejected_bank_order_refunds_wallet(self):
        order = self.orders.create(200, self.product, supplier_balance=50_000)
        self.assertIsNotNone(order)
        with self.assertRaises(SupplierFundsUnavailable):
            self.orders.create(201, self.product, supplier_balance=50_000)
        self.orders.record_transfer(order["code"], ("paid-order", 40_000, order["created"]))
        job = self.orders.next_job()
        self.orders.finish(job, Fulfillment("rejected"))
        self.orders.finish(job, Fulfillment("rejected"))  # a repeated result must not refund twice
        self.bot.bank_order_status(200, order["code"])
        self.assertIn("Đã hoàn ví", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(200), 40_000)
        self.assertIsNotNone(self.orders.create(201, self.product, supplier_balance=50_000))

    def test_requeue_only_reconciled_bank_payment(self):
        order = self.orders.create(200, self.product)
        transfer = ("verified-transfer", 40_000, order["created"])
        self.orders.record_transfer(order["code"], transfer)
        original_job = self.orders.next_job()
        # The supplier stayed unreachable past the retry window, so an operator has to look at it.
        self.store.db.execute("UPDATE bank_orders SET confirmed_at=confirmed_at-?, checked_after=0",
                              (FULFILL_GIVE_UP_SECONDS + 1,))
        self.store.db.commit()
        self.assertIsNone(self.orders.next_job())
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "review")
        self.assertFalse(self.orders.queue_verified_bank_order(order["code"], ("other-transfer", *transfer[1:])))
        self.assertTrue(self.orders.queue_verified_bank_order(order["code"], transfer))
        job = self.orders.next_job()
        self.assertEqual(job["state"], AWAITING_SUPPLIER_FUNDS)
        self.assertEqual(job["order_id"], original_job["order_id"])
        self.orders.finish(job, Fulfillment("fulfilled", "fixture-delivery", "PROVIDER123"))
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "fulfilled")
        self.assertEqual(self.orders.notice()["code"], order["code"])

    def test_shop_hands_over_a_review_order(self):
        order = self.orders.create(200, self.product)
        self.orders.record_transfer(order["code"], ("verified-transfer", 40_000, order["created"]))
        self.orders.finish(self.orders.next_job(), Fulfillment("review", provider_code="SOURCE123"))  # taken, no accounts
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "review")
        self.assertTrue(self.orders.complete_manual(order["code"], "acc|pw"))
        self.assertFalse(self.orders.complete_manual(order["code"], "lần hai"))
        self.assertEqual(self.orders.get(order["code"], 200)["delivery"], "acc|pw")
        self.assertEqual(self.orders.notice()["code"], order["code"])

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_ggpay_public_flow_uses_selected_quantity_in_both_payment_methods(self, fetch):
        self.product = replace(self.product, product_id=GGPAY_PRODUCT_ID, amount="200000", available=5)
        ref = source_ref(self.product.product_id)
        deposit = self.orders.create_topup(200, 900_000)
        self.orders.record_topup(deposit["code"], ("ggpay-test", 900_000, deposit["created"]))
        original_send = self.bot.send

        def send(*args, **kwargs):
            original_send(*args, **kwargs)
            return {"message_id": 100 + len(self.api.sent("sendMessage"))}

        def payment_buttons():
            rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
            return [row[0]["callback_data"] for row in rows]

        with patch.object(self.bot, "send", side_effect=send):
            self.click(f"si:{ref}:sl:t:0:0:all")
            card = self.api.sent("editMessageText")[-1]
            self.assertIn("nhập số lượng muốn mua (1-5)", card["text"])
            self.assertEqual([entry["text"] for entry in card["reply_markup"]["inline_keyboard"][0]], ["1", "2", "3", "5"])
            self.message("bao giờ có hàng")  # not an answer to the card
            self.assertIn("/shop", self.api.sent("sendMessage")[-1]["text"])
            self.message("6")
            self.assertIn("Nhập một số nguyên từ 1 đến 5", self.api.sent("sendMessage")[-1]["text"])
            self.message("3")
            self.assertIn("600.000 ₫", self.api.sent("sendMessage")[-1]["text"])
            self.assertFalse(self.orders.history(200))
            bank, wallet, change = payment_buttons()
            self.click(bank, message_id=103)
            bank_order, = self.orders.history(200)
            self.assertEqual(bank_order["quantity"], 3)
            self.assertEqual(json.loads(bank_order["purchase_data"]), {"quantity": 3})
            self.assertEqual(parse_qs(urlsplit(fetch.call_args.args[0]).query)["amount"], ["600000"])
            self.click(wallet, message_id=103)
            self.assertEqual(self.orders.balance(200), 900_000)

            self.click(change)
            self.message("2")
            _, wallet, _ = payment_buttons()
            self.product = replace(self.product, available=1)
            self.click(wallet, message_id=107)
            self.assertIn("chỉ còn 1", self.api.sent("sendMessage")[-1]["text"])
            self.assertEqual(self.orders.balance(200), 900_000)
            self.product = replace(self.product, available=5)
            self.click(wallet, message_id=107)
            self.click(wallet, message_id=107)
        self.assertEqual(self.orders.balance(200), 500_000)
        orders = {order["quantity"]: order for order in self.orders.history(200)}
        self.assertEqual(orders[2]["amount"], 400_000)
        self.assertEqual(orders[2]["state"], "paid")
        self.assertEqual(len(self.orders.history(200)), 2)
        self.bot.bank_order_status(200, orders[3]["code"])
        self.assertTrue(self.api.sent("sendPhoto"))
        # a screenshot is refused while any protected message is in view, so nothing on the way to paying may be one
        self.assertFalse([params for _, params in self.api.calls if params.get("protect_content")])
        self.orders.finish(self.orders.next_job(), Fulfillment("fulfilled", "acc|pw", "S-1"))
        self.bot.bank_order_status(200, orders[2]["code"])
        self.assertTrue(self.api.sent("sendMessage")[-1]["protect_content"])

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_upgrade_button_collects_identifier_and_quotes_exact_bank_price(self, fetch):
        self.product = replace(self.product, name="Locket Gold", group="upgrade_account", amount="60000",
                               purchase_requirements={"customerAccounts": True})
        original_send = self.bot.send

        def send(*args, **kwargs):
            original_send(*args, **kwargs)
            return {"message_id": 25 + len(self.api.sent("sendMessage"))}

        with patch.object(self.bot, "send", side_effect=send):
            self.bot.source_detail(200, source_ref(self.product.product_id))
            card = self.api.sent("sendMessage")[-1]
            bank, wallet, *_ = card["reply_markup"]["inline_keyboard"]
            self.assertIn("60.000 ₫", bank[0]["text"])
            self.assertIn("Mua qua ví", wallet[0]["text"])
            self.click(bank[0]["callback_data"])
            self.assertIn("mã định danh", self.api.sent("sendMessage")[-1]["text"])
            self.assertFalse(self.orders.history(200))
            self.purchase_reply("https://example.test/invite/abc", 28)  # 27 said the payment was being made
            confirmation = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertFalse(self.api.sent("sendPhoto"))
            self.click(confirmation, message_id=28)
        order, = self.orders.history(200)
        self.assertEqual(json.loads(order["purchase_data"]), {"quantity": 1, "customer_accounts": ["https://example.test/invite/abc"]})
        self.assertEqual(parse_qs(urlsplit(fetch.call_args.args[0]).query)["amount"], ["60000"])

    def test_gemini_featured_slots_and_google_one_are_listed_once(self):
        names = [
            "🔥GEMINI API 50$ 1 tháng bhf", "🔥GEMINI API 30$ 1 tháng bhf",
            "CDK Slot Gemini Pro 5TB chính chủ 1 Năm BHF",
            "💗Slot Gemini Pro (Có model bậc cao) 3 tháng BHF",
            "💗Slot Gemini Pro (Có model bậc cao) 6 tháng BHF",
            "💗Slot Gemini Pro+ 5TB Drive 12 Tháng - BH 24H",
            "💗Slot Gemini Pro (Có model bậc cao) 1 tháng BHF",
            "💗Slot add family Gemini Pro Fulll model 3 tháng BH 24H",
            "Google One 100GB 1 slot A 1 năm BHF",
        ]
        products = [replace(self.product, product_id=str(i), name=name,
                            available=None if 3 <= i <= 7 else 2)
                    for i, name in enumerate(names)]
        extra = replace(self.product, name="Gemini Extra")
        sold_out = replace(extra, product_id="empty", available=0)
        self.bot.sync.catalog.load = lambda: (1, [extra, sold_out, *reversed(products)])

        def listing(view, key):
            self.bot.source_listing(200, view, key)
            rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
            return [row[0] for row in rows if row[0]["callback_data"].startswith("si:")]

        buttons = listing("b", "gemini")
        self.assertEqual([b["callback_data"].split(":")[1] for b in buttons],
                         [source_ref(p.product_id) for p in [*products, extra]])
        self.assertEqual(sum("∞" in b["text"] for b in buttons), 5)
        self.assertIn("3 tháng", buttons[3]["text"])
        self.assertIn("6 tháng", buttons[4]["text"])
        self.assertEqual(len(listing("b", "google_one")), 1)
        self.assertEqual(len(listing("t", "all")), 10)

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_unlimited_slot_qr_and_wallet_respect_email_and_local_cap(self, qr):
        self.product = replace(self.product, group="slot", available=None,
                               purchase_requirements={"quantityFixed": 1, "customerEmail": True})
        ref = source_ref(self.product.product_id)
        self.bot.source_detail(200, ref)
        card, prompt = self.api.sent("sendMessage")[-2:]
        self.assertIn("∞ slot", card["text"])
        self.assertIn("mỗi dòng 1 email", prompt["text"])
        with patch.object(self.bot, "send", return_value={"message_id": 41}):
            self.click(f"qp:{ref}:40000")
        self.assertFalse(self.orders.history(200))
        self.purchase_reply("buyer@example.test", 41)
        confirm = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]
        self.click(confirm["callback_data"], message_id=42)
        self.assertEqual(parse_qs(urlsplit(qr.call_args.args[0]).query)["amount"], ["40000"])
        order, = self.orders.history(200)
        inputs = {"customer_email": "buyer@example.test"}
        self.assertEqual(json.loads(order["purchase_data"]), {"quantity": 1, **inputs})
        self.orders.save_offer(self.product.product_id, 40000, 2)
        self.assertEqual(self.bot.source_stock()[1][0][1], 1)
        deposit = self.orders.create_topup(201, 100_000)
        self.orders.record_topup(deposit["code"], ("slot-credit", 100_000, deposit["created"]))
        buy = self.orders.create_wallet_order
        self.assertEqual(buy(201, self.product, 40000, 43, inputs=inputs)[0], "created")
        self.assertEqual(buy(201, self.product, 40000, 44, inputs=inputs)[0], "stock")
        self.assertEqual(self.orders.balance(201), 60_000)
        self.assertFalse(self.bot.source_stock()[1])
        self.assertIsNone(self.orders.create(202, self.product, inputs=inputs))

    def test_slot_wallet_requires_valid_email_before_debit(self):
        self.product = replace(self.product, name="Suất đăng ký", group="slot", purchase_requirements={"customerEmail": True})
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("slot-test", 50_000, deposit["created"]))
        reference = source_ref(self.product.product_id)
        original_send = self.bot.send

        def send(*args, **kwargs):
            original_send(*args, **kwargs)
            return {"message_id": 25 + len(self.api.sent("sendMessage"))}

        with patch.object(self.bot, "send", side_effect=send):
            self.click(f"wc:{reference}:40000")
            self.purchase_reply("wrong-email", 26)
            self.assertIn("Email chưa hợp lệ", self.api.sent("sendMessage")[-1]["text"])
            self.purchase_reply("buyer@example.test", 27)
            confirmation = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
            self.assertEqual(self.orders.balance(200), 50_000)
            self.click(confirmation, buyer=201, message_id=28)
            self.assertFalse(self.orders.history(201))
            self.click(confirmation, message_id=28)
            self.click(confirmation, message_id=28)
        order, = self.orders.history(200)
        self.assertEqual(json.loads(order["purchase_data"]), {"quantity": 1, "customer_email": "buyer@example.test"})
        self.assertEqual(self.orders.balance(200), 10_000)
        job = self.orders.next_job()
        self.orders.finish(job, Fulfillment("supplier_pending", provider_code="SLOT1234", delay=300))
        self.assertEqual(self.orders.history(200)[0]["state"], "supplier_pending")
        with self.store.db:
            self.store.db.execute("UPDATE bank_orders SET checked_after=0 WHERE code=?", (order["code"],))
        poll = self.orders.next_job()
        self.assertEqual(poll["state"], "supplier_pending")
        self.assertEqual(poll["attempts"], job["attempts"])
        self.orders.finish(poll, Fulfillment("fulfilled", provider_code="SLOT1234"))
        self.assertEqual(self.orders.history(200)[0]["state"], "fulfilled")

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_language_switch_persists_and_localizes_checkout(self, _):
        self.message("/lang")
        choices = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(choices[0][0]["text"], "✓ 🇻🇳 Tiếng Việt")
        self.click(choices[1][0]["callback_data"])
        home = self.api.sent("editMessageText")[-1]
        self.assertIn("Language set to English", home["text"])
        self.assertEqual(home["reply_markup"]["inline_keyboard"][0][0]["text"], "🛍 Shop")

        with closing(ShopStore(self.path)) as reopened:
            self.assertEqual(reopened.language(200), "en")
            self.assertEqual(reopened.language(201), "vi")
        self.message("/shop")
        self.assertIn("Choose a product", self.api.sent("sendMessage")[-1]["text"])
        self.assertNotIn("Canboso", self.api.sent("sendMessage")[-1]["text"])
        self.bot.source_detail(200, source_ref(self.product.product_id), message_id=19)
        card = self.api.sent("editMessageText")[-1]
        self.assertIn("Price: 40.000 ₫\n➕ In stock: 3 account(s)\n📊 Sold: 0", card["text"])
        with patch.object(self.bot, "source_stock", return_value=(None, [(replace(self.product, sold=5292), 3)])):
            self.bot.source_detail(200, source_ref(self.product.product_id), message_id=19)
        self.assertIn("📊 Sold: 5292 account(s)", self.api.sent("editMessageText")[-1]["text"])  # the source's own count
        self.click(card["reply_markup"]["inline_keyboard"][0][0]["callback_data"], message_id=19)
        summary = self.api.sent("sendMessage")[-1]
        self.assertIn("Wallet balance", summary["text"])
        self.click(summary["reply_markup"]["inline_keyboard"][0][0]["callback_data"], message_id=20)
        self.assertIn("Transfer reference", self.api.sent("sendPhoto")[-1]["caption"])
        self.message("/orders")
        history = self.api.sent("sendMessage")[-1]
        self.assertIn("ORDER HISTORY", history["text"])
        self.click(history["reply_markup"]["inline_keyboard"][0][0]["callback_data"])
        self.assertIn("Awaiting bank transfer", self.api.sent("sendMessage")[-1]["text"])
        self.click("lang:vi")
        self.message("/vi")
        self.assertIn("Số dư ví", self.api.sent("sendMessage")[-1]["text"])

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_localized_force_replies_work_after_language_switch(self, _):
        self.click("lang:en")
        self.click("sourcefind")
        search = self.api.sent("sendMessage")[-1]["text"]
        self.click("topup")
        topup = self.api.sent("sendMessage")[-1]["text"]
        self.assertIn("How much VND", topup)
        self.click("lang:vi")
        self.bot.topup_prompts.clear()  # A bot restart drops in-memory prompts.

        def reply(prompt, text):
            self.bot.update({"message": {"chat": {"id": 200, "type": "private"}, "text": text,
                                        "reply_to_message": {"text": prompt,
                                                             "from": {"is_bot": True, "username": "ExampleBot"}}}})

        reply(search, "GPT")
        self.assertIn("Kết quả tìm", self.api.sent("sendMessage")[-1]["text"])
        reply(topup, "50,000")
        self.assertEqual(self.orders.topups(200)[0]["amount"], 50_000)
        self.assertIn("Nạp tiền", self.api.sent("sendPhoto")[-1]["caption"])

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_wallet_topup_from_telegram_prompt_polls_and_credits_once(self, fetch):
        self.message("/vi")
        self.assertEqual(self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"][0][0]["text"], "➕ Nạp tiền")
        self.click("topup")
        self.assertTrue(self.api.sent("sendMessage")[-1]["reply_markup"]["force_reply"])
        self.message("50.500")
        photo = self.api.sent("sendPhoto")[-1]
        row = self.orders.topups(200)[0]
        params = parse_qs(urlsplit(fetch.call_args.args[0]).query)
        self.assertEqual(params["amount"], ["50500"])
        self.assertEqual(params["des"], ["SEVQR " + row["code"]])
        self.assertFalse([params for _, params in self.api.calls if params.get("protect_content")])
        self.assertEqual(self.orders.balance(200), 0)
        self.message("/nap 50000.5")
        self.assertEqual(len(self.orders.topups(200)), 1)

        self.payments.append({"id":"fixture-1", "amount_in":50_500, "code":None,
                              "transaction_content":"SEVQR " + row["code"],
                              "transaction_date":datetime.fromtimestamp(row["created"], VN_TIME).isoformat()})
        self.bot.process_bank_work()
        self.bot.process_bank_work()
        self.orders.record_topup(row["code"], ("fixture-1", 50_500, row["created"]))
        self.assertEqual(self.orders.balance(200), 50_500)
        to_buyer = [sent for sent in self.api.sent("sendMessage") if sent["chat_id"] == 200]
        self.assertIn("Đã cộng ví", to_buyer[-1]["text"])
        self.assertEqual(self.api.sent("sendMessage")[-1]["chat_id"], 200)  # the shop admin is not told of every deposit
        self.click(f"wt:{row['code']}", buyer=201)
        self.assertIn("Không tìm thấy", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(201), 0)

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_open_topup_prompt_only_captures_amounts(self, _):
        self.click("topup")
        self.message("netflix")
        self.assertNotIn("Nhập số nguyên", self.api.sent("sendMessage")[-1]["text"])
        self.assertFalse(self.orders.topups(200))
        self.message("50000")
        self.assertEqual(self.orders.topups(200)[0]["amount"], 50_000)

    def test_wrong_or_late_topups_credit_what_arrived_and_replays_do_not(self):
        wrong = self.orders.create_topup(200, 50_000)
        late = self.orders.create_topup(200, 60_000)
        valid = self.orders.create_topup(201, 70_000)
        order = self.orders.create(200, self.product)
        self.orders.record_transfer(order["code"], ("already-used", 40_000, order["created"]))
        self.orders.record_topup(valid["code"], ("already-used", 70_000, valid["created"]))
        self.orders.record_topup(wrong["code"], ("wrong", 49_000, wrong["created"]))
        self.orders.record_topup(late["code"], ("late", 60_000, late["created"] + QUOTE_SECONDS))
        self.orders.record_topup(wrong["code"], ("wrong", 49_000, wrong["created"]))
        self.assertEqual(self.orders.topup(wrong["code"], 200)["state"], "credited")
        self.assertEqual(self.orders.topup(late["code"], 200)["state"], "credited")
        self.assertEqual(self.orders.topup(valid["code"], 201)["state"], "pending")
        self.assertEqual(self.orders.balance(200), 49_000 + 60_000)
        self.assertEqual(self.orders.balance(201), 0)
        underpaid = self.orders.create(202, self.product)
        self.orders.record_transfer(underpaid["code"], ("underpaid", 30_000, underpaid["created"]))
        self.assertEqual(self.orders.get(underpaid["code"], 202)["state"], "refunded")
        self.assertEqual(self.orders.balance(202), 30_000)

    def test_supplier_cancellation_refunds_a_wallet_order_in_progress(self):
        deposit = self.orders.create_topup(200, 40_000)
        self.orders.record_topup(deposit["code"], ("deposit", 40_000, deposit["created"]))
        status, order = self.orders.create_wallet_order(200, self.product, 40_000, 77)
        self.assertEqual((status, self.orders.balance(200)), ("created", 0))
        job = self.orders.next_job()
        self.orders.finish(job, Fulfillment("supplier_pending", provider_code="C1", delay=0))
        job = self.orders.next_job()
        self.assertEqual(job["state"], "supplier_pending")
        self.orders.finish(job, Fulfillment("rejected", provider_code="C1"))
        self.assertEqual(self.orders.get(order["code"], 200)["state"], "refunded")
        self.assertEqual(self.orders.balance(200), 40_000)

    def test_unpaid_quotes_expire_after_five_minutes_and_late_transfers_go_to_wallet(self):
        self.assertEqual(QUOTE_SECONDS, 300)
        on_time = self.orders.create_topup(200, 50_000)
        late = self.orders.create_topup(201, 60_000)
        order = self.orders.create(202, self.product)
        stale = int(datetime.now().timestamp()) - QUOTE_SECONDS - 1
        self.store.db.execute("UPDATE wallet_topups SET created=?", (stale,))
        self.store.db.execute("UPDATE bank_orders SET created=?", (stale,))
        self.store.db.commit()
        live = self.orders.create_topup(203, 70_000)
        job = self.orders.next_job()
        # A live quote is checked before expired ones that only wait for late money.
        self.assertEqual(job["code"], live["code"])
        for code in (on_time["code"], late["code"]):
            self.assertEqual(self.store.db.execute("SELECT state FROM wallet_topups WHERE code=?", (code,)).fetchone()[0],
                             "expired")
        self.assertEqual(self.orders.get(order["code"], 202)["state"], "expired")
        self.assertIsNone(self.orders.next_job())  # expired quotes are rechecked slowly, not every loop

        self.orders.record_topup(on_time["code"], ("in-window", 50_000, stale + 10))
        self.orders.record_topup(late["code"], ("after-window", 60_000, stale + QUOTE_SECONDS + 5))
        self.orders.record_transfer(order["code"], ("late-order", 40_000, stale + QUOTE_SECONDS + 5))
        self.assertEqual(self.orders.topup(on_time["code"], 200)["state"], "credited")
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertEqual(self.orders.topup(late["code"], 201)["state"], "credited")
        self.assertEqual(self.orders.balance(201), 60_000)
        # Too late to buy the item: the order is cancelled and the payment kept in the wallet.
        self.assertEqual(self.orders.get(order["code"], 202)["state"], "refunded")
        self.assertEqual(self.orders.balance(202), 40_000)
        self.assertEqual(self.orders.notice()["code"], order["code"])

    def test_wallet_button_debits_api_price_once_and_refunds_confirmed_rejection(self):
        self.orders.save_offer(self.product.product_id, 90_000, None)
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("fixture-2", 50_000, deposit["created"]))
        self.bot.source_detail(200, source_ref(self.product.product_id), message_id=12)
        card = self.api.sent("editMessageText")[-1]
        self.assertIn("Giá: 40.000 ₫", card["text"])
        # priced buttons of cards sent before quantities were asked still buy one
        reference = source_ref(self.product.product_id)
        bank = f"qp:{reference}:40000"
        self.click(f"wc:{reference}:40000")
        self.assertEqual(self.orders.balance(200), 50_000)
        preview = self.api.sent("sendMessage")[-1]
        confirm = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.click(confirm, message_id=13)
        self.click(confirm, message_id=13)
        self.click(bank)
        self.assertEqual(self.orders.balance(200), 10_000)
        self.assertEqual(len(self.orders.history(200)), 1)
        self.assertFalse(self.api.sent("sendPhoto"))
        job = self.orders.next_job()
        self.orders.finish(job, Fulfillment("rejected"))
        self.orders.finish(job, Fulfillment("rejected"))
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertEqual(self.orders.history(200)[0]["state"], "refunded")

    @patch("app.bot.handlers.fetch_products")
    def test_checkout_stops_before_payment_when_api_price_changes(self, fetch):
        self.bot.settings = replace(self.bot.settings, test=False)
        self.bot.sync = CatalogSync(SimpleNamespace(load=lambda: (1, [self.product]), save=lambda _: None),
                                    InlineExecutor(), "mock", 900)
        fetch.return_value = [replace(self.product, amount="41000")]
        reference = source_ref(self.product.product_id)
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("price-test", 50_000, deposit["created"]))
        self.click(f"wp:{reference}:40000:12", message_id=13)
        self.assertIn("Giá đã thay đổi", self.api.sent("sendMessage")[-1]["text"])
        self.click(f"qp:{reference}:40000")
        self.assertIn("Giá đã thay đổi", self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertFalse(self.orders.history(200))
        self.assertFalse(self.api.sent("sendPhoto"))

    @patch("app.bot.handlers.fetch_qr_image", return_value=b"png")
    def test_bank_checkout_uses_api_price_and_links_to_product(self, fetch):
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("qr-test", 50_000, deposit["created"]))
        reference = source_ref(self.product.product_id)
        self.click(f"qp:{reference}:40000")
        self.assertEqual(parse_qs(urlsplit(fetch.call_args.args[0]).query)["amount"], ["40000"])
        self.click(f"wp:{reference}:40000:12", message_id=13)
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertEqual(len(self.orders.history(200)), 1)

        # The same catalog message can be edited to display a different product.
        self.product = replace(self.product, product_id="gpt2", amount="20000")
        self.click(f"wp:{source_ref(self.product.product_id)}:20000:12", message_id=14)
        self.assertEqual(self.orders.balance(200), 30_000)
        self.assertEqual(len(self.orders.history(200)), 2)

    def test_concurrent_checkouts_cannot_spend_same_balance(self):
        row = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(row["code"], ("fixture-3", 50_000, row["created"]))
        gate = Barrier(2)

        def purchase(message_id):
            with closing(ShopStore(self.path)) as store:
                orders = BankOrders(store)
                gate.wait(timeout=4)
                return orders.create_wallet_order(200, self.product, 40_000, message_id)[0]

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(purchase, [21,22]))
        self.assertCountEqual(statuses, ["created", "balance"])
        self.assertEqual(self.orders.balance(200), 10_000)

    def test_existing_ledger_migration_preserves_balance(self):
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("old-ledger", 50_000, deposit["created"]))
        self.store.db.executescript("""
            ALTER TABLE wallet_ledger RENAME TO temporary_ledger;
            CREATE TABLE wallet_ledger (
                id INTEGER PRIMARY KEY, buyer INTEGER NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('topup','purchase','refund')),
                reference TEXT NOT NULL, delta INTEGER NOT NULL, created INTEGER NOT NULL,
                UNIQUE(kind, reference)
            );
            INSERT INTO wallet_ledger SELECT id, buyer, kind, reference, delta, created FROM temporary_ledger;
            DROP TABLE temporary_ledger;
        """)
        updated = BankOrders(self.store)
        self.assertEqual(updated.balance(200), 50_000)
        order_status, _ = updated.create_wallet_order(200, self.product, 40_000, 91)
        self.assertEqual(order_status, "created")
        self.assertEqual(BankOrders(self.store).balance(200), 10_000)

    def test_removed_commands_and_stale_withdrawal_buttons_cannot_start_a_withdrawal(self):
        deposit = self.orders.create_topup(200, 50_000)
        self.orders.record_topup(deposit["code"], ("deposit", 50_000, deposit["created"]))
        self.message("/vi")
        rows = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertNotIn("withdraw", [button["callback_data"] for row in rows for button in row])
        before = len(self.api.sent("sendMessage"))
        self.click("withdraw")
        self.click("wdr:TMSR000000000001")
        self.assertEqual(len(self.api.sent("sendMessage")), before)

        for command in ("/rut", "/paysupport MÃ_ĐƠN"):
            self.message(command)
            reply = self.api.sent("sendMessage")[-1]
            self.assertEqual(reply["chat_id"], 200)
            self.assertIn("/nap — Nạp tiền", reply["text"])
            self.assertNotIn("/rut", reply["text"])
            self.assertNotIn("/paysupport", reply["text"])
            self.assertNotIn("reply_markup", reply)

        self.bot.update({"message": {
            "message_id": 93, "chat": {"id": 200, "type": "private"},
            "text": "20.000 | VietinBank | 00123456789 | NGUYEN AN",
            "reply_to_message": {
                "text": "Trả lời tin này theo mẫu: 50000 | VietinBank | 0123456789 | NGUYEN VAN A\n\n"
                        "Bot giữ số tiền rút ngay khi nhận yêu cầu. Cửa hàng xử lý chuyển khoản VND.",
                "from": {"is_bot": True, "username": "ExampleBot"},
            },
        }})
        self.assertEqual(self.orders.balance(200), 50_000)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM wallet_withdrawals").fetchone())
