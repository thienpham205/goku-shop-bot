import hmac
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.services.payments.binance import BinanceError, BinanceTopups, binance_transfer_for, usdt_label
from app.bot.handlers import ShopBot
from app.config import Settings
from app.services.payments.sepay_orders import QUOTE_SECONDS, BankOrders
from app.services.shop import ShopStore
from tests.test_shop import FakeTelegram
from tests.test_wallet import InlineExecutor


class TelegramWithMessageIds(FakeTelegram):
    def call(self, method, **params):
        result = super().call(method, **params)
        return {"message_id": len(self.calls)} if method == "sendMessage" else result


class BinanceTopupTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ShopStore(Path(directory.name) / "shop.sqlite3")
        self.addCleanup(self.store.close)
        self.orders = BankOrders(self.store)
        self.binance = BinanceTopups("fake-key", "fake-secret", "12345678", True, 25_000)
        self.chat = {"id": 101, "type": "private"}
        self.api = TelegramWithMessageIds()
        settings = Settings("fake", frozenset(), "Shop", None, "", True, binance=self.binance)
        self.bot = ShopBot(self.api, self.store, settings, "ExampleBot", executor=InlineExecutor(), bank_orders=self.orders)

    def click(self, data):
        self.bot.callback({"id": "mock", "from": {"id": 101}, "message": {"chat": self.chat, "message_id": 12}, "data": data})

    @patch("app.services.payments.binance.build_opener")
    def test_signed_request_and_bep20_address_from_binance(self, opener):
        get = opener.return_value.open
        get.side_effect = [
            BytesIO(b'[{"coin":"USDT","networkList":[{"network":"BSC","depositEnable":true,"depositDust":"0.01"}]}]'),
            BytesIO(b'{"coin":"USDT","tag":"","address":"0x0123456789012345678901234567890123456789"}'),
        ]
        with patch.object(self.binance, "history", return_value=[]):
            address, minimum = self.binance.destination("binance_bep20")
        self.assertEqual((address, minimum), ("0x0123456789012345678901234567890123456789", 10_000))
        request = get.call_args.args[0]
        parts = urlsplit(request.full_url)
        query, signature = parts.query.rsplit("&signature=", 1)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(parts.path, "/sapi/v1/capital/deposit/address")
        self.assertEqual(parse_qs(query)["network"], ["BSC"])
        self.assertEqual(signature, hmac.digest(b"fake-secret", query.encode(), "sha256").hex())

    def test_binance_pay_uses_the_api_accounts_uid(self):
        auto = BinanceTopups("fake-key", "fake-secret", "", True, 25_000)
        self.assertTrue(auto.ready("binance_pay"))
        with patch.object(auto, "history", return_value=[]), patch.object(auto, "get", return_value={"uid": 12345678}) as get:
            self.assertEqual(auto.destination("binance_pay"), ("12345678", 0))
            self.assertEqual(auto.destination("binance_pay"), ("12345678", 0))
            get.assert_called_once_with("/api/v3/account", omitZeroBalances="true")
        with patch.object(self.binance, "history", return_value=[]), patch.object(self.binance, "get", return_value={"uid": 99999999}):
            with self.assertRaises(BinanceError):
                self.binance.destination("binance_pay")

    def test_binance_pay_prompt_and_confirmed_transfer_credit_the_wallet_once(self):
        self.bot.wallet(101)
        menu = self.api.sent("sendMessage")[-1]["reply_markup"]["inline_keyboard"]
        self.assertIn("bt:binance_pay", str(menu))
        self.assertIn("bt:binance_bep20", str(menu))
        self.click("bt:binance_pay")
        self.assertTrue(self.api.sent("sendMessage")[-1]["reply_markup"]["force_reply"])
        with patch.object(self.binance, "history", return_value=[]), patch.object(self.binance, "get", return_value={"uid": 12345678}):
            self.bot.update({"message": {"chat": self.chat, "text": "5.50"}})
        row, = self.orders.topups(101)
        self.assertEqual(row["channel"], "binance_pay")
        self.assertIn(usdt_label(row["crypto_units"]), self.api.sent("sendMessage")[-1]["text"])
        self.assertEqual(self.orders.balance(101), 0)
        payment = {"amount": usdt_label(row["crypto_units"]).split()[0], "currency": "USDT", "orderType": "C2C",
                   "transactionId": "FIXTURE123", "transactionTime": row["created"] * 1000,
                   "receiverInfo": {"binanceId": "12345678"}}
        with patch.object(self.binance, "history", return_value=[payment]):
            self.bot.process_bank_work()
            self.bot.process_bank_work()
            self.orders.record_topup(row["code"], binance_transfer_for(self.binance, row), channel="binance_pay")
        self.assertEqual(self.orders.balance(101), row["amount"])
        self.assertEqual(self.orders.topup(row["code"], 101)["state"], "credited")
        self.assertIn("Đã cộng ví", self.api.sent("sendMessage")[-1]["text"])

    def test_bep20_requires_exact_confirmed_deposit_and_late_transfer_still_credits_quote(self):
        address = "0x1234567890123456789012345678901234567890"
        row = self.orders.create_crypto_topup(101, 2_000_000, "binance_bep20", address, self.binance.rate)
        different_buyer = self.orders.create_crypto_topup(102, 2_000_000, "binance_bep20", address, self.binance.rate)
        self.assertNotEqual(different_buyer["crypto_units"], row["crypto_units"])
        data = {"amount": usdt_label(row["crypto_units"]).split()[0], "coin": "USDT", "network": "BSC", "status": 1,
                "transferType": 0, "address": address, "txId": "0x" + "a" * 64, "insertTime": row["created"] * 1000}
        wrong = [data | {"network": "ETH"}, data | {"status": 0}, data | {"address": "0x" + "b" * 40},
                 data | {"amount": "2.00"}, data | {"travelRuleStatus": 1}]
        with patch.object(self.binance, "history", return_value=wrong):
            self.assertIsNone(binance_transfer_for(self.binance, row))
        late = row["created"] + QUOTE_SECONDS
        with patch("app.services.payments.binance.time", return_value=late + 1), patch.object(self.binance, "history", return_value=[data | {"insertTime": late * 1000}]):
            transfer = binance_transfer_for(self.binance, row)
        self.orders.record_topup(row["code"], transfer, channel="sepay")
        self.assertEqual(self.orders.topup(row["code"], 101)["state"], "pending")
        self.orders.record_topup(row["code"], transfer, channel="binance_bep20")
        self.assertEqual(self.orders.topup(row["code"], 101)["state"], "credited")
        self.assertEqual(self.orders.balance(101), row["amount"])
