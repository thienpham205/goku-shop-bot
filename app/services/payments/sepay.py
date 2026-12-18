"""Đọc giao dịch tiền vào để quản trị viên đối soát trong Telegram."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from app.services.supplier import NoRedirect


TOPUP_CODE = re.compile(r"\bTMSW?[0-9A-F]{12}\b", re.IGNORECASE)
BANK_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
HOSTS = {False: "userapi.sepay.vn", True: "userapi-sandbox.sepay.vn"}


class SepayError(Exception):
    pass


@dataclass(frozen=True)
class Sepay:
    token: str
    bank_id: str
    sandbox: bool = False

    @property
    def ready(self):
        return bool(self.token and BANK_ID.fullmatch(self.bank_id))

    def get(self, path, params):
        """The data list of a v2 API answer."""
        request = Request(f"https://{HOSTS[self.sandbox]}/v2/{path}?{urlencode(params)}", headers={
            "Accept": "application/json", "Authorization": f"Bearer {self.token}",
        })
        try:
            with build_opener(NoRedirect()).open(request, timeout=5) as response:
                result = json.loads(response.read(128_000))
        except HTTPError as error:
            with error:
                if error.code in {401, 403}:
                    raise SepayError("SePay từ chối token hoặc quyền đọc tài khoản đã chọn.") from None
                if error.code == 429:
                    raise SepayError("SePay đang giới hạn yêu cầu. Hãy thử lại sau.") from None
                raise SepayError(f"SePay trả về HTTP {error.code}.") from None
        except (URLError, OSError, ValueError):
            raise SepayError("Chưa đọc được dữ liệu từ SePay. Hãy thử lại sau.") from None
        if not isinstance(result, dict) or result.get("status") != "success" or not isinstance(result.get("data"), list):
            raise SepayError("SePay trả về dữ liệu không hợp lệ.")
        return [item for item in result["data"] if isinstance(item, dict)]

    def transactions(self, **filters):
        items = self.get("transactions", {"bank_account_id": self.bank_id, "transfer_type": "in",
                                          "transaction_date_sort": "desc", **filters})
        return [item for item in items if item.get("transfer_type") == "in"
                and str(item.get("bank_account_id")).lower() == self.bank_id.lower()]

    def bank_accounts(self):
        """The bank accounts the token reads, to pick the receiving one: SePay shows their UUID only through the API."""
        return [{"id": item["id"], "bank": str(item.get("bank_short_name") or ""), "number": str(item.get("account_number") or ""),
                 "holder": str(item.get("account_holder_name") or ""), "connected": item.get("active") == 1}
                for item in self.get("bank-accounts", {"per_page": 100}) if BANK_ID.fullmatch(str(item.get("id", "")))]

    def incoming(self):
        rows = []
        transactions = self.transactions(per_page=5,
            fields="amount_in,transfer_type,bank_account_id,transaction_date,transaction_content,code")
        for item in transactions[:5]:
            amount = item.get("amount_in")
            if type(amount) is not int or amount <= 0:
                continue
            try:
                date = datetime.fromisoformat(item.get("transaction_date")).strftime("%d/%m %H:%M")
            except (ValueError, TypeError):
                continue
            codes = set()
            for field in ("code", "transaction_content"):
                value = item.get(field)
                if isinstance(value, str):
                    codes.update(code.upper() for code in TOPUP_CODE.findall(value))
            code = next(iter(codes)) if len(codes) == 1 else ""
            formatted = f"{amount:,}".replace(",", ".")
            rows.append(f"{date} · +{formatted} ₫" + (f" · {code}" if code else ""))
        title = "🧾 Tiền vào SePay" + (" · Sandbox" if self.sandbox else "")
        return title + "\n\n" + ("\n".join(rows) if rows else "Chưa có giao dịch tiền vào.")
