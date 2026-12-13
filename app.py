"""A starter billing site on the Zero-Bot reseller API.

Yours to change: the look, the login, the prices and, above all, the payment
step (pay_stub), which here only pretends. What it shows is the shape that
works:

  - the API key stays on this server (ZB_KEY), never in a page;
  - customers sign in here, to your own accounts; Zero-Bot never sees them;
  - an order is paid first, then fulfilled with an Idempotency-Key, so a
    retry after a timeout charges your wallet once;
  - the game panel signs your customer in through /sso/panel;
  - servers are kept in step by webhooks, with a sync every few minutes in
    case one is missed.
"""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

import zb

log = logging.getLogger("starter")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

SITE_NAME = os.environ.get("SITE_NAME", "My Hosting")
DB_PATH = os.environ.get("DB_PATH", "starter.db")
WEBHOOK_SECRET = os.environ.get("ZB_WEBHOOK_SECRET", "")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
SYNC_MINUTES = int(os.environ.get("SYNC_MINUTES", "10"))
# The payment step only pretends until you put your provider in pay_stub.
STUB_PAYMENTS = os.environ.get("STUB_PAYMENTS", "0") == "1"
SESSION_DAYS = 7

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))

# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  zb_customer_id INTEGER UNIQUE NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, csrf TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL,       -- buy | renew
  body TEXT NOT NULL, server_id INTEGER, price REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL,                                                      -- unpaid | paid | done | failed | check
  idem_key TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
  first_try_at INTEGER);                                                     -- first call with idem_key
CREATE TABLE IF NOT EXISTS servers (
  id INTEGER PRIMARY KEY, zb_customer_id INTEGER NOT NULL, row TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_seen (id TEXT PRIMARY KEY, at INTEGER NOT NULL);
"""


def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


with closing(db()) as _c:
    _c.executescript(SCHEMA)
    try:  # a database made before first_try_at
        _c.execute("ALTER TABLE orders ADD COLUMN first_try_at INTEGER")
    except sqlite3.OperationalError:
        pass  # already there
    _c.commit()


def now() -> int:
    return int(time.time())


# ---------------------------------------------------------------- accounts

def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + h.hex()


def check_password(pw: str, stored: str) -> bool:
    salt, h = stored.split(":")
    got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(got.hex(), h)


def current_user(request: Request):
    """(user row, session row) for the request's cookie, or (None, None)."""
    token = request.cookies.get("sid", "")
    if not token:
        return None, None
    with closing(db()) as c:
        s = c.execute("SELECT * FROM sessions WHERE token = ? AND expires_at > ?", (token, now())).fetchone()
        if not s:
            return None, None
        u = c.execute("SELECT * FROM users WHERE id = ?", (s["user_id"],)).fetchone()
    return u, s


def start_session(user_id: int, to: str) -> RedirectResponse:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    with closing(db()) as c:
        c.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (token, user_id, csrf, now() + SESSION_DAYS * 86400))
        c.commit()
    r = RedirectResponse(to, status_code=303)
    r.set_cookie("sid", token, max_age=SESSION_DAYS * 86400, httponly=True, secure=COOKIE_SECURE, samesite="lax")
    return r


def safe_next(to: str) -> str:
    """Only a path on this site, so a login link cannot send someone away.
    Browsers read a backslash as a slash and drop tabs and newlines, so
    "/\\evil.example" and "/<tab>/evil.example" are other sites too: a path
    with a backslash or any control character is refused."""
    if not to.startswith("/") or to.startswith("//") or "\\" in to:
        return "/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in to):
        return "/"
    u = urlparse(to)
    return to if not u.scheme and not u.netloc else "/"


def page(request: Request, name: str, **ctx):
    user, sess = current_user(request)
    return templates.TemplateResponse(request, name, {"site": SITE_NAME, "user": user, "csrf": sess["csrf"] if sess else "", **ctx})


def need_user(request: Request, csrf: str | None = None):
    """The signed-in user, or a redirect to /login. With csrf (a POST), the
    form's token must be the session's."""
    user, sess = current_user(request)
    if not user:
        return None, RedirectResponse("/login?" + urlencode({"next": request.url.path}), status_code=303)
    if csrf is not None and not hmac.compare_digest(csrf, sess["csrf"]):
        return None, PlainTextResponse("Form expired; go back and try again.", status_code=403)
    return user, None


USERNAME = re.compile(r"^[a-z0-9_-]{3,30}$")


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    return page(request, "signup.html", error="", form={})


@app.post("/signup")
def signup(request: Request, email: str = Form(...), username: str = Form(...), first_name: str = Form(...),
           last_name: str = Form(...), password: str = Form(...)):
    form = {"email": email.strip().lower(), "username": username.strip().lower(),
            "first_name": first_name.strip(), "last_name": last_name.strip()}
    if len(password) < 10:
        return page(request, "signup.html", error="Use a password of at least 10 characters.", form=form)
    if not USERNAME.match(form["username"]):
        return page(request, "signup.html", error="Username: 3 to 30 of a-z, 0-9, - and _.", form=form)
    with closing(db()) as c:
        if c.execute("SELECT 1 FROM users WHERE email = ?", (form["email"],)).fetchone():
            return page(request, "signup.html", error="That email has an account; sign in.", form=form)
    # The Zero-Bot customer first: without it this account could buy nothing.
    # Its set-password link is not needed: your customers sign in here.
    try:
        made, _ = zb.call("POST", "/customers", {"email": form["email"], "username": form["username"],
                                                  "firstName": form["first_name"], "lastName": form["last_name"]})
    except zb.ZBError as e:
        made = orphan_customer(form["email"]) if e.status == 409 else None
        if not made:
            return page(request, "signup.html", error=e.message, form=form)
    try:
        with closing(db()) as c:
            cur = c.execute("INSERT INTO users (email, pw_hash, zb_customer_id, created_at) VALUES (?, ?, ?, ?)",
                            (form["email"], hash_password(password), made["id"], now()))
            c.commit()
            uid = cur.lastrowid
    except sqlite3.IntegrityError:
        # A second submit of the same form got here first.
        return page(request, "signup.html", error="That email has an account; sign in.", form=form)
    return start_session(uid, "/")


# How new a Zero-Bot customer must be to count as a signup's orphan: one is
# made a moment before the save that failed.
ORPHAN_MINUTES = 60


def orphan_customer(email: str):
    """The Zero-Bot customer with this email that no account here has: a
    signup made it, then could not save its account (a double submit, a
    locked database). Without this every later signup with the email gets
    Zero-Bot's 409 and the address is locked out.

    Only a customer made within ORPHAN_MINUTES, with no servers, is taken.
    This starter does not verify addresses, so anyone may sign up with any
    email: taking an older one would hand a stranger a customer you made
    from the dashboard, or one whose servers were deleted, and through
    /sso/panel their panel account. A minutes-old one is a signup's own."""
    for row in zb.all_pages("/customers", q=email):
        if (row.get("email") or "").lower() != email or row.get("servers") or not just_made(row.get("createdAt")):
            continue
        with closing(db()) as c:
            if not c.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (row["id"],)).fetchone():
                return row
    return None


def just_made(created_at) -> bool:
    """createdAt (RFC 3339, from Zero-Bot) is within ORPHAN_MINUTES of now.
    Missing or unreadable is not."""
    try:
        made = datetime.fromisoformat(str(created_at).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return abs(time.time() - made) <= ORPHAN_MINUTES * 60


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    return page(request, "login.html", error="", next=safe_next(next))


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/")):
    with closing(db()) as c:
        u = c.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
    if not u or not check_password(password, u["pw_hash"]):
        return page(request, "login.html", error="Wrong email or password.", next=safe_next(next))
    return start_session(u["id"], safe_next(next))


@app.post("/logout")
def logout(request: Request):
    token = request.cookies.get("sid", "")
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE token = ?", (token,))
        c.commit()
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie("sid")
    return r


# ---------------------------------------------------------------- panel sign-in

@app.get("/sso/panel")
def sso_panel(request: Request, state: str = "", panel: str = ""):
    """The game panel sends a signed-out customer here (set this site as
    "Your own billing site" in the Zero-Bot dashboard). Once we know who they
    are, Zero-Bot gives a one-use address that signs them in there."""
    if not state:
        return PlainTextResponse("Missing state.", status_code=400)
    user, _ = current_user(request)
    if not user:
        back = "/sso/panel?" + urlencode({"state": state, "panel": panel})
        return RedirectResponse("/login?" + urlencode({"next": back}), status_code=303)
    try:
        data, _ = zb.call("POST", f"/customers/{user['zb_customer_id']}/panel-sso", {"state": state, "panel": panel})
    except zb.ZBError as e:
        log.warning("panel-sso for user %s: %s", user["id"], e)
        return PlainTextResponse(f"Could not sign you in to the panel: {e.message}", status_code=502)
    url = data.get("url", "")
    if urlparse(url).scheme != "https":
        return PlainTextResponse("Could not sign you in to the panel.", status_code=502)
    return RedirectResponse(url, status_code=303)


# ---------------------------------------------------------------- servers

def my_servers(user) -> list[dict]:
    with closing(db()) as c:
        rows = c.execute("SELECT row FROM servers WHERE zb_customer_id = ? ORDER BY id DESC", (user["zb_customer_id"],)).fetchall()
    return [json.loads(r["row"]) for r in rows]


def store_server(row: dict):
    with closing(db()) as c:
        c.execute("INSERT INTO servers VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET row = excluded.row, "
                  "zb_customer_id = excluded.zb_customer_id, updated_at = excluded.updated_at",
                  (row["id"], row["userId"], json.dumps(row), now()))
        c.commit()


def refresh_server(server_id: int):
    """One server from the API into the cache; a deleted one is dropped."""
    try:
        row = zb.get(f"/servers/{server_id}")
    except zb.ZBError as e:
        if e.status == 404:
            row = None
        else:
            raise
    if row is None or row.get("status") == "deleted":
        with closing(db()) as c:
            c.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            c.commit()
        return
    store_server(row)


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    user, go = need_user(request)
    if go:
        return go
    with closing(db()) as c:
        orders = c.execute("SELECT * FROM orders WHERE user_id = ? AND status != 'done' ORDER BY id DESC LIMIT 10",
                           (user["id"],)).fetchall()
    return page(request, "home.html", servers=my_servers(user), orders=orders)


# ---------------------------------------------------------------- orders

def catalog():
    """What this shop sells: the plans of the tiers it may sell, and where."""
    me = zb.get("/me")
    allowed = {t.strip() for t in (me["tenant"].get("allowedTiers") or "").split(",") if t.strip()}
    plans = [p for p in zb.get("/plans").get("data", []) if not allowed or p.get("tier") in allowed]
    return plans, zb.get("/eggs").get("data", []), zb.get("/nodes").get("data", [])


# What Zero-Bot charges your wallet depends on where the server runs: a
# location can price a plan above its list price, a node can add a monthly
# surcharge, and a server renews at its own recorded price. So your price
# is a markup on the most Zero-Bot can charge, never on the list price,
# and that most is sent as expectedTotal: if Zero-Bot would charge more
# (a price changed), it refuses (409) instead, and nothing is taken.
MARKUP = 1.3  # 30% on top. Change it.

CYCLE_DAYS = {"weekly": 7, "15days": 15, "monthly": 30, "quarterly": 90, "semiannual": 180, "yearly": 365}
CYCLE_ALIASES = {"3months": "quarterly", "3month": "quarterly", "6months": "semiannual", "6month": "semiannual",
                 "semi-annual": "semiannual", "semiannually": "semiannual", "biannual": "semiannual",
                 "annual": "yearly", "annually": "yearly", "1year": "yearly", "15day": "15days",
                 "fortnightly": "15days"}


def cycle_days(cycle: str) -> int:
    c = (cycle or "").lower()
    return CYCLE_DAYS.get(CYCLE_ALIASES.get(c, c), 30)  # Zero-Bot reads an unknown cycle as monthly


def up_to_cent(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def surcharge(monthly: float, cycle: str) -> float:
    """A monthly surcharge for one cycle, as Zero-Bot prorates it."""
    return float(monthly or 0) * cycle_days(cycle) / 30


def buy_cost(plan: dict, node: dict | None) -> float:
    """The most one cycle of plan on node costs your wallet: the dearest
    location's price (priceTo, or preorderTo for a pre-order) plus the
    node's surcharge."""
    base = max(float(plan.get("priceTo") or plan.get("price") or 0), float(plan.get("preorderTo") or 0))
    return up_to_cent(base + surcharge((node or {}).get("addedCost"), plan.get("billingCycle")))


def renew_cost(server: dict) -> float:
    """What one renewal of server costs your wallet: renewalCost, as Zero-Bot
    works it out and charges it. Without it (an older API), its own renewal
    price, else the plan's, plus the node's surcharge and the server's extra;
    the plan's list price can be short of where the server runs, and then
    the renewal is refused (409) rather than charged more."""
    if server.get("renewalCost"):
        return up_to_cent(float(server["renewalCost"]))
    plan = server.get("plan") or {}
    base = float(server.get("renewalPrice") or 0) or float(plan.get("price") or 0)
    extra = float((server.get("node") or {}).get("addedCost") or 0) + float(server.get("extraRenewalPrice") or 0)
    return up_to_cent(base + surcharge(extra, plan.get("billingCycle")))


def your_price(cost: float) -> float:
    return round(cost * MARKUP, 2)


@app.get("/order", response_class=HTMLResponse)
def order_page(request: Request):
    user, go = need_user(request)
    if go:
        return go
    plans, eggs, nodes = catalog()
    for p in plans:
        # From: the cheapest location, before a node's surcharge. The order
        # page shows the whole price for the node picked, before paying.
        p["yourPrice"] = your_price(float(p.get("priceFrom") or p.get("price") or 0))
    return page(request, "order.html", plans=plans, eggs=eggs, nodes=nodes, error="")


def new_order(user, kind: str, body: dict, price: float, server_id: int | None = None) -> int:
    # The key is made once, with the order, and sent on every try: Zero-Bot
    # charges your wallet once however many times it is retried.
    key = f"{kind}-{secrets.token_hex(12)}"
    with closing(db()) as c:
        cur = c.execute("INSERT INTO orders (user_id, kind, body, server_id, price, status, idem_key, created_at) "
                        "VALUES (?, ?, ?, ?, ?, 'unpaid', ?, ?)",
                        (user["id"], kind, json.dumps(body), server_id, price, key, now()))
        c.commit()
        return cur.lastrowid


@app.post("/order")
def order(request: Request, csrf: str = Form(...), name: str = Form(...), plan_id: int = Form(...),
          egg_id: int = Form(...), node_id: int = Form(...)):
    user, go = need_user(request, csrf)
    if go:
        return go
    plans, _, nodes = catalog()
    plan = next((p for p in plans if p["id"] == plan_id), None)
    node = next((n for n in nodes if n["id"] == node_id), None)
    if not plan or not node:
        return PlainTextResponse("No such plan or location.", status_code=400)
    cost = buy_cost(plan, node)
    body = {"name": name.strip()[:60] or "server", "planId": plan_id, "eggId": egg_id, "nodeId": node_id, "cycles": 1,
            "expectedTotal": cost}
    oid = new_order(user, "buy", body, your_price(cost))
    return RedirectResponse(f"/orders/{oid}", status_code=303)


@app.post("/servers/{server_id}/renew")
def renew(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = need_user(request, csrf)
    if go:
        return go
    mine = next((s for s in my_servers(user) if s["id"] == server_id), None)
    if not mine:
        return PlainTextResponse("No such server.", status_code=404)
    cost = renew_cost(mine)
    oid = new_order(user, "renew", {"cycles": 1, "expectedTotal": cost}, your_price(cost), server_id)
    return RedirectResponse(f"/orders/{oid}", status_code=303)


def my_order(user, oid: int):
    with closing(db()) as c:
        return c.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?", (oid, user["id"])).fetchone()


@app.get("/orders/{oid}", response_class=HTMLResponse)
def order_view(request: Request, oid: int):
    user, go = need_user(request)
    if go:
        return go
    o = my_order(user, oid)
    if not o:
        return PlainTextResponse("No such order.", status_code=404)
    return page(request, "pay.html", order=o, body=json.loads(o["body"]), stub=STUB_PAYMENTS)


def pay_stub(order) -> bool:
    """YOUR PAYMENT PROVIDER GOES HERE. Start the payment, and mark the order
    paid only from the provider's own confirmation (its webhook or a
    verified callback), never from what the customer's browser says. This
    starter marks it paid when STUB_PAYMENTS=1, for trying it out."""
    return STUB_PAYMENTS


@app.post("/orders/{oid}/pay")
def pay(request: Request, oid: int, csrf: str = Form(...)):
    user, go = need_user(request, csrf)
    if go:
        return go
    o = my_order(user, oid)
    if not o or o["status"] != "unpaid":
        return RedirectResponse(f"/orders/{oid}", status_code=303)
    if not pay_stub(o):
        return PlainTextResponse("Payments are not set up yet.", status_code=501)
    with closing(db()) as c:
        c.execute("UPDATE orders SET status = 'paid' WHERE id = ? AND status = 'unpaid'", (oid,))
        c.commit()
    fulfil(oid)
    return RedirectResponse(f"/orders/{oid}", status_code=303)


_fulfil_lock = threading.Lock()


# Zero-Bot keeps an Idempotency-Key for 24 hours from its first request. A
# retry after that could be charged again, so an order not settled within
# RETRY_HOURS of its first try waits for you instead. From the first try,
# not from the order: one paid a day after it was made has its whole window.
RETRY_HOURS = 20


def in_flight(e: zb.ZBError) -> bool:
    """A 409 that means "the first request with this key has not finished":
    ask again later with the same key."""
    m = e.message.lower()
    return e.status == 409 and ("still running" in m or "already in progress." in m)


def outcome_unknown(e: zb.ZBError) -> bool:
    """An answer that does not say whether your wallet was charged: a 5xx,
    which includes Cloudflare's 52x (the request may have finished behind
    it), a 408, and a 429 (the rate limit; nothing ran, but the order is
    still wanted). Ask again later with the same key. Any other 4xx is a
    refusal, and a refusal took nothing. A 409 "is not known" is Zero-Bot
    saying the first request with this key was lost and may have been
    charged: it waits too, and goes to 'check' with the rest."""
    return e.status >= 500 or e.status in (408, 429) or (e.status == 409 and "is not known" in e.message.lower())


def fulfil(oid: int):
    """A paid order, done on Zero-Bot. Safe to call again (the sync does, for
    one a crash or timeout left 'paid'): the same Idempotency-Key is sent,
    so your wallet is charged once."""
    with _fulfil_lock:
        with closing(db()) as c:
            o = c.execute("SELECT o.*, u.zb_customer_id FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id = ?",
                          (oid,)).fetchone()
        if not o or o["status"] != "paid":
            return
        first_try = o["first_try_at"]
        if first_try is None:
            first_try = now()
            with closing(db()) as c:
                c.execute("UPDATE orders SET first_try_at = ? WHERE id = ? AND first_try_at IS NULL", (first_try, oid))
                c.commit()
        if now() - first_try > RETRY_HOURS * 3600:
            # Neither done nor refused within the key's life: check your
            # wallet history on Zero-Bot (GET /transactions) before you
            # refund, or finish it by hand.
            log.error("order %s: not settled after %d hours; check it by hand", oid, RETRY_HOURS)
            with closing(db()) as c:
                c.execute("UPDATE orders SET status = 'check', error = ? WHERE id = ?",
                          ("We are checking this order by hand.", oid))
                c.commit()
            return
        _fulfil(o)
    # After the order is saved: one connection writes at a time in SQLite.
    if o["kind"] == "renew":
        try:
            refresh_server(o["server_id"])
        except Exception as e:  # noqa: BLE001 - the sync catches up
            log.warning("order %s: refresh server: %s", oid, e)


def _fulfil(o):
    oid, body = o["id"], json.loads(o["body"])
    with closing(db()) as c:
        try:
            if o["kind"] == "buy":
                row, _ = zb.call("POST", f"/customers/{o['zb_customer_id']}/servers", body, idempotency_key=o["idem_key"])
                c.execute("UPDATE orders SET status = 'done', server_id = ? WHERE id = ?", (row["id"], oid))
                c.commit()
                store_server(row)
            else:
                zb.call("POST", f"/servers/{o['server_id']}/renew", body, idempotency_key=o["idem_key"])
                c.execute("UPDATE orders SET status = 'done' WHERE id = ?", (oid,))
        except httpx.HTTPError as e:
            # Unknown outcome: stays 'paid', and the sync tries again with the same key.
            log.warning("order %s: %s, will retry", oid, e)
            c.execute("UPDATE orders SET error = ? WHERE id = ?", ("Still working on it.", oid))
        except zb.ZBError as e:
            if in_flight(e) or outcome_unknown(e):
                # Still running on Zero-Bot, or no answer that says; the sync
                # retries with the same key.
                log.warning("order %s: %s, will retry", oid, e)
                c.execute("UPDATE orders SET error = ? WHERE id = ?", ("Still working on it.", oid))
            else:
                # Refused, and nothing was charged. Refund your customer here.
                log.error("order %s refused: %s", oid, e)
                c.execute("UPDATE orders SET status = 'failed', error = ? WHERE id = ?", (e.message, oid))
        c.commit()


# ---------------------------------------------------------------- webhooks

@app.post("/webhooks/zero-bot")
async def webhook(request: Request):
    """Set https://<this site>/webhooks/zero-bot as the webhook in the
    Zero-Bot dashboard, and its secret as ZB_WEBHOOK_SECRET."""
    raw = await request.body()
    # The rest is SQLite and a blocking API call: in a worker thread, so
    # the site keeps answering while it runs.
    return await run_in_threadpool(handle_webhook, raw, request.headers.get("Webhook-Signature", ""),
                                   request.headers.get("Webhook-Id", ""))


def handle_webhook(raw: bytes, signature: str, event_id: str):
    if not zb.verify_webhook(WEBHOOK_SECRET, raw, signature):
        return PlainTextResponse("bad signature", status_code=401)
    with closing(db()) as c:
        # A retry carries the same id: act once.
        if c.execute("INSERT OR IGNORE INTO webhook_seen VALUES (?, ?)", (event_id, now())).rowcount == 0:
            return PlainTextResponse("seen")
        c.commit()
    event = json.loads(raw)
    sid = (event.get("data") or {}).get("serverId")
    log.info("webhook %s %s server %s", event_id, event.get("type"), sid)
    if sid:
        # The event says what happened; the server's full row (its panel
        # link, plan) comes from the API.
        try:
            refresh_server(int(sid))
        except Exception as e:  # noqa: BLE001 - the sync catches up
            log.warning("webhook %s: refresh server %s: %s", event_id, sid, e)
    if event.get("type") == "wallet.low_balance":
        # Your Zero-Bot wallet does not hold the auto-renewals due before
        # `until`: top it up before they fail. Sent at most once a day.
        d = event.get("data") or {}
        log.warning("Zero-Bot wallet is %s short of %s needed for %s auto-renewal(s) before %s: top it up",
                    d.get("short"), d.get("needed"), d.get("servers"), d.get("until"))
    # server.auto_renew_failed: your wallet was short. Top it up, and tell
    # your customer if you want to. server.expired: ask your customer to pay.
    return PlainTextResponse("ok")


# ---------------------------------------------------------------- sync

def sync_once():
    """Every server from the API into the cache, and paid orders finished.
    Webhooks keep the cache fresh between runs; this catches a missed one."""
    seen = set()
    for row in zb.all_pages("/servers"):
        store_server(row)
        seen.add(row["id"])
    with closing(db()) as c:
        for r in c.execute("SELECT id FROM servers").fetchall():
            if r["id"] not in seen:
                c.execute("DELETE FROM servers WHERE id = ?", (r["id"],))
        c.execute("DELETE FROM webhook_seen WHERE at < ?", (now() - 7 * 86400,))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),))
        c.commit()
        paid = [r["id"] for r in c.execute("SELECT id FROM orders WHERE status = 'paid'").fetchall()]
    for oid in paid:
        fulfil(oid)


def sync_loop():
    while True:
        try:
            sync_once()
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log.warning("sync: %s", e)
        time.sleep(SYNC_MINUTES * 60)


@app.on_event("startup")
def start_sync():
    if os.environ.get("SYNC", "1") != "0":
        threading.Thread(target=sync_loop, daemon=True).start()
