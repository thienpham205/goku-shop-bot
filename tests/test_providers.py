from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.services.market import Market
from app.services.providers import IDEMPOTENT, PROVIDERS, Unclear, amount, describe, fetch, fulfill, vnd_price
from app.services.supplier import CatalogError

# One balance and one catalog answer per source, in the shapes their API documents.
ANSWERS = {
    "sson": ({"ok": True, "reseller": {"balance": 12.5}},
             {"ok": True, "products": [{"id": 7, "name": "{pe:123}ChatGPT Plus", "stock": 3, "price": 4.2}]}),
    "cupponhub": ({"ok": True, "balance_usdt": "9.10"},
                  {"ok": True, "products": [{"key": "GPT-1M", "name": "ChatGPT Plus", "stock": 0, "price_usdt_from": "3.5"}]}),
    "ozoraaastore": ({"success": True, "data": {"balance_usdt": 20}},
                     {"success": True, "data": [{"id": 5, "name": "Netflix", "name_en": "Netflix 1M", "stock": 8, "price_usdt": 2}]}),
    "khommo": ({"ok": True, "data": {"wallet": {"vnd": 150000}}},
               {"data": [{"id": "abc", "sku": "x", "name": "Canva Pro", "stock": 5, "inStock": False, "priceVnd": 30000}]}),
    "lojinha": ({"balance": "4.00", "currency": "USD"},
                {"data": [{"id": 3, "name": "Spotify", "price": "1.25", "stock": {"count": 12, "inStock": True}}]}),
    "vexoran": ({"balance": 7},
                {"products": [{"id": "u-1", "name": "Gemini", "stock": None, "price": 1, "api_orderable": True},
                              {"id": "u-2", "name": "Manual", "stock": 1, "price": 1, "api_orderable": False}]}),
    "chipiti": ({"balance": 500000}, {"products": [{"id": "GPT", "name": "GPT Plus", "stock": None, "price": 90000}]}),
    "silvex": ({"balance": 3.3, "currency": "USD"},
               {"products": [{"id": "s1", "title": "Claude Pro", "price": 9, "stock": 0, "inStock": True, "unlimited": True}]}),
    "mailaobing": ({"currency": "USDT", "balance_units": 4364592, "balance": "4.364592"},
                   {"currency": "USDT", "products": [{"id": "gmail_usa", "name": "USA Gmail", "available": 204, "min_quantity": 1,
                                                      "unit_price_units": 1485000, "unit_price": "1.485"},
                                                     {"id": "bulk", "name": "Bulk", "available": 9, "min_quantity": 10, "unit_price": "1"}]}),
    "doomsbot": ({"success": True, "balance": 0, "currency": "USDT"},
                 {"success": True, "products": [
                     {"id": "d-1", "name": "Kling", "stock": 0, "unlimited": True, "in_stock": True, "price": 3.5},
                     {"id": "d-2", "name": "Suno", "stock": 2, "unlimited": False, "in_stock": True, "price": 1},
                     {"id": "d-3", "name": "Zoom", "stock": 0, "unlimited": True, "in_stock": False, "price": 1}]}),
    "tgshop": ({"ok": True, "data": {"id": 11, "currency": "VND", "balance_vnd": 82302}},
               {"ok": True, "data": {"items": [{"id": 3, "name": "ChatGPT Plus", "price_vnd": 179550, "retail_price_vnd": 189000, "stock": 11}],
                                     "page": 1, "limit": 100, "total": 1}}),
}
EXPECTED = {
    "sson": (Decimal("12.5"), [("7", "ChatGPT Plus", 3, Decimal("4.2"))]),
    "cupponhub": (Decimal("9.10"), [("GPT-1M", "ChatGPT Plus", 0, Decimal("3.5"))]),
    "ozoraaastore": (Decimal("20"), [("5", "Netflix 1M", 8, Decimal("2"))]),
    "khommo": (Decimal("150000"), [("abc", "Canva Pro", 0, Decimal("30000"))]),  # inStock false is sold out
    "lojinha": (Decimal("4.00"), [("3", "Spotify", 12, Decimal("1.25"))]),
    "vexoran": (Decimal("7"), [("u-1", "Gemini", None, Decimal("1"))]),  # not orderable through the API: left out
    "chipiti": (Decimal("500000"), [("GPT", "GPT Plus", None, Decimal("90000"))]),
    "silvex": (Decimal("3.3"), [("s1", "Claude Pro", None, Decimal("9"))]),  # unlimited is not sold out
    "mailaobing": (Decimal("4.364592"), [("gmail_usa", "USA Gmail", 204, Decimal("1.485"))]),  # sold in tens only: left out
    "doomsbot": (Decimal("0"), [("d-1", "Kling", None, Decimal("3.5")), ("d-2", "Suno", 2, Decimal("1")), ("d-3", "Zoom", 0, Decimal("1"))]),
    "tgshop": (Decimal("82302"), [("3", "ChatGPT Plus", 11, Decimal("179550"))]),  # our price, not the retail one
}


def answering(kind):
    provider = PROVIDERS[kind]
    return lambda _kind, _key, path: ANSWERS[kind][0 if path == provider.balance_path else 1]


class ProviderTests(TestCase):
    def test_every_source_reads_into_one_shape(self):
        self.assertEqual(set(ANSWERS), set(PROVIDERS))
        for kind in PROVIDERS:
            with self.subTest(kind), patch("app.services.providers.read", answering(kind)):
                balance, products = fetch(kind, "key")
                self.assertEqual((balance, [(p["sku"], p["name"], p["stock"], p["price"]) for p in products]), EXPECTED[kind])

    def test_descriptions_are_plain_text_without_the_source(self):
        self.assertEqual(describe("{pe:52}✔️<b>Full Warranty</b>\r\n{ce:54:⚡} A &amp; B\r\n\r\n\r\n\r\nĐuôi @Gmail, mail_me@mail.com\n"
                                  "Format: <email>|<pass>"),
                         "✔️Full Warranty\n⚡ A & B\n\nĐuôi @Gmail, mail_me@mail.com\nFormat: <email>|<pass>")
        self.assertEqual(describe("Sỉ SLL inbox @khommovn\nBảo hành 7 ngày\nHelp: https://t.me/someone/20\n"
                                  "Mail: https://mail.silvex-ai.com/inbox\nCuppon'sHub"), "Bảo hành 7 ngày")
        self.assertEqual(describe({"id": "Garansi", "en": "Warranty"}, {"id": "Syarat", "en": ""}), "Warranty\n\nSyarat")
        self.assertEqual((describe(None), describe(), describe(5), len(describe("a" * 5000))), ("", "", "", 1800))
        data = {"ok": True, "products": [{"id": 7, "name": "GPT", "stock": 3, "price": 4, "description": "30 ngày"}]}
        self.assertEqual(PROVIDERS["sson"].products(data)[0]["description"], "30 ngày")
        data = {"products": [{"id": "u", "name": "Ultra", "description": "Ultra X5 (1-month plan warranty, flat $45/account)."}]}
        self.assertEqual(PROVIDERS["mailaobing"].products(data)[0]["description"], "Ultra X5 (1-month plan warranty).")
        for description, instructions, text in (("Plan: Pro- 30 days", "Plan: Pro\n- 30 days\n- 2FA", "Plan: Pro\n- 30 days\n- 2FA"),
                                                ("New users", "Open the link", "New users\n\nOpen the link"),
                                                ("Coupon.\nContact @admin", "", "Coupon."), (None, None, "")):
            data = {"products": [{"id": "u", "name": "U", "description": description, "instructions": instructions}]}
            self.assertEqual(PROVIDERS["doomsbot"].products(data)[0]["description"], text)
        data = {"ok": True, "data": {"items": [{"id": 1, "name": "G", "description": "Dùng riêng", "terms": "[emoji:525120] Bảo hành 1 ngày"}]}}
        self.assertEqual(PROVIDERS["tgshop"].products(data)[0]["description"], "Dùng riêng\n\nBảo hành 1 ngày")

    def test_a_catalog_in_pages_is_read_to_the_end(self):
        def pages(_kind, _key, path):
            page = int(path.split("page=")[1].split("&")[0]) if "page=" in path else 0
            return {"ok": True, "data": {"balance_vnd": 1, "items": [{"id": f"{page}-{i}", "name": "x"} for i in range(100 if page == 1 else 7)]}}
        with patch("app.services.providers.read", pages):
            self.assertEqual(len(fetch("tgshop", "key")[1]), 107)

    def test_a_source_that_answers_in_another_shape_is_an_error(self):
        with patch("app.services.providers.read", lambda *_: {"ok": True, "products": {"oops": 1}}):
            with self.assertRaises(CatalogError):
                fetch("sson", "key")

    def test_market_keeps_the_last_catalog_and_the_reason_a_read_failed(self):
        with TemporaryDirectory() as directory, closing(Market(Path(directory) / "market.sqlite3")) as market:
            market.sync_providers()  # no key saved: nothing is read
            self.assertEqual(market.provider_state("chipiti"), {"key": False, "synced": 0, "balance": None, "error": "", "products": []})
            market.configure_provider("chipiti", "secret", "admin")
            with patch("app.services.providers.read", answering("chipiti")):
                self.assertEqual(market.sync_provider("chipiti"), 1)
            failing = CatalogError("chipiti trả về HTTP 500.")
            with patch("app.services.market.fetch_provider", side_effect=failing):
                market.sync_providers()
            state = market.provider_state("chipiti")
            self.assertEqual((state["key"], state["balance"], state["error"]), (True, "500000", "chipiti trả về HTTP 500."))
            self.assertEqual(state["products"], [{"sku": "GPT", "name": "GPT Plus", "stock": None, "price": "90000",
                                                  "description": ""}])
            market.configure_provider("chipiti", "", "admin")
            self.assertEqual(market.provider_state("chipiti")["products"], [])


# A delivered order from each source, and the goods the buyer must get.
DELIVERED = {
    "sson": ({"ok": True, "order": {"id": 9, "status": "completed", "delivery_items": ["a|1"]}}, "a|1"),
    "cupponhub": ({"ok": True, "order_id": 9, "status": "completed", "items": ['"https://x.test/1"']}, "https://x.test/1"),
    "ozoraaastore": ({"success": True, "data": {"order_code": "O1", "status": "COMPLETED",
                                               "items": [{"fields": [{"label": "Email", "value": "a@b.c"}]}]}}, "Email: a@b.c"),
    "khommo": ({"ok": True, "data": {"orderNo": "K1", "status": "completed", "accounts": [{"content": "a|1"}]}}, "a|1"),
    "lojinha": ({"ok": True, "orderCode": "L1", "status": "COMPLETED", "delivery": {"content": "a|1"}}, "a|1"),
    "vexoran": ({"order_id": "V1", "status": "delivered", "data": "a|1", "delivery_instructions": "Đổi pass"},
                "a|1\nHướng dẫn: Đổi pass"),
    "chipiti": ({"order": {"code": "C1", "status": "delivered", "requestId": "TMS1", "items": ["a|1"]}}, "a|1"),
    "silvex": ({"order": {"orderId": "S1", "status": "Completed", "delivered": [{"title": "x", "content": "a|1"}]}}, "a|1"),
    "mailaobing": ({"order_id": 12, "status": "completed", "accounts": ["a@gmail.com|pass|2fa"]}, "a@gmail.com|pass|2fa"),
    "doomsbot": ({"success": True, "order_id": "D1", "codes": ["code-1"], "balance_remaining": 40.0, "product_name": "Kling"}, "code-1"),
    "tgshop": ({"ok": True, "replayed": False, "data": {"id": 123, "order_code": "ORD1", "client_order_id": "TMS1", "status": "completed",
                                                        "items": [{"position": 1, "kind": "text", "content": "a|1"}]}}, "a|1"),
}


class BuyingTests(TestCase):
    """The network is one fake: GETs answer from `gets`, each POST takes the next of `posts` (an exception is raised)."""

    def buy(self, kind, posts=(), gets=None, **order):
        sku = EXPECTED[kind][1][0][0]
        self.posts, queue = [], list(posts)

        def call(_kind, _key, path, body=None, headers=None):
            if body is None:
                provider = PROVIDERS[kind]
                if path == provider.balance_path:
                    return 200, ANSWERS[kind][0]
                if path == provider.products_path:
                    return 200, LIVE[kind]
                return gets
            self.posts.append((body, headers))
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        job = {"product_id": f"{kind}:{sku}", "quantity": 1, "order_id": "TMS1", "attempts": 1, "state": "paid",
               "cost": 10**6, "provider_code": None} | order
        with patch("app.services.providers.call", call):
            return fulfill(kind, "key", job, 25_000)

    def test_every_source_delivers_what_was_bought(self):
        for kind, (answer, goods) in DELIVERED.items():
            with self.subTest(kind):
                result = self.buy(kind, [(200, answer)])
                self.assertEqual((result.state, result.content, len(self.posts)), ("fulfilled", goods, 1))
                sent = str(self.posts[0])
                self.assertEqual("TMS1" in sent, kind in IDEMPOTENT | {"mailaobing"})  # our reference goes along wherever it is taken
        one, two = (self.buy("sson", [(200, DELIVERED["sson"][0])], quantity=count).cost for count in (1, 2))
        self.assertTrue(0 < one <= 10**6 and two == one * 2)  # what the source asked, for the whole order

    def test_a_lost_answer_never_buys_twice(self):
        lost = Unclear("timeout")
        for kind in PROVIDERS:
            with self.subTest(kind):
                first = self.buy(kind, [lost])
                self.assertEqual(first.state, "sending" if kind in IDEMPOTENT | {"khommo"} else "review")
        # The bot stopped in the middle of buying: a source without references is left to the operator.
        for kind in ("silvex", "mailaobing"):
            self.assertEqual((self.buy(kind, attempts=2, state="sending").state, self.posts), ("review", []))
        # A source that finds our order again delivers it without a second purchase...
        found = self.buy("chipiti", gets=(200, DELIVERED["chipiti"][0]), attempts=2, state="sending")
        self.assertEqual((found.state, found.content, self.posts), ("fulfilled", "a|1", []))
        # ...and buys only once it says there is none.
        found = self.buy("chipiti", [(200, DELIVERED["chipiti"][0])], gets=(404, {"error": "order_not_found"}), attempts=2, state="sending")
        self.assertEqual((found.state, len(self.posts)), ("fulfilled", 1))

    def test_the_buyer_is_refunded_only_when_no_order_exists(self):
        refused = (402, {"ok": False, "error": "insufficient"})
        self.assertEqual(self.buy("sson", [refused]).state, "rejected")
        # sent again, "no balance" may mean the first order took it
        self.assertEqual(self.buy("sson", [refused], attempts=2, state="sending").state, "review")
        self.assertEqual(self.buy("silvex", [(502, None)]).state, "review")
        pending = self.buy("silvex", gets=(404, None), state="supplier_pending", provider_code="S1")
        self.assertEqual((pending.state, pending.provider_code), ("supplier_pending", "S1"))

    def test_khommo_order_with_a_lost_answer_is_found_in_its_list(self):
        def row(code, second, **fields):
            return {"orderNo": code, "status": "COMPLETED", "productName": "Canva  Pro", "quantity": 1,
                    "createdAt": f"2026-12-28T02:53:{second:02}.795Z"} | fields
        paid = 1798426429  # 02:53:49
        lost = {"attempts": 2, "state": "sending", "confirmed_at": paid, "source_name": "Canva Pro", "taken": {"TAKEN"}}
        others = [row("OLD", 10), row("TAKEN", 50), row("TWO", 51, quantity=2), row("OTHER", 51, productName="Muse"),
                  row("BROKEN", 52, status="FAILED")]
        self.assertEqual(self.buy("khommo", [(502, None)]).state, "sending")
        for rows, code in ((others + [row("LATER", 58), row("OURS", 53, status="PROCESSING")], "OURS"), (others, None)):
            found = self.buy("khommo", gets=(200, {"ok": True, "data": rows}), **lost)
            self.assertEqual((found.state, found.provider_code, self.posts), ("supplier_pending" if code else "sending", code, []))
        for answer in ((200, {"ok": True, "data": others}), (500, None), (200, None)):  # nobody finds it: a person looks
            self.assertEqual((self.buy("khommo", gets=answer, **lost | {"attempts": 60}).state, self.posts), ("review", []))
        done = self.buy("khommo", gets=(200, DELIVERED["khommo"][0]), state="supplier_pending", provider_code="OURS")
        self.assertEqual((done.state, done.content, self.posts), ("fulfilled", "a|1", []))

    def test_mailaobing_answers(self):
        def error(status, code):
            return status, {"error": {"code": code, "message": "", "details": {}}}
        for answer, state in ((error(404, "PRODUCT_NOT_FOUND"), "rejected"), (error(402, "INSUFFICIENT_BALANCE"), "rejected"),
                              (error(409, "IDEMPOTENCY_CONFLICT"), "review"), (error(429, "RATE_LIMITED"), "review"),
                              (error(500, "INTERNAL"), "review"), ((404, None), "review"),
                              ((201, {"order_id": 12, "status": "processing"}), "supplier_pending"),
                              # fields it might lose on the way to the buyer, or goods it cannot find: a person looks
                              ((200, {"order_id": 12, "status": "completed", "accounts": [{"email": "a", "password": "b", "twofa": "c"}]}), "review"),
                              ((200, {"order_id": 12, "status": "completed"}), "review")):
            with self.subTest(answer):
                self.assertEqual(self.buy("mailaobing", [answer]).state, state)
        found = self.buy("mailaobing", gets=(200, DELIVERED["mailaobing"][0]), state="supplier_pending", provider_code="12")
        self.assertEqual((found.state, found.content, self.posts), ("fulfilled", "a@gmail.com|pass|2fa", []))

    def test_doomsbot_answers(self):
        def error(status, text):
            return status, {"success": False, "error": text, "message": text}
        for answer, state in ((error(402, "Insufficient balance"), "rejected"), (error(409, "Out of stock"), "rejected"),
                              (error(404, "Product not found"), "rejected"), ((404, None), "sending"),
                              # asked again later with the same key, which it promises not to charge twice
                              (error(429, "Rate limit exceeded"), "sending"), (error(500, "Server error"), "sending"),
                              ((200, {"success": True, "order_id": "D1", "codes": []}), "supplier_pending"),
                              ((200, {"success": True, "order_id": "D1", "status": "refunded", "codes": ["x"]}), "sending"),
                              ((200, {"success": True, "codes": ["x"]}), "sending")):
            with self.subTest(answer):
                self.assertEqual(self.buy("doomsbot", [answer]).state, state)
        self.assertEqual(self.buy("doomsbot", [(200, DELIVERED["doomsbot"][0])], quantity=2).state, "review")  # one code for two units
        for shape in (DELIVERED["doomsbot"][0], {"success": True, "order": {"id": "D1", "status": "completed", "codes": ["code-1"]}}):
            found = self.buy("doomsbot", gets=(200, shape), state="supplier_pending", provider_code="D1")
            self.assertEqual((found.state, found.content, self.posts), ("fulfilled", "code-1", []))

    def test_tgshop_answers(self):
        def error(status, code):
            return status, {"ok": False, "error": {"code": code, "message": ""}}
        done, again = DELIVERED["tgshop"][0], {"attempts": 2, "state": "sending"}
        zipped = {"ok": True, "data": done["data"] | {"items": [{"position": 1, "kind": "zip", "filename": "a.zip", "download_path": "/x"}]}}
        for answer, state in ((error(409, "insufficient_balance"), "rejected"), (error(409, "price_changed"), "rejected"),
                              (error(409, "idempotency_conflict"), "sending"), (error(429, "rate_limited"), "sending"),
                              (error(503, "temporarily_unavailable"), "sending"), ((200, zipped), "review"),
                              ((200, {"ok": True, "data": done["data"] | {"client_order_id": "TMS2"}}), "sending")):  # not our order
            with self.subTest(answer):
                self.assertEqual(self.buy("tgshop", [answer]).state, state)
        self.buy("tgshop", [(201, done)], quantity=2)
        self.assertEqual(self.posts[0][0], {"client_order_id": "TMS1", "product_id": 3, "quantity": 2, "expected_unit_price_vnd": 179550})
        # After a lost answer: the order found again is delivered, and only a missing one is bought, never above what the shop paid.
        found = self.buy("tgshop", gets=(200, done), **again)
        self.assertEqual((found.state, found.content, self.posts), ("fulfilled", "a|1", []))
        missing = error(404, "order_not_found")
        self.assertEqual((self.buy("tgshop", [(201, done)], gets=missing, **again).state, len(self.posts)), ("fulfilled", 1))
        self.assertEqual((self.buy("tgshop", gets=missing, cost=179_549, **again).state, self.posts), ("rejected", []))
        self.assertEqual(self.buy("tgshop", gets=(200, done), state="supplier_pending", provider_code="ORD1").state, "fulfilled")

    def test_a_source_that_now_costs_more_than_the_shop_pays_is_not_asked(self):
        self.assertEqual((self.buy("sson", cost=104_999).state, self.posts), ("rejected", []))  # 4.2 USDT is 105.000 đ
        self.assertEqual(self.buy("sson", [(200, DELIVERED["sson"][0])], cost=105_000).state, "fulfilled")
        self.assertEqual(str(amount(8.560000000000006)), "8.56")
        self.assertEqual([vnd_price("0.10001", "USDT", 25_000), vnd_price("3", "USD", 0), vnd_price(90_000, "VND", 0)], [2_501, None, 90_000])


# The catalogs above with everything in stock.
LIVE = {kind: answers[1] for kind, answers in ANSWERS.items()}
LIVE["cupponhub"] = {"ok": True, "products": [ANSWERS["cupponhub"][1]["products"][0] | {"stock": 5}]}
LIVE["khommo"] = {"data": [ANSWERS["khommo"][1]["data"][0] | {"inStock": True}]}
