"""The admin's other sources: reseller APIs read for their balance and catalog. Each answers in its own shape; this
reads them all into one: a balance in the provider's money and products as sku, name, stock, unit price and description.

Buying follows each source's own order rules: an answer that does not
clearly say delivered, pending or refused is never bought again unless the source promises the same reference
returns the first order.
"""

from datetime import datetime
from html import unescape
import json
import logging
from math import ceil
import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener

from app.services.supplier import PENDING_CHECK_SECONDS, CatalogError, Fulfillment, NoRedirect

LOG = logging.getLogger(__name__)
PURCHASE_SECONDS = 120  # some goods take a source over a minute; this bot's other payments and orders wait meanwhile


@dataclass(frozen=True)
class Provider:
    name: str
    base: str
    header: str  # "Authorization" sends "Bearer <key>"; any other header sends the key as is
    currency: str
    balance_path: str
    products_path: str
    balance: Callable[[dict], object]
    products: Callable[[dict], list]
    ok: Callable[[dict], bool] = lambda data: isinstance(data, dict)


def amount(value):
    """A non-negative price or balance as Decimal, or None when the provider sent something else."""
    try:
        number = Decimal(str(value).strip()) if isinstance(value, (int, float, Decimal, str)) and not isinstance(value, bool) else None
    except InvalidOperation:
        return None
    if number is None or not number.is_finite() or not 0 <= number < 10**12:
        return None
    return Decimal(format(round(number, 6).normalize(), "f"))  # a source can send 8.560000000000006


def vnd_price(price, currency, rate):
    """A source price in whole VND, rounded up so the source never costs more; USD counts as USDT. None without a rate."""
    price = amount(price)
    return ceil(price if currency == "VND" else price * rate) or None if price is not None else None


def stock(value):
    """A stock count; None means the provider sets no limit."""
    if value is None:
        return None
    number = amount(value)
    return int(number) if number is not None else 0


# Shops and buyers must not learn which source a product comes from: a description line with the source's name or site,
# or a Telegram or Zalo contact, is left out. "@gmail" and the like name a kind of mailbox, not a person.
SOURCE_TRACE = re.compile(r"sson\b|ssondigital|cupp?on'?s? ?hub|ozora|khommo|lojinha|cmpdr|vexoran|chipiti|pod1click|silvex|mailaobing|dooms ?bot|tgshop|all ?ai ?store"
                          r"|\b(?:t|telegram|zalo|wa)\.me\b"
                          r"|(?<![\w.])@(?!(?:g|google|hot|proton|ya)mail|outlook|yahoo|icloud|live\b|edu\b)\w{4,}", re.I)
MARKUP = re.compile(r"\{[pc]e:\d+(?::([^{}]*))?\}|\[emoji:\d+\]|</?(?:b|i|u|s|a|p|br|em|strong|ins|del|code|pre|span|blockquote|tg-emoji|tg-spoiler)"
                    r"(?:\s[^<>]*)?/?>", re.I)


def describe(*parts):
    """A source's description as plain text. A part can be one text per language: English, else the first there is."""
    texts = [part.get("en") or next(filter(None, part.values()), "") if isinstance(part, dict) else part for part in parts]
    text = "\n\n".join(text.strip() for text in texts if isinstance(text, str) and text.strip())
    text = unescape(MARKUP.sub(lambda match: match[1] or "", text))
    kept = "\n".join(" ".join(line.split()) for line in text.splitlines() if not SOURCE_TRACE.search(line))
    return re.sub(r"\n{3,}", "\n\n", kept).strip()[:1800].rstrip()


def item(sku, name, count, price, *description):
    return {"sku": str(sku), "name": " ".join(str(name or "").split())[:180], "stock": count, "price": amount(price),
            "description": describe(*description)}


def items(data, *keys):
    """The product list under keys (data itself when keys is empty), or a CatalogError."""
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    if not isinstance(data, list):
        raise CatalogError("Nguồn không trả về danh sách sản phẩm.")
    return [product for product in data if isinstance(product, dict)]


def khommo_items(data):
    # the list sits in data, or in data.products / data.items
    data = data.get("data", data)
    return items(data.get("products", data.get("items")) if isinstance(data, dict) else data)


def doomsbot_text(product):
    """Its instructions mostly repeat the description, which can be cut short: then the instructions alone say it all."""
    texts = [str(product.get(k) or "") for k in ("description", "instructions")]
    short, full = (re.sub(r"\W+", "", text) for text in texts)
    return texts[1:] if short in full else texts


PROVIDERS = {
    "sson": Provider(
        "Em store (SSON)", "https://ssondigitalworks.online/api/reseller", "Authorization", "USDT",
        "?action=balance", "?action=products",
        lambda data: (data.get("reseller") or {}).get("balance"),
        lambda data: [item(p["id"], re.sub(r"\{pe:\d+\}", "", str(p.get("name") or "")), p.get("stock"), p.get("price"),
                           p.get("description"))
                      for p in items(data, "products")],
        ok=lambda data: isinstance(data, dict) and bool(data.get("ok"))),
    "cupponhub": Provider(
        "Cuppon'sHub", "https://cupponhub.shop/reseller/api/", "X-API-Key", "USDT",
        "?action=balance", "?action=products",
        lambda data: data.get("balance_usdt"),
        lambda data: [item(p["key"], p.get("name"), p.get("stock"), p.get("price_usdt_from"), p.get("description"))
                      for p in items(data, "products")],
        ok=lambda data: isinstance(data, dict) and bool(data.get("ok"))),
    "ozoraaastore": Provider(
        "ozoraaastore", "https://api.ozoraaastore.com/api/reseller/v1", "X-API-Key", "USDT",
        "/balance", "/products",
        lambda data: (data.get("data") or {}).get("balance_usdt"),
        lambda data: [item(p["id"], p.get("name_en") or p.get("name"), p.get("stock"), p.get("price_usdt"),
                           p.get("description"), p.get("terms")) for p in items(data, "data")],
        ok=lambda data: isinstance(data, dict) and data.get("success") is True),
    "khommo": Provider(
        "KhoMMO Market", "https://api.khommo.vn/api/partner/v1", "Authorization", "VND",
        "/me", "/products?page=1&limit=500",
        lambda data: (((data.get("data") or data).get("user") or data.get("data") or data).get("wallet") or {}).get("vnd"),
        lambda data: [item(p["id"], p.get("name"), p.get("stock") if p.get("inStock", True) else 0, p.get("priceVnd"),
                           p.get("description"))
                      for p in khommo_items(data)],
        ok=lambda data: isinstance(data, dict) and data.get("ok") is not False),
    "lojinha": Provider(
        "lojinha", "https://api.cmpdr.dev/v1", "Authorization", "USD",
        "/balance", "/catalog/products",
        lambda data: data.get("balance"),
        lambda data: [item(p["id"], p.get("name"), (p.get("stock") or {}).get("count") if (p.get("stock") or {}).get("inStock", True) else 0,
                           p.get("price")) for p in items(data, "data")]),
    "vexoran": Provider(
        "Vexoran", "https://api.vexoran.app", "Authorization", "USDT",
        "?action=balance", "?action=products",
        lambda data: data.get("balance"),
        # products only a person can deliver cannot be bought through the API
        lambda data: [item(p["id"], p.get("name"), p.get("stock"), p.get("price"),
                           p.get("description_text") or p.get("description")) for p in items(data, "products")
                      if p.get("api_orderable") is not False]),
    "chipiti": Provider(
        "chipiti", "https://telebot-sale.pod1click.workers.dev/api/v1", "Authorization", "VND",
        "/me", "/products",
        lambda data: data.get("balance"),
        lambda data: [item(p["id"], p.get("name"), p.get("stock"), p.get("price"), p.get("description"))
                      for p in items(data, "products")
                      if (p.get("minQty") or 1) <= 1]),  # the bots sell single units
    "silvex": Provider(
        "Silvex-AI", "https://silvex-ai.com/api/public/reseller", "x-api-key", "USD",
        "/balance", "/products",
        lambda data: data.get("balance"),
        # goods delivered by hand say stock 0 with unlimited: that is not sold out
        lambda data: [item(p["id"], p.get("title"), None if p.get("unlimited") else p.get("stock"), p.get("price"),
                           p.get("description")) for p in items(data, "products")],
        ok=lambda data: isinstance(data, dict) and data.get("ok") is not False),
    "mailaobing": Provider(
        "Mailaobing", "https://api.mailaobing.com/v1", "Authorization", "USDT",
        "/balance", "/products",
        lambda data: data.get("balance"),
        # the descriptions name the source's own price ("flat $45/account"): shops and buyers must not read it
        lambda data: [item(p["id"], p.get("name"), p.get("available"), p.get("unit_price"),
                           re.sub(r",?\s*(?:flat\s*)?\$\s*[0-9][0-9.,]*\s*/\s*\w+", "", str(p.get("description") or "")))
                      for p in items(data, "products")
                      if (p.get("min_quantity") or 1) <= 1]),  # the bots sell single units
    "doomsbot": Provider(
        "Doomsbot", "https://doomsbot.store/api/public/v1", "X-API-Key", "USDT",
        "/balance", "/products",
        lambda data: data.get("balance"),
        lambda data: [item(p["id"], p.get("name"), 0 if p.get("in_stock") is False else None if p.get("unlimited") else p.get("stock"),
                           p.get("price"), *doomsbot_text(p)) for p in items(data, "products")],
        ok=lambda data: isinstance(data, dict) and data.get("success") is True),
    "tgshop": Provider(
        "TGShop", "https://api.allaistore.com/api/v1/shops/1", "Authorization", "VND",
        "/account", "/products?page=1&limit=100",
        lambda data: data["data"].get("balance_vnd"),
        lambda data: [item(p["id"], p.get("name"), p.get("stock"), p.get("price_vnd"), p.get("description"), p.get("terms"))
                      for p in items(data, "data", "items")],
        ok=lambda data: isinstance(data, dict) and data.get("ok") is True),
}
PAGE_SIZES = {"khommo": 500, "tgshop": 100}  # the catalogs that come in pages


class Unclear(Exception):
    """An answer that does not clearly say delivered, still pending or no order: the order may exist."""


def call(kind, key, path, body=None, headers=None):
    """(HTTP status, JSON or None) of one call; raises Unclear when no answer came back at all."""
    provider = PROVIDERS[kind]
    value = key if provider.header != "Authorization" else f"Bearer {key}"
    request = Request(provider.base + path, data=None if body is None else json.dumps(body).encode(),
                      headers={provider.header: value, "Accept": "application/json", "User-Agent": "Mozilla/5.0",
                               **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    try:
        with build_opener(NoRedirect()).open(request, timeout=30 if body is None else PURCHASE_SECONDS) as response:
            status, raw = response.status, response.read(20_000_000)
    except HTTPError as error:
        with error:
            status, raw = error.code, error.read(64_000)
    except (URLError, OSError, ValueError) as error:
        raise Unclear(f"{provider.name} không trả lời ({type(error).__name__}).") from None
    try:
        return status, json.loads(raw, parse_float=Decimal)
    except ValueError:
        return status, None


def read(kind, key, path):
    provider = PROVIDERS[kind]
    if not key:
        raise CatalogError("Chưa lưu khóa API của nguồn này.", credentials_invalid=True)
    try:
        status, data = call(kind, key, path)
    except Unclear as error:
        raise CatalogError(str(error)) from None
    if status != 200:
        raise CatalogError(f"{provider.name} trả về HTTP {status}.", credentials_invalid=status in {401, 403})
    if data is None or not provider.ok(data):
        raise CatalogError(f"{provider.name} trả lời không thành công.")
    return data


def fetch(kind, key):
    """The provider's balance (Decimal, its own money) and products, read now with the admin's key."""
    provider = PROVIDERS[kind]
    balance = fetch_balance(kind, key)
    try:
        products = provider.products(read(kind, key, provider.products_path))
        page, size = 1, PAGE_SIZES.get(kind)
        while size and len(products) == page * size and page < 20:
            page += 1
            products += provider.products(read(kind, key, f"/products?page={page}&limit={size}"))
    except (KeyError, AttributeError, TypeError):
        raise CatalogError(f"Danh mục của {provider.name} không đúng định dạng.") from None
    unique = {product["sku"]: product for product in products if product["sku"] and product["name"]}
    return balance, sorted(unique.values(), key=lambda product: product["name"].casefold())


def fetch_balance(kind, key):
    try:
        return amount(PROVIDERS[kind].balance(read(kind, key, PROVIDERS[kind].balance_path)))
    except (KeyError, AttributeError, TypeError):
        raise CatalogError(f"Số dư của {PROVIDERS[kind].name} không đúng định dạng.") from None


# Buying. Each answer becomes ("delivered", order code, [lines]), ("pending", order code) or ("refused", why);
# anything else raises Unclear, and the order is never bought twice from it.

# Sources where sending the same reference again returns the first order instead of buying again.
IDEMPOTENT = {"sson", "cupponhub", "ozoraaastore", "lojinha", "vexoran", "chipiti", "doomsbot", "tgshop"}
# Sources that find an order by our own reference, so a lost answer is looked up before anything is sent again.
FINDS_BY_REFERENCE = {"ozoraaastore", "lojinha", "vexoran", "chipiti", "tgshop"}
# It takes no reference, but its list of latest orders shows an order whose answer was lost.
LISTS_ORDERS = {"khommo"}
FIND_TRIES = 60  # half a minute apart; then a person looks
DONE = {"completed", "complete", "success", "succeeded", "delivered", "done"}
WAITING = {"pending", "processing", "queued", "in_progress", "waiting", "delivering", "needs_admin"}


def lines(content):
    """Delivered goods as one line per account or code; an object without any known field gives nothing."""
    if isinstance(content, list):
        return [line for value in content for line in lines(value)]
    if isinstance(content, dict):
        whole = next((content[k] for k in ("content", "value", "data", "account", "text", "raw") if content.get(k)), None)
        if whole is not None:
            return lines(whole)
        parts = [f"{k}: {content[k]}" for k in ("email", "username", "user", "login", "password", "code", "key", "link", "url")
                 if content.get(k) and isinstance(content[k], (str, int))]
        return [" | ".join(parts)] if parts else []
    if not isinstance(content, (str, int, Decimal)) or isinstance(content, bool):
        return []
    text = str(content).strip()
    if len(text) > 1 and text[0] == text[-1] == '"':
        text = text[1:-1]  # Cuppon'sHub can wrap a value in literal quotes
    return [line.strip() for line in text.splitlines() if line.strip()]


def generic_order(data):
    """SSON and Cuppon'sHub: the order, its status and goods under one of the usual names."""
    order = data.get("order") or data.get("data") or data if isinstance(data, dict) else None
    if not isinstance(order, dict) or data.get("ok") is False:
        raise Unclear("Phản hồi đặt hàng chưa nhận dạng được.")
    code = order.get("id") or order.get("order_id") or data.get("order_id")
    status = str(order.get("status") or data.get("status") or "").lower()
    goods = next((found for k in ("delivered", "delivery", "delivery_items", "items", "content", "accounts", "codes",
                                  "keys", "data", "details") if order.get(k) is not None and (found := lines(order[k]))), [])
    if code and status in WAITING:
        return "pending", str(code)
    if code and goods and status not in {"failed", "cancelled", "canceled", "refunded"}:
        return "delivered", str(code), goods
    raise Unclear("Phản hồi đặt hàng chưa nhận dạng được.")


def ozora_order(data):
    order = data.get("data") if isinstance(data, dict) and data.get("success") is True else None
    code, status = (order or {}).get("order_code"), str((order or {}).get("status") or "")
    if code and status == "COMPLETED":
        goods = [f"{field.get('label') or 'Tài khoản'}: {field.get('value')}" if field.get("label") else str(field.get("value"))
                 for item in order.get("items") or [] if isinstance(item, dict)
                 for field in (item.get("fields") or [{"value": item.get("raw")}]) if isinstance(field, dict) and field.get("value")]
        if goods:
            return "delivered", str(code), goods
    if code and status in {"PROCESSING", "NEEDS_ADMIN"}:
        return "pending", str(code)
    raise Unclear(f"Đơn {code or '?'} ở trạng thái {status or '?'}: cần đối soát.")


def khommo_order(data):
    order = (data.get("data") or {}).get("order") or data.get("data") or data.get("order") if isinstance(data, dict) else None
    code = (order or {}).get("orderNo") or (order or {}).get("order_no")
    status = str((order or {}).get("status") or "").lower()
    if code and data.get("ok") is not False:
        if status in DONE:
            goods = next((found for k in ("deliveryContent", "delivery", "deliveredItems", "accounts", "content", "codes", "keys")
                          if order.get(k) is not None and (found := lines(order[k]))), [])
            if goods:
                return "delivered", str(code), goods
        if status in WAITING:
            return "pending", str(code)
    raise Unclear(f"Đơn KhoMMO ở trạng thái {status or '?'}: cần đối soát.")


def lojinha_order(data):
    code = data.get("orderCode") if isinstance(data, dict) and data.get("ok") is True else None
    if code and data.get("status") == "COMPLETED":
        goods = [line for entry in (data.get("lines") if isinstance(data.get("lines"), list) else [data.get("delivery")])
                 if isinstance(entry, dict) for line in lines(entry.get("content"))]
        if goods:
            return "delivered", str(code), goods
    raise Unclear(f"Đơn lojinha {code or '?'} ở trạng thái {(data or {}).get('status', '?')}: cần đối soát.")


def vexoran_order(order):
    code = (order or {}).get("order_id") if isinstance(order, dict) else None
    if code and order.get("status") == "delivered" and isinstance(order.get("data"), str) and not order.get("delivery_files"):
        goods = lines(order["data"]) + ([f"Hướng dẫn: {order['delivery_instructions']}"] if order.get("delivery_instructions") else [])
        if goods:
            return "delivered", str(code), goods
    raise Unclear(f"Đơn Vexoran {code or '?'} ở trạng thái {(order or {}).get('status', '?')}: cần đối soát.")


def chipiti_order(order):
    code, status = ((order or {}).get("code"), str((order or {}).get("status") or "")) if isinstance(order, dict) else (None, "")
    if code and status == "delivered" and isinstance(order.get("items"), list) and (goods := lines(order["items"])):
        return "delivered", str(code), goods
    if code and status in {"pending", "delivering"}:
        return "pending", str(code)
    if code and status in {"failed", "expired"}:  # documented: never charged, or refunded
        return "refused", f"Đơn {code} {status}"
    raise Unclear(f"Đơn chipiti {code or '?'} ở trạng thái {status or '?'}: cần đối soát.")


def silvex_order(data):
    order = (data.get("order") or data) if isinstance(data, dict) else {}
    code = order.get("orderId") or order.get("id")
    status = str(order.get("status") or "").lower()
    if code and data.get("ok") is not False:
        goods = [line for entry in order.get("delivered") or [] for line in lines(entry if not isinstance(entry, dict) else entry.get("content"))]
        if status in {"completed", "delivered"} and goods:
            return "delivered", str(code), goods
        if status in {"completed", "delivered", "pending", "processing"}:
            return "pending", str(code)  # the order exists: look it up again
    raise Unclear(f"Đơn Silvex-AI ở trạng thái {status or '?'}: cần đối soát.")


def mailaobing_order(data):
    order = data.get("order") or data if isinstance(data, dict) else None
    order = order if isinstance(order, dict) else {}
    code, status = order.get("order_id") or order.get("id"), str(order.get("status") or "").lower()
    if code and status in WAITING:
        return "pending", str(code)
    if code and (status in DONE or not status):
        for k in ("accounts", "items", "delivered", "delivery", "content", "codes", "keys"):
            entries = order.get(k) if isinstance(order.get(k), list) else [order.get(k)]
            # only whole accounts as text: an account split into fields could lose one, such as its 2FA, on the way to the buyer
            if all(isinstance(e, str) or isinstance(e, dict) and isinstance(e.get("content"), str) for e in entries) and (goods := lines(entries)):
                return "delivered", str(code), goods
    raise Unclear(f"Đơn Mailaobing ở trạng thái {status or '?'}: cần đối soát.")


def doomsbot_order(data):
    order = data.get("order") or data if isinstance(data, dict) and data.get("success") is True else None
    order = order if isinstance(order, dict) else {}
    code, status = order.get("order_id") or order.get("id"), str(order.get("status") or "").lower()
    if code and (not status or status in DONE | WAITING):
        goods = lines(order.get("codes"))
        # an order without its codes yet exists all the same: look it up again
        return ("delivered", str(code), goods) if goods and status not in WAITING else ("pending", str(code))
    raise Unclear(f"Đơn Doomsbot ở trạng thái {status or '?'}: cần đối soát.")


def tgshop_order(data, reference):
    order = data.get("data") if isinstance(data, dict) and data.get("ok") is True else None
    order = order if isinstance(order, dict) and order.get("client_order_id") == reference else {}
    code, status = order.get("order_code"), str(order.get("status") or "").lower()
    if code and status in WAITING:
        return "pending", str(code)
    if code and status in DONE:
        entries = [entry if isinstance(entry, dict) else {} for entry in order.get("items") or []]
        # goods sent as a ZIP file cannot go out as text: no lines at all, so a person looks at the order
        text = all(entry.get("kind") == "text" for entry in entries)
        return "delivered", str(code), [line for entry in entries for line in lines(entry.get("content"))] if text else []
    raise Unclear(f"Đơn TGShop ở trạng thái {status or '?'}: cần đối soát.")


def error_code(data):
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    return str(error.get("code") if isinstance(error, dict) else error or "")


def purchase(kind, key, sku, quantity, reference, cost):
    """Buy at the source. Returns delivered / pending / refused, or raises Unclear when the order may exist."""
    number = int(sku) if sku.isdigit() else sku
    if kind == "sson":
        status, data = call(kind, key, "?action=order", {"product_id": number, "quantity": quantity, "external_order_id": reference})
        if 400 <= status < 500 and status not in {408, 409, 429}:
            return "refused", f"HTTP {status}"
        return generic_order(data) if status in {200, 201} else unclear(status)
    if kind == "cupponhub":
        status, data = call(kind, key, "?action=purchase", {"product": sku, "quantity": quantity}, {"Idempotency-Key": reference})
        if status in {400, 401, 402, 404, 413, 422} or (status == 409 and "idempot" not in error_code(data).lower()):
            return "refused", f"HTTP {status} {error_code(data)}".strip()
        return generic_order(data) if status in {200, 201} else unclear(status)
    if kind == "ozoraaastore":
        status, data = call(kind, key, "/orders", {"product_id": number, "quantity": quantity, "ref": reference})
        if status in {400, 401, 402, 404, 409}:
            return "refused", f"HTTP {status} {error_code(data)}".strip()
        return ozora_order(data) if status in {200, 201, 202} else unclear(status)
    if kind == "khommo":
        status, data = call(kind, key, "/orders", {"productId": sku, "quantity": quantity, "paymentMode": "VND"})
        if status in {400, 401, 404}:
            return "refused", f"HTTP {status} {error_code(data)}".strip()
        return khommo_order(data) if status in {200, 201} else unclear(status)
    if kind == "lojinha":
        status, data = call(kind, key, "/orders", {"productId": number, "quantity": quantity, "externalOrderId": reference})
        if error_code(data) in {"INVALID_API_KEY", "API_KEY_EXPIRED", "USER_BLOCKED", "PRODUCT_NOT_FOUND", "OUT_OF_STOCK",
                                "INVALID_QUANTITY", "INSUFFICIENT_BALANCE"}:
            return "refused", error_code(data)
        return lojinha_order(data) if status in {200, 201} else unclear(status)
    if kind == "vexoran":
        status, data = call(kind, key, "?action=order", {"product_id": sku, "quantity": quantity, "external_order_id": reference})
        if status == 200:
            return vexoran_order(data)
        data = data if isinstance(data, dict) else {}
        reason = str(data.get("reason") or "")
        if status in {400, 401, 402, 403, 404, 422} or (status == 409 and reason in {"out_of_stock", "insufficient_stock"}):
            return "refused", f"HTTP {status} {error_code(data)}".strip()
        if data.get("refund") in {"refunded", "processing"} and data.get("error") in {"Upstream delivery failed", "Stock allocation failed"}:
            return "refused", f"Đơn {data.get('order_id', '?')} đã hủy và hoàn tiền"
        if data.get("order_id"):
            return "pending", str(data["order_id"])  # e.g. waiting for the source's support: never send it again
        return unclear(status)
    if kind == "chipiti":
        status, data = call(kind, key, "/orders", {"productId": sku, "qty": quantity, "requestId": reference})
        if status in {200, 201, 202}:
            return chipiti_order((data or {}).get("order"))
        if 400 <= status < 500 and error_code(data) in {"invalid_request", "unauthorized", "insufficient_balance", "key_disabled",
                                                        "product_not_found", "order_failed", "out_of_stock", "qty_range",
                                                        "payload_too_large"}:
            return "refused", error_code(data)
        return unclear(status)
    if kind == "silvex":
        status, data = call(kind, key, "/order", {"productId": sku, "qty": quantity})
        if status in {400, 401, 404}:
            return "refused", f"HTTP {status} {error_code(data)}".strip()
        return silvex_order(data) if status in {200, 201} else unclear(status)
    if kind == "mailaobing":
        # It demands this header, but says nowhere that the same one returns the first order: not in IDEMPOTENT until it does.
        status, data = call(kind, key, "/orders", {"product_id": sku, "quantity": quantity}, {"Idempotency-Key": reference})
        if status in {400, 401, 402, 403, 404, 409, 422} and error_code(data) and "IDEMPOTENCY" not in error_code(data):
            return "refused", f"HTTP {status} {error_code(data)}"
        return mailaobing_order(data) if status in {200, 201, 202} else unclear(status)
    if kind == "doomsbot":
        status, data = call(kind, key, "/purchase", {"product_id": sku, "quantity": quantity}, {"Idempotency-Key": reference})
        # only the errors it documents, in its own shape: a bare 404 from a proxy says nothing about the order
        if status in {400, 401, 402, 404, 409} and error_code(data) and "idempot" not in error_code(data).lower():
            return "refused", f"HTTP {status} {error_code(data)}"
        return doomsbot_order(data) if status in {200, 201, 202} else unclear(status)
    if kind == "tgshop":
        # It wants the price we expect to pay and refuses any other, so a retry reads the price again too.
        price = next((product["price"] for product in fetch(kind, key)[1] if product["sku"] == sku), None)
        if not price or price * quantity > cost:
            return "refused", "price_changed"
        status, data = call(kind, key, "/orders", {"client_order_id": reference, "product_id": number, "quantity": quantity,
                                                   "expected_unit_price_vnd": int(price)})
        if 400 <= status < 500 and error_code(data) in {"unauthorized", "forbidden", "api_disabled", "product_unavailable", "price_changed",
                                                        "insufficient_balance", "out_of_stock", "limit_exceeded", "invalid_request",
                                                        "request_too_large", "delivery_too_large", "purchase_rejected"}:
            return "refused", error_code(data)
        return tgshop_order(data, reference) if status in {200, 201} else unclear(status)
    raise ValueError(kind)


def unclear(status):
    raise Unclear(f"Nguồn trả về HTTP {status}: chưa biết đơn đã tạo hay chưa.")


def lookup(kind, key, reference, code):
    """Find an order again: by its code once the source gave one, else by our reference. Returns delivered / pending
    / refused, ("missing",) when the source says no order has our reference, or raises Unclear."""
    if kind == "sson":
        raise ValueError(kind)  # no lookup: sending the same reference again is the documented way
    if kind == "cupponhub":
        status, data = call(kind, key, "?" + urlencode({"action": "order", "order_id": code}))
        return generic_order(data) if status == 200 else unclear(status)
    if kind == "ozoraaastore":
        status, data = call(kind, key, "/orders/" + quote(reference, safe=""))
        if status == 404 and error_code(data) == "ORDER_NOT_FOUND":
            return ("missing",)
        return ozora_order(data) if status == 200 else unclear(status)
    if kind == "khommo":
        status, data = call(kind, key, "/orders/" + quote(code, safe=""))
        return khommo_order(data) if status == 200 else unclear(status)
    if kind == "lojinha":
        if not code:
            status, data = call(kind, key, "/orders?" + urlencode({"externalOrderId": reference}))
            found = (data or {}).get("data") if status == 200 and isinstance(data, dict) else None
            if not isinstance(found, list) or any(not isinstance(row, dict) or row.get("externalOrderId") != reference for row in found):
                raise Unclear("Không lọc được đơn lojinha theo mã của mình: cần đối soát.")
            if not found:
                return ("missing",)
            code = str(found[0].get("orderCode"))
        status, data = call(kind, key, "/orders/" + quote(code, safe=""))
        return lojinha_order(data) if status == 200 else unclear(status)
    if kind == "vexoran":
        for page in range(10):  # 60 calls a minute per key: stay well inside it
            status, data = call(kind, key, "?" + urlencode({"action": "orders", "limit": 100, "offset": page * 100}))
            orders = (data or {}).get("orders") if status == 200 and isinstance(data, dict) else None
            if not isinstance(orders, list):
                return unclear(status)
            hit = next((row for row in orders if isinstance(row, dict) and (row.get("external_order_id") == reference
                                                                            or (code and row.get("order_id") == code))), None)
            if hit:
                return vexoran_order(hit)
            if len(orders) < 100:
                if code:
                    raise Unclear(f"Không thấy đơn {code} trong lịch sử Vexoran.")
                return ("missing",)
        raise Unclear("Không thấy đơn trong 1.000 đơn Vexoran gần nhất: cần đối soát.")
    if kind == "chipiti":
        path = "/orders/" + quote(code, safe="") if code else "/orders?" + urlencode({"requestId": reference})
        status, data = call(kind, key, path)
        if status == 404 and error_code(data) == "order_not_found" and not code:
            return ("missing",)
        order = (data or {}).get("order") if isinstance(data, dict) else None
        if status != 200 or (not code and (order or {}).get("requestId") != reference):
            return unclear(status)
        return chipiti_order(order)
    if kind == "silvex":
        status, data = call(kind, key, "/orders/" + quote(code, safe=""))
        return silvex_order(data) if status == 200 else unclear(status)
    if kind == "mailaobing":
        status, data = call(kind, key, "/orders/" + quote(code, safe=""))
        return mailaobing_order(data) if status == 200 else unclear(status)
    if kind == "doomsbot":
        status, data = call(kind, key, "/orders/" + quote(code, safe=""))
        return doomsbot_order(data) if status == 200 else unclear(status)
    if kind == "tgshop":
        status, data = call(kind, key, "/orders?" + urlencode({"client_order_id": reference}))
        if status == 404 and error_code(data) == "order_not_found":
            return ("missing",)
        return tgshop_order(data, reference) if status == 200 else unclear(status)
    raise ValueError(kind)


def find_lost_order(kind, key, order):
    """Follow up a purchase whose answer was lost, never sending it again: the first order for the same product and
    quantity made after this one was paid that no other shop order has (order["taken"]: their codes)."""
    status, data = call(kind, key, "/orders?page=1&limit=100")
    if status != 200:
        return unclear(status)
    since = order["confirmed_at"] - 30
    made = [(datetime.fromisoformat(row["createdAt"].replace("Z", "+00:00")).timestamp(), row["orderNo"]) for row in data["data"]
            if " ".join(row["productName"].split())[:180] == order["source_name"] and row["quantity"] == order["quantity"]
            and row["status"].lower() in DONE | WAITING and row["orderNo"] not in order["taken"]]
    found = min((row for row in made if since <= row[0] <= since + 3600), default=None)
    if found is None:
        raise Unclear("Chưa thấy đơn trong danh sách đơn của nguồn.")
    LOG.warning("Tìm lại được đơn %s %s cho %s", kind, found[1], order["order_id"])
    return "pending", found[1]


def outcome(result, quantity):
    if result[0] == "delivered":
        # fewer lines than units is a short delivery: a person looks at it
        return Fulfillment("fulfilled" if len(result[2]) >= quantity else "review", "\n".join(result[2]), result[1][:100])
    if result[0] == "pending":
        return Fulfillment("supplier_pending", provider_code=result[1][:100], delay=PENDING_CHECK_SECONDS)
    if result[0] == "refused":
        return Fulfillment("rejected")
    raise Unclear("Nguồn không còn thấy đơn.")


def fulfill(kind, key, order, rate, test=False):
    """Buy a paid order at a source, or follow it up. order["cost"] is what the reseller pays in VND: a source asking
    more than that now refuses the order before any money moves. An answer that leaves it open whether an order
    exists is only sent again where the source promises not to buy twice; elsewhere the operator checks it."""
    if test:
        return Fulfillment("fulfilled", "Đơn thử nghiệm.")
    if not key:
        return Fulfillment("review")
    sku, quantity, reference = order["product_id"].split(":", 1)[1], order["quantity"], order["order_id"]
    code, again, cost = order.get("provider_code"), order["attempts"] > 1, None
    try:
        if order["state"] == "supplier_pending":
            found = purchase(kind, key, sku, quantity, reference, order["cost"]) if kind == "sson" else lookup(kind, key, reference, code)
            return outcome(found, quantity)
        if not again:
            live = next((product for product in fetch(kind, key)[1] if product["sku"] == sku), None)
            price = live and vnd_price(live["price"], PROVIDERS[kind].currency, rate)
            if not price or price * quantity > order["cost"] or (live["stock"] is not None and live["stock"] < quantity):
                return Fulfillment("rejected")
            cost = price * quantity
        elif kind in FINDS_BY_REFERENCE:
            found = lookup(kind, key, reference, None)
            if found[0] != "missing":
                return outcome(found, quantity)
        elif kind in LISTS_ORDERS:
            return replace(outcome(find_lost_order(kind, key, order), quantity), delay=0)
        elif kind not in IDEMPOTENT:
            return Fulfillment("review")  # the bot stopped while buying: the first order may exist
        found = purchase(kind, key, sku, quantity, reference, order["cost"])
        if found[0] == "refused" and again and kind not in FINDS_BY_REFERENCE:
            return Fulfillment("review")  # e.g. no balance left because the first, unanswered order took it
        return replace(outcome(found, quantity), cost=cost)
    except CatalogError:
        return Fulfillment("queued", delay=60)  # only the price check raises this: nothing was bought
    except (Unclear, KeyError, AttributeError, TypeError, ValueError) as error:
        LOG.warning("Đơn %s ở %s, lần %s: %s", reference, kind, order["attempts"],
                    error if isinstance(error, Unclear) else type(error).__name__)
        if order["state"] == "supplier_pending":
            return Fulfillment("supplier_pending", provider_code=code, delay=PENDING_CHECK_SECONDS)
        if kind in LISTS_ORDERS and order["attempts"] < FIND_TRIES:
            return Fulfillment("sending", delay=30)
        return Fulfillment("sending", delay=60) if kind in IDEMPOTENT else Fulfillment("review")
