from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from app.services.payments.sepay import Sepay


class SepayTests(TestCase):
    @patch("app.services.payments.sepay.build_opener")
    def test_bank_accounts_list_the_uuid_to_pick_the_receiving_account(self, opener):
        uuid = "0b1c2d3e-4f50-6172-8394-a5b6c7d8e9f0"
        opener.return_value.open.return_value = BytesIO(
            b'{"status":"success","data":[{"id":"' + uuid.encode() + b'","bank_short_name":"MBBank","account_number":"0123",'
            b'"account_holder_name":"SHOP","active":1},{"id":"not-a-uuid"}],"meta":{}}')
        accounts = Sepay("token", "").bank_accounts()
        self.assertEqual(accounts, [{"id": uuid, "bank": "MBBank", "number": "0123", "holder": "SHOP", "connected": True}])
        request = opener.return_value.open.call_args.args[0]
        self.assertEqual(urlsplit(request.full_url).path, "/v2/bank-accounts")
        self.assertEqual(request.get_header("Authorization"), "Bearer token")
