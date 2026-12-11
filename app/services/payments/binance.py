"""Read-only Binance reconciliation for USDT wallet top-ups."""

import hmac
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from time import monotonic, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from app.services.supplier import NoRedirect


USDT_UNIT = 1_000_000
BINANCE_CHANNELS = {"binance_pay": "Binance Pay", "binance_bep20": "USDT (BEP20)"}
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
PAY_ID = re.compile(r"[0-9]{4,32}")
HISTORY_SECONDS = 3 * 86400


class BinanceError(Exception):
    pass


def usdt_label(units):
    return f"{(Decimal(units) / USDT_UNIT).normalize():f} USDT"


def usdt_units(value):
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount <= 1_000_000:
            units = amount * USDT_UNIT
            if units == units.to_integral_value():
                return int(units)
    except (InvalidOperation, ValueError):
        pass
    return None


@dataclass
class BinanceTopups:
    key: str = field(repr=False)
    secret: str = field(repr=False)
    pay_id: str
    bep20: bool
    rate: int
    _history: dict = field(default_factory=dict, init=False, repr=False)
    _bep20_destination: tuple = field(default=(0, None), init=False, repr=False)
    _verified_pay_id: str = field(default="", init=False, repr=False)

    @classmethod
    def from_config(cls, values):
        rate = values.get("BINANCE_USDT_VND_RATE", "").strip()
        pay_id = values.get("BINANCE_PAY_ID", "").strip()
        return cls(values.get("BINANCE_API_KEY", "").strip(), values.get("BINANCE_API_SECRET", "").strip(),
                   pay_id if PAY_ID.fullmatch(pay_id) else "", values.get("BINANCE_BEP20_ENABLED", "0") == "1",
                   int(rate) if re.fullmatch(r"[1-9][0-9]{0,8}", rate) else 0)

    def ready(self, channel):
        method = channel == "binance_pay" or channel == "binance_bep20" and self.bep20
        return bool(self.can_read and self.rate and method)

    @property
    def can_read(self):
        return bool(self.key and self.secret)

    def get(self, path, **params):
        params.update(timestamp=int(time() * 1000), recvWindow=5000)
        query = urlencode(params)
        signature = hmac.digest(self.secret.encode(), query.encode(), "sha256").hex()
        request = Request(f"https://api.binance.com{path}?{query}&signature={signature}",
                          headers={"X-MBX-APIKEY": self.key, "Accept": "application/json"})
        try:
            with build_opener(NoRedirect()).open(request, timeout=6) as response:
                return json.load(response, parse_float=Decimal)
        except HTTPError as error:
            with error:
                raise BinanceError(f"Binance trả về HTTP {error.code}.") from None
        except (URLError, OSError, ValueError):
            raise BinanceError("Chưa đọc được dữ liệu Binance.") from None

    def destination(self, channel):
        if not self.ready(channel):
            raise BinanceError("Phương thức chưa sẵn sàng.")
        if channel == "binance_pay":
            self.history(channel)
            if not self._verified_pay_id:
                account = self.get("/api/v3/account", omitZeroBalances="true")
                uid = str(account.get("uid", "")) if isinstance(account, dict) else ""
                if not PAY_ID.fullmatch(uid) or self.pay_id and self.pay_id != uid:
                    raise BinanceError("Không xác minh được Binance UID nhận tiền từ khóa API.")
                self._verified_pay_id = uid
            return self._verified_pay_id, 0
        now = monotonic()
        valid_until, destination = self._bep20_destination
        if now < valid_until:
            if destination is None:
                raise BinanceError("Địa chỉ nạp BEP20 chưa sẵn sàng.")
            return destination
        self._bep20_destination = (now + 30, None)
        assets = self.get("/sapi/v1/capital/config/getall")
        coin = next((asset for asset in assets if isinstance(asset, dict) and asset.get("coin") == "USDT"), None) if isinstance(assets, list) else None
        networks = coin.get("networkList") if coin else None
        network = next((entry for entry in networks if isinstance(entry, dict) and entry.get("network") == "BSC"), None) if isinstance(networks, list) else None
        if not network or network.get("depositEnable") is not True or network.get("resetAddressStatus") is True:
            raise BinanceError("Binance chưa nhận USDT trên BNB Smart Chain.")
        minimum = usdt_units(network.get("depositDust"))
        address = self.get("/sapi/v1/capital/deposit/address", coin="USDT", network="BSC")
        if (minimum is None or not isinstance(address, dict) or address.get("coin") != "USDT" or address.get("tag")
                or not isinstance(address.get("address"), str) or not ADDRESS.fullmatch(address["address"])):
            raise BinanceError("Không xác minh được địa chỉ nạp USDT (BEP20).")
        self.history(channel)
        destination = (address["address"].lower(), minimum)
        self._bep20_destination = (now + 60, destination)
        return destination

    def history(self, channel):
        now = monotonic()
        valid_until, rows = self._history.get(channel, (0, []))
        if now < valid_until:
            if rows is None:
                raise BinanceError("Lịch sử Binance chưa sẵn sàng.")
            return rows
        self._history[channel] = (now + 60, None)
        start_time = int((time() - HISTORY_SECONDS - 60) * 1000)
        if channel == "binance_pay":
            response = self.get("/sapi/v1/pay/transactions", startTime=start_time, limit=100)
            rows = response.get("data") if isinstance(response, dict) and response.get("code") == "000000" and response.get("success") is True else None
        else:
            rows = self.get("/sapi/v1/capital/deposit/hisrec", coin="USDT", status=1, startTime=start_time, limit=1000)
        if not isinstance(rows, list):
            raise BinanceError("Lịch sử Binance chưa sẵn sàng.")
        self._history[channel] = (now + 45, rows)
        return rows


def binance_transfer_for(binance, topup):
    channel = topup["channel"]
    try:
        transactions = binance.history(channel)
    except BinanceError:
        return None
    matches = {}
    for tx in transactions:
        if not isinstance(tx, dict) or usdt_units(tx.get("amount")) != topup["crypto_units"]:
            continue
        if channel == "binance_pay":
            receiver = tx.get("receiverInfo")
            if (tx.get("orderType") != "C2C" or tx.get("currency") != "USDT" or not isinstance(receiver, dict)
                    or str(receiver.get("binanceId")) != topup["receiver"]):
                continue
            reference, stamp = tx.get("transactionId"), tx.get("transactionTime")
            if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", reference):
                continue
        else:
            if (tx.get("coin") != "USDT" or tx.get("network") != "BSC" or tx.get("status") != 1
                    or tx.get("transferType") != 0 or tx.get("travelRuleStatus", 0) != 0
                    or str(tx.get("address", "")).lower() != topup["receiver"]):
                continue
            reference, stamp = tx.get("txId"), tx.get("insertTime")
            if not isinstance(reference, str) or not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", reference):
                continue
            reference = reference.lower().removeprefix("0x")
        if type(stamp) is not int or not topup["created"] * 1000 <= stamp <= int(time() * 1000):
            continue
        key = f"{channel}:{reference}"
        matches[key] = (key, topup["crypto_units"], stamp // 1000)
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None
