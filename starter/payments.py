"""PayStation (Bangladesh) payments: start a hosted checkout, ask what
happened to it, and settle the order on that answer.

This is the one payment provider this starter ships an example for. It is
off unless PAYSTATION_MERCHANT_ID, PAYSTATION_PASSWORD and SITE_URL are set
(see README); without them the pay page says payments are not set up yet,
or marks the order paid when STUB_PAYMENTS=1.

PayStation signs nothing. The query the customer's browser comes back with
is only a hint: every confirmation asks PayStation's status API over HTTPS
and settles only a `success` answer for at least the order's price. The
merchant credentials stay on this server and never reach a page or a log.
"""

import base64
import logging
import secrets
import time
from contextlib import closing
from urllib.parse import urlparse

import httpx

from starter import config, orders
from starter.db import db

log = logging.getLogger("starter")

LIVE = "https://api.paystation.com.bd"
SANDBOX = "https://sandbox.paystation.com.bd"
TIMEOUT = 15.0

# PayStation's status codes.
CODE_OK = "200"
CODE_NOT_FOUND = "2001"
CODE_DUPLICATE = "1008"

# PayStation insists on a phone number; this is the one Zero-Bot's own
# billing app sends when it has none.
PLACEHOLDER_PHONE = "01700000000"


class PayStationError(Exception):
    """PayStation did not answer, or answered something unusable."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


def enabled() -> bool:
    return bool(config.PAYSTATION_MERCHANT_ID and config.PAYSTATION_PASSWORD and config.SITE_URL)


def _base() -> str:
    return SANDBOX if config.PAYSTATION_SANDBOX else LIVE


def _fmt_amount(amount: float) -> str:
    """Whole taka as an integer, anything else with its decimals (the way
    PayStation's examples send payment_amount)."""
    s = f"{amount:.2f}".rstrip("0").rstrip(".")
    return s or "0"


def new_reference() -> str:
    """Our invoice number for a payment: unique forever (PayStation refuses
    a reused number with 1008) and unguessable."""
    raw = base64.b32encode(secrets.token_bytes(5)).decode().rstrip("=")
    return f"WH-PS-{int(time.time() * 1000)}-{raw}"


def _send(path: str, data: dict | None = None, headers: dict | None = None):
    """POST to PayStation and return (http_status, parsed_json). A 5xx,
    429, transport error or unreadable answer is a PayStationError."""
    h = {"Accept": "application/json"}
    if headers:
        h.update(headers)
    try:
        with httpx.Client(timeout=TIMEOUT) as c:
            r = c.post(_base() + path, data=data, headers=h)
    except httpx.HTTPError as e:
        raise PayStationError(f"transport: {e}") from e
    if r.status_code >= 500 or r.status_code == 429:
        raise PayStationError(f"http {r.status_code}")
    try:
        body = r.json()
    except ValueError as e:
        raise PayStationError(f"http {r.status_code}, unreadable body") from e
    if not isinstance(body, dict):
        raise PayStationError(f"http {r.status_code}, body is not an object")
    return r.status_code, body


def _flex(v) -> str:
    """PayStation sends codes and amounts as a string or a number."""
    if v is None:
        return ""
    return str(v).strip()


def _amount(v) -> float | None:
    s = _flex(v).replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_status(s: str) -> str:
    """PayStation's trx_status as one word. Its spelling is not stable
    ("Success", "success", "successful"); anything unrecognised is unknown
    and never paid."""
    word = (s or "").strip().lower()
    if word in ("success", "successful", "completed", "complete"):
        return "success"
    if word in ("processing", "pending", "initiated"):
        return "processing"
    if word in ("failed", "fail", "failure"):
        return "failed"
    if word in ("cancelled", "canceled", "cancel"):
        return "cancelled"
    if word in ("refund", "refunded"):
        return "refunded"
    return "unknown"


def initiate(oid: int, price: float, ref: str, user) -> str:
    """Start a hosted checkout for an order and return PayStation's https
    payment URL."""
    email = ""
    if user is not None:
        try:
            email = user["email"] or ""
        except (KeyError, IndexError):
            email = ""
    form = {
        "merchantId": config.PAYSTATION_MERCHANT_ID,
        "password": config.PAYSTATION_PASSWORD,
        "invoice_number": ref,
        "currency": "BDT",
        "payment_amount": _fmt_amount(price),
        "pay_with_charge": "0",
        "reference": f"ORDER-{oid}",
        "cust_name": email.split("@")[0] if email else "Customer",
        "cust_phone": PLACEHOLDER_PHONE,
        "cust_email": email,
        "callback_url": config.SITE_URL + "/payments/paystation/callback",
        "checkout_items": f"Server order #{oid}",
    }
    _status, body = _send("/initiate-payment", data=form)
    code = _flex(body.get("status_code"))
    url = body.get("payment_url") or ""
    if code == CODE_DUPLICATE:
        # This order's invoice number already exists at PayStation: the
        # customer opened the checkout before. Do not start a second one.
        raise PayStationError("this order already has an open PayStation checkout", code="duplicate")
    if code != CODE_OK or not url:
        raise PayStationError(body.get("message") or f"status {code or 'none'}", code=code)
    u = urlparse(url)
    if u.scheme != "https":
        raise PayStationError("payment_url is not an https URL")
    return url


def status(ref: str) -> dict:
    """Ask PayStation about our invoice number. An invoice it does not know
    (2001) is pending, not an error: it was never paid."""
    _status, body = _send("/transaction-status", data={"invoice_number": ref},
                          headers={"merchantId": config.PAYSTATION_MERCHANT_ID})
    code = _flex(body.get("status_code"))
    if code == CODE_NOT_FOUND:
        return {"state": "processing", "raw": "not found", "amount": 0.0, "trx_id": "", "invoice_number": ref}
    data = body.get("data")
    if code != CODE_OK or not isinstance(data, dict):
        raise PayStationError(body.get("message") or f"status {code or 'none'}")
    invoice = _flex(data.get("invoice_number"))
    if invoice and invoice != ref:
        raise PayStationError(f"asked about {ref!r}, answer is about {invoice!r}")
    amount = _amount(data.get("trx_amount"))
    if amount is None:
        amount = _amount(data.get("payment_amount"))
    raw = data.get("trx_status") or ""
    return {"state": normalize_status(raw), "raw": raw, "amount": amount if amount is not None else 0.0,
            "trx_id": _flex(data.get("trx_id")), "invoice_number": ref}


def order_by_ref(ref: str):
    """The order a PayStation invoice belongs to, if any."""
    if not ref:
        return None
    with closing(db()) as c:
        return c.execute("SELECT * FROM orders WHERE pay_ref = ? AND pay_ref != '' ORDER BY id DESC LIMIT 1",
                         (ref,)).fetchone()


def _settle(o) -> str:
    """Mark a verified, fully paid order paid and finish it on Zero-Bot."""
    with closing(db()) as c:
        cur = c.execute("UPDATE orders SET status = 'paid' WHERE id = ? AND status = 'unpaid'", (o["id"],))
        c.commit()
    if cur.rowcount == 0:
        # Another callback or the Check button settled it first.
        return "paid"
    orders.fulfil(o["id"])
    return "paid"


def confirm(o) -> str:
    """Ask PayStation what happened to an order's payment and act on it:
    'paid', 'pending', 'failed', 'refused' (the paid amount is short), or
    'error' (PayStation could not be asked). Only a verified success for at
    least the order's price settles and fulfils it, once."""
    if o["status"] != "unpaid":
        return "paid" if o["status"] in ("paid", "done") else "failed"
    ref = o["pay_ref"] or ""
    if not ref:
        return "error"
    try:
        res = status(ref)
    except PayStationError as e:
        log.warning("order %s: paystation status (%s): %s", o["id"], ref, e)
        return "error"
    if res["state"] == "success":
        if res["amount"] < float(o["price"]) - 0.01:
            log.error("order %s: paystation reports %.2f paid for %.2f; not settled",
                      o["id"], res["amount"], float(o["price"]))
            return "refused"
        return _settle(o)
    if res["state"] in ("failed", "cancelled", "refunded"):
        return "failed"
    return "pending"
