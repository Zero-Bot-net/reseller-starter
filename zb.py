"""The Zero-Bot reseller API, as this starter uses it.

Every call carries the key from the environment (ZB_KEY); it never reaches a
browser. Errors come back as ZBError with the API's own message, which is
always in the "error" field.
"""

import hashlib
import hmac
import os
import time

import httpx

API = os.environ.get("ZB_API", "https://zero-bot.net/api/reseller/v1").rstrip("/")
# Where Zero-Bot's auth API lives: the reseller API's site unless told otherwise.
SITE = os.environ.get("ZB_SITE", "").rstrip("/") or API.split("/api/", 1)[0]


class ZBError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


def _client() -> httpx.Client:
    key = os.environ.get("ZB_KEY", "")
    if not key.startswith("zbr_"):
        raise RuntimeError("ZB_KEY is not set (a reseller API key, zbr_...)")
    return httpx.Client(base_url=API, timeout=30, headers={"Authorization": f"Bearer {key}"})


def call(method: str, path: str, body=None, idempotency_key: str | None = None, params=None):
    """One API call; the answer's JSON, or ZBError. A network error is
    raised as httpx.HTTPError: for a charging call, retry with the same
    idempotency_key and it is charged once."""
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    with _client() as c:
        r = c.request(method, path, json=body, headers=headers, params=params)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        msg = data.get("error") if isinstance(data, dict) else None
        raise ZBError(r.status_code, msg or r.reason_phrase)
    return data, r.headers


def get(path: str, **params):
    return call("GET", path, params=params or None)[0]


def reset_password(token: str, new_password: str):
    """Finish a set-password link the reseller API made for a customer.
    Zero-Bot's own auth API checks the token and sets the password (and the
    panel's copy); its message comes back as ZBError."""
    try:
        r = httpx.post(SITE + "/api/auth/reset-password",
                       json={"token": token, "newPassword": new_password}, timeout=30)
    except httpx.HTTPError as e:
        raise ZBError(502, "Zero-Bot did not answer. Try again in a moment.") from e
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        msg = data.get("message") if isinstance(data, dict) else None
        raise ZBError(r.status_code, msg or r.reason_phrase)
    return data


def all_pages(path: str, page: int = 100, **params):
    """Every row of a paged list (GET /servers, /customers, /transactions),
    following X-Next-Before."""
    before = None
    while True:
        q = dict(params, limit=page)
        if before:
            q["before"] = before
        rows, headers = call("GET", path, params=q)
        yield from rows
        before = headers.get("X-Next-Before")
        if not before:
            return


# ---------------------------------------------------------------- webhooks

MAX_AGE = 300  # seconds; an older signature is refused (replay)


def verify_webhook(secret: str, raw_body: bytes, signature_header: str, now: float | None = None) -> bool:
    """Webhook-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<body>")>."""
    if not secret or not signature_header:
        return False
    parts = dict(p.split("=", 1) for p in signature_header.split(",") if "=" in p)
    try:
        t = int(parts.get("t", ""))
    except ValueError:
        return False
    if abs((now or time.time()) - t) > MAX_AGE:
        return False
    want = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, parts.get("v1", ""))
