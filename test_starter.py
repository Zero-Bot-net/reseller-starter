"""python -m pytest -q: the starter against a fake Zero-Bot API."""

import base64
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone

os.environ.update(DB_PATH=tempfile.mkstemp(suffix=".db")[1], ZB_KEY="zbr_test", ZB_WEBHOOK_SECRET="whsec_test",
                  STUB_PAYMENTS="1", SYNC="0", COOKIE_SECURE="0")

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as starter  # noqa: E402
import zb  # noqa: E402
from starter import catalog, config, payments  # noqa: E402


_ids = iter(range(500, 10_000))

PLANS = [
    {"id": 1, "name": "Starter", "tier": "basic", "panelId": 1, "planType": "server", "price": 100, "priceTo": 100,
     "memory": 1024, "billingCycle": "monthly"},
    {"id": 2, "name": "Big", "tier": "premium", "panelId": 1, "planType": "server", "price": 500, "priceTo": 500,
     "memory": 8192, "billingCycle": "monthly"},
    {"id": 3, "name": "Starter Plus", "tier": "basic", "panelId": 1, "planType": "server", "price": 150, "priceTo": 160,
     "memory": 2048, "billingCycle": "monthly"},
    {"id": 4, "name": "Elsewhere", "tier": "basic", "panelId": 2, "planType": "server", "price": 120, "priceTo": 120,
     "memory": 1024, "billingCycle": "monthly"},
    {"id": 5, "name": "App", "tier": "basic", "panelId": 1, "planType": "app", "price": 110, "priceTo": 110,
     "memory": 512, "billingCycle": "monthly"},
]


class FakeZB:
    """Records every call; answers like the API."""

    def __init__(self):
        self.calls = []
        self.fail_next_with = None
        self.fail_route = {}
        self.servers = {}
        self.customers = []
        self.eggs = [{"id": 1, "name": "python3", "panelId": 1}]
        self.nodes = [{"id": 1, "name": "x", "panelId": 1, "tier": "basic", "sellable": True, "addedCost": 0}]
        # allowedTiers stays "basic" so signup/catalog tests keep their tier
        # filter; the dashboard test raises it to check both tiers render.
        self.me = {"tenant": {"id": 4, "name": "E2E Reseller", "prefix": "rese2e", "status": "active",
                              "allowedTiers": "basic", "siteUrl": "", "supportUrl": "", "accentColor": "#2563eb",
                              "logoUrl": "", "dailySpendCap": 500, "webhookUrl": ""},
                   "credits": 346.67, "spentToday": 10, "customers": 2, "servers": 1,
                   "domains": [{"id": 1, "tenantId": 4, "host": "shop.example.com",
                                "createdAt": "2026-12-20T00:00:00Z"}]}
        self.transactions = [
            {"id": 71, "type": "purchase_server", "direction": "out", "amount": 130.0,
             "description": "Order for customer 2", "reference": "ord-71", "serverId": 501,
             "createdAt": "2026-11-01T10:00:00Z"},
            {"id": 70, "type": "renewal", "direction": "out", "amount": 100.0,
             "description": "Renewal server 500", "reference": "ord-70",
             "createdAt": "2026-10-30T09:00:00Z"},
            {"id": 69, "type": "refund", "direction": "in", "amount": 50.0,
             "description": "Refund order 69", "reference": "ord-69",
             "createdAt": "2026-10-29T08:00:00Z"}]
        self.webhook = {"url": "https://shop.example/hooks", "secretSet": True,
                        "events": ["server.installed", "server.renewed", "server.auto_renew_failed",
                                   "server.expired", "server.deleted", "server.plan_changed",
                                   "wallet.low_balance", "server.suspended", "server.unsuspended", "ping"]}
        self.deliveries = [
            {"id": 81, "type": "server.renewed", "status": "failed", "attempts": 3, "lastStatus": 500,
             "lastError": "connect timeout", "nextAttemptAt": "2026-11-02T00:00:00Z",
             "createdAt": "2026-11-01T12:00:00Z", "deliveredAt": None},
            {"id": 80, "type": "ping", "status": "delivered", "attempts": 1, "lastStatus": 200,
             "lastError": "", "nextAttemptAt": None, "createdAt": "2026-11-01T11:00:00Z",
             "deliveredAt": "2026-11-01T11:00:01Z"},
            {"id": 79, "type": "ping", "status": "pending", "attempts": 0, "lastStatus": 0,
             "lastError": "", "nextAttemptAt": "2026-11-02T01:00:00Z", "createdAt": "2026-11-02T00:00:00Z",
             "deliveredAt": None}]
        self.panel_domain = {"host": "", "status": "", "checkedAt": None, "cname": "panels.zero-bot.net",
                             "proofUrl": ""}
        self.reset_calls = []

    def reset_password(self, token, new_password):
        self.reset_calls.append((token, new_password))
        if not any(token == f"inv{c['id']}" for c in self.customers):
            raise zb.ZBError(400, "Invalid or expired reset token")
        return {"message": "Password updated successfully. You can now log in."}

    def __call__(self, method, path, body=None, idempotency_key=None, params=None):
        self.calls.append((method, path, body, idempotency_key, params))
        if (method, path) in self.fail_route:
            raise self.fail_route.pop((method, path))
        if self.fail_next_with:
            e, self.fail_next_with = self.fail_next_with, None
            raise e
        if (method, path) == ("POST", "/customers"):
            if any(c["email"] == body["email"] for c in self.customers):
                raise zb.ZBError(409, "You already have a customer with that email or username.")
            row = {"id": next(_ids), "email": body["email"], "username": body["username"],
                   "firstName": body.get("firstName", ""), "lastName": body.get("lastName", ""), "servers": 0,
                   "suspended": False, "suspendedBy": "",
                   "createdAt": datetime.now(timezone.utc).isoformat()}
            self.customers.append(row)
            return {**row, "setPasswordLink": "x"}, {}
        if (method, path) == ("GET", "/customers"):
            q = (params or {}).get("q", "")
            rows = [c for c in self.customers if q in (c.get("email") or "") or q in (c.get("username") or "")]
            rows.sort(key=lambda c: c["id"], reverse=True)
            if (params or {}).get("before"):
                rows = [c for c in rows if c["id"] < int(params["before"])]
            headers = {}
            limit = int((params or {}).get("limit") or 100)
            if len(rows) > limit:
                rows = rows[:limit]
                headers["X-Next-Before"] = str(rows[-1]["id"])
            return rows, headers
        if method in ("GET", "PATCH") and path.startswith("/customers/"):
            cid = int(path.split("/")[2])
            row = next((c for c in self.customers if c["id"] == cid), None)
            if not row:
                raise zb.ZBError(404, "Customer not found")
            if method == "PATCH":
                row.update({"email": body["email"], "username": body["username"],
                            "firstName": body["firstName"], "lastName": body["lastName"]})
            return row, {}
        if method == "POST" and path.startswith("/customers/") and path.endswith(("/suspend", "/unsuspend")):
            cid = int(path.split("/")[2])
            row = next((c for c in self.customers if c["id"] == cid), None)
            if not row:
                raise zb.ZBError(404, "Customer not found")
            on = path.endswith("/unsuspend")
            row["suspended"], row["suspendedBy"] = not on, "" if on else "shop"
            return {"suspended": not on}, {}
        if method == "POST" and path.startswith("/customers/") and path.endswith("/invite"):
            cid = int(path.split("/")[2])
            if not any(c["id"] == cid for c in self.customers):
                raise zb.ZBError(404, "Customer not found")
            return {"setPasswordLink": f"https://shop.example.com/auth/reset-password?token=inv{cid}",
                    "setPasswordLinkExpiresAt": "2031-01-01T00:00:00Z"}, {}
        if method == "DELETE" and path.startswith("/customers/"):
            cid = int(path.split("/")[2])
            row = next((c for c in self.customers if c["id"] == cid), None)
            if not row:
                raise zb.ZBError(404, "Customer not found")
            if any(int(s.get("userId") or 0) == cid for s in self.servers.values()):
                raise zb.ZBError(409, "Delete this customer's servers first.")
            self.customers.remove(row)
            return {"message": "Customer deleted."}, {}
        if method == "POST" and path.endswith("/servers"):
            cid = int(path.split("/")[2])
            plan = next((p for p in PLANS if p["id"] == body.get("planId")), PLANS[0])
            row = {"id": 900 + len(self.servers), "userId": cid, "name": body["name"], "status": "installing",
                   "suspended": False, "suspendSource": "", "autoRenew": False, "identifier": f"srv{len(self.servers)}",
                   "plan": dict(plan),
                   "customerPanelUrl": "https://panel.example/s"}
            self.servers[row["id"]] = row
            return row, {}
        if method == "POST" and path.endswith("/renew"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            return {"message": "Renewed"}, {}
        if method == "POST" and path.startswith("/servers/") and path.endswith("/auto-renew"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            self.servers[sid]["autoRenew"] = bool(body["enabled"])
            return {"autoRenew": bool(body["enabled"])}, {}
        if method == "POST" and path.startswith("/servers/") and path.endswith(("/suspend", "/unsuspend")):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            on = path.endswith("/unsuspend")
            self.servers[sid]["suspended"] = not on
            self.servers[sid]["suspendSource"] = "" if on else "shop"
            return {"suspended": not on}, {}
        if method == "POST" and path.startswith("/servers/") and path.endswith("/panel-access"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            return {"message": "The shop's Zero-Bot account can now open this server on the panel."}, {}
        if method == "DELETE" and path.startswith("/servers/"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            del self.servers[sid]
            return {"message": "Server deleted successfully. No refund has been issued."}, {}
        if method == "POST" and path.endswith("/panel-sso"):
            return {"url": "https://panel.example/auth/sso/callback?token=t"}, {}
        if method == "POST" and path.startswith("/servers/") and path.endswith("/plan"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            plan = next(p for p in PLANS if p["id"] == body["newPlanId"])
            self.servers[sid]["plan"] = dict(plan)
            return {"message": "Plan changed"}, {}
        if method == "GET" and path.startswith("/servers/"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            return self.servers[sid], {}
        if (method, path) == ("GET", "/servers"):
            params = params or {}
            rows = sorted(self.servers.values(), key=lambda s: s["id"], reverse=True)
            q = params.get("q")
            if q:
                rows = [s for s in rows if q in (s.get("name") or "") or q in (s.get("identifier") or "")]
            cid = params.get("customerId")
            if cid:
                rows = [s for s in rows if int(s.get("userId") or 0) == int(cid)]
            if params.get("before"):
                rows = [s for s in rows if s["id"] < int(params["before"])]
            headers = {}
            limit = int(params.get("limit") or 100)
            if len(rows) > limit:
                rows = rows[:limit]
                headers["X-Next-Before"] = str(rows[-1]["id"])
            return rows, headers
        if (method, path) == ("GET", "/me"):
            return self.me, {}
        if (method, path) == ("PATCH", "/me"):
            self.me["tenant"].update(body or {})
            return self.me["tenant"], {}
        if (method, path) == ("GET", "/transactions"):
            params = params or {}
            rows = list(self.transactions)
            if params.get("type"):
                rows = [r for r in rows if r.get("type") == params["type"]]
            if params.get("before"):
                rows = [r for r in rows if r["id"] < int(params["before"])]
            headers = {}
            limit = int(params.get("limit") or 100)
            if len(rows) > limit:
                rows = rows[:limit]
                headers["X-Next-Before"] = str(rows[-1]["id"])
            return rows, headers
        if (method, path) == ("GET", "/webhook"):
            return self.webhook, {}
        if (method, path) == ("POST", "/webhook/test"):
            if not self.webhook.get("url"):
                raise zb.ZBError(409, "Set a webhook first.")
            return {"id": 90, "message": "Test queued"}, {}
        if (method, path) == ("GET", "/webhook/deliveries"):
            params = params or {}
            rows = list(self.deliveries)
            if params.get("status"):
                rows = [r for r in rows if r.get("status") == params["status"]]
            if params.get("before"):
                rows = [r for r in rows if r["id"] < int(params["before"])]
            headers = {}
            limit = int(params.get("limit") or 100)
            if len(rows) > limit:
                rows = rows[:limit]
                headers["X-Next-Before"] = str(rows[-1]["id"])
            return rows, headers
        if method == "POST" and path.startswith("/webhook/deliveries/") and path.endswith("/retry"):
            did = int(path.split("/")[3])
            row = next((d for d in self.deliveries if d["id"] == did), None)
            if not row:
                raise zb.ZBError(404, "Delivery not found")
            return {"message": "Queued again"}, {}
        if (method, path) == ("GET", "/panel-domain"):
            return dict(self.panel_domain), {}
        if (method, path) == ("PUT", "/panel-domain"):
            host = (body or {}).get("host", "")
            self.panel_domain.update({"host": host, "status": "pending" if host else "", "checkedAt": None,
                                      "proofUrl": f"https://{host}/.well-known/zero-bot-panel" if host else ""})
            return dict(self.panel_domain), {}
        if (method, path) == ("POST", "/panel-domain/verify"):
            if not self.panel_domain.get("host"):
                raise zb.ZBError(400, "Set a panel domain first.")
            self.panel_domain.update({"status": "active", "checkedAt": "2026-11-02T03:00:00Z", "proofUrl": ""})
            return dict(self.panel_domain), {}
        if (method, path) == ("DELETE", "/panel-domain"):
            self.panel_domain.update({"host": "", "status": "", "checkedAt": None, "proofUrl": ""})
            return {"message": "Panel domain removed"}, {}
        if (method, path) == ("GET", "/plans"):
            return {"data": [dict(p) for p in PLANS]}, {}
        if (method, path) == ("GET", "/eggs"):
            return {"data": [dict(e) for e in self.eggs]}, {}
        if (method, path) == ("GET", "/nodes"):
            return {"data": [dict(n) for n in self.nodes]}, {}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture()
def fake(monkeypatch):
    f = FakeZB()
    monkeypatch.setattr(zb, "call", f)
    monkeypatch.setattr(zb, "reset_password", f.reset_password)
    return f


def signed_in(email="a@example.com"):
    c = TestClient(starter.app, follow_redirects=False)
    r = c.post("/signup", data={"email": email, "username": email.split("@")[0], "first_name": "A", "last_name": "B",
                                "password": "correct horse battery"})
    assert r.status_code == 303, r.text
    return c


def csrf_of(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/order").text).group(1)


def test_webhook_signature():
    body = b'{"id":1}'
    t = int(time.time())
    sig = hmac.new(b"whsec_x", f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    assert zb.verify_webhook("whsec_x", body, f"t={t},v1={sig}")
    assert not zb.verify_webhook("whsec_x", body + b" ", f"t={t},v1={sig}")
    assert not zb.verify_webhook("whsec_y", body, f"t={t},v1={sig}")
    assert not zb.verify_webhook("whsec_x", body, f"t={t - 301},v1={sig}")
    assert not zb.verify_webhook("whsec_x", body, "")


def test_signup_makes_the_customer_and_the_catalog_keeps_its_tiers(fake):
    c = signed_in("cat@example.com")
    assert ("POST", "/customers") == fake.calls[0][:2]
    page = c.get("/order").text
    assert "Starter" in page and "Big" not in page
    assert "130.00" in page  # your price: list + 30%


def test_a_signup_whose_account_was_not_saved_can_sign_up_again(fake, monkeypatch):
    """The Zero-Bot customer was made, then the local save failed: the next
    signup with the email takes that customer instead of meeting a 409."""
    real = starter.auth.hash_password

    def locked(pw):
        raise starter.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(starter.auth, "hash_password", locked)
    with pytest.raises(starter.sqlite3.OperationalError):
        TestClient(starter.app).post("/signup", data={"email": "orphan@example.com", "username": "orphan", "first_name": "A",
                                                      "last_name": "B", "password": "correct horse battery"})
    monkeypatch.setattr(starter.auth, "hash_password", real)
    orphan_id = fake.customers[-1]["id"]
    signed_in("orphan@example.com")
    with starter.closing(starter.db()) as d:
        got = d.execute("SELECT zb_customer_id FROM users WHERE email = ?", ("orphan@example.com",)).fetchone()
    assert got and got[0] == orphan_id
    # One that has an account here is not taken again.
    r = TestClient(starter.app, follow_redirects=False).post("/signup", data={
        "email": "orphan@example.com", "username": "orphan2", "first_name": "A", "last_name": "B",
        "password": "correct horse battery"})
    assert r.status_code == 200 and "has an account" in r.text


def test_signup_never_takes_an_older_customer(fake):
    """A customer you made from the dashboard (or one whose servers were
    deleted) has no account here and no servers: a stranger signing up with
    their email must not get it, nor its panel through /sso/panel."""
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    fake.customers.append({"id": next(_ids), "email": "bob@example.com", "username": "bob", "servers": 0, "createdAt": old})
    fake.customers.append({"id": next(_ids), "email": "amy@example.com", "username": "amy", "servers": 0})  # no createdAt
    for email in ("bob@example.com", "amy@example.com"):
        r = TestClient(starter.app, follow_redirects=False).post("/signup", data={
            "email": email, "username": email.split("@")[0] + "2", "first_name": "A", "last_name": "B",
            "password": "correct horse battery"})
        assert r.status_code == 200 and "already have a customer" in r.text, email
        with starter.closing(starter.db()) as d:
            assert not d.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone(), email


def test_buy_retries_with_the_same_key_and_is_done_once(fake):
    c = signed_in("buy@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    fake.fail_next_with = httpx.ConnectTimeout("timeout")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert "Still working on it" in c.get(f"/orders/{oid}").text
    starter.sync_once()  # the sync finishes paid orders
    buys = [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]
    assert len(buys) == 2 and buys[0][3] == buys[1][3] and buys[0][3].startswith("buy-")
    assert "Done." in c.get(f"/orders/{oid}").text
    starter.sync_once()
    assert len([x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]) == 2
    assert "bot" in c.get("/").text


def test_a_refused_buy_fails_and_one_in_flight_waits(fake):
    c = signed_in("ref@example.com")
    csrf = csrf_of(c)
    for err, want in [(zb.ZBError(403, "Insufficient credits"), "Insufficient credits"),
                      (zb.ZBError(409, "A request with this Idempotency-Key is still running."), "Still working on it")]:
        r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
        oid = int(r.headers["location"].rsplit("/", 1)[1])
        fake.fail_next_with = err
        c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
        assert want in c.get(f"/orders/{oid}").text


def test_an_answer_that_does_not_say_keeps_the_order_paid(fake):
    """A 502/524 from Cloudflare or a 500 may follow a charge that went
    through; a 429 ran nothing. None of them is a refusal to refund."""
    c = signed_in("unknown@example.com")
    csrf = csrf_of(c)
    for err in (zb.ZBError(502, "Bad Gateway"), zb.ZBError(524, "A timeout occurred"),
                zb.ZBError(500, "Internal Server Error"), zb.ZBError(429, "Too many requests"),
                zb.ZBError(409, "The first request with this Idempotency-Key stopped before its answer was saved, so "
                                "whether it was charged is not known.")):
        r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
        oid = int(r.headers["location"].rsplit("/", 1)[1])
        fake.fail_next_with = err
        c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
        page = c.get(f"/orders/{oid}").text
        assert "Still working on it" in page and "refunded" not in page, err
        starter.fulfil(oid)  # the sync's retry, with the same key
        assert "Done." in c.get(f"/orders/{oid}").text, err


def test_an_order_not_settled_within_the_key_life_waits_for_a_person(fake):
    c = signed_in("old@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    fake.fail_next_with = zb.ZBError(502, "Bad Gateway")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    with starter.closing(starter.db()) as d:
        d.execute("UPDATE orders SET first_try_at = ? WHERE id = ?", (starter.now() - 21 * 3600, oid))
        d.commit()
        key = d.execute("SELECT idem_key FROM orders WHERE id = ?", (oid,)).fetchone()[0]
    starter.sync_once()
    assert len([x for x in fake.calls if x[3] == key]) == 1  # the first try only
    page = c.get(f"/orders/{oid}").text
    assert "checking this order by hand" in page and "refunded" not in page


def test_an_order_paid_a_day_after_it_was_made_is_still_done(fake):
    """The key's life runs from its first request, not from the order: an
    order left unpaid for a day and then paid is sent, not set aside."""
    c = signed_in("late@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    with starter.closing(starter.db()) as d:
        d.execute("UPDATE orders SET created_at = ? WHERE id = ?", (starter.now() - 30 * 3600, oid))
        d.commit()
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert "Done." in c.get(f"/orders/{oid}").text
    assert [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]


def test_the_price_is_a_markup_on_the_most_zero_bot_charges(fake):
    plan = {"price": 100, "priceFrom": 90, "priceTo": 140, "billingCycle": "quarterly"}
    # dearest location 140 + a 10/month node surcharge for 3 months
    assert starter.buy_cost(plan, {"addedCost": 10}) == 170
    # No pre-order path: preorderTo is ignored, the dearest location price is used.
    assert starter.buy_cost({**plan, "preorderTo": 200}, {"addedCost": 0}) == 140
    assert starter.buy_cost({"price": 100}, None) == 100
    server = {"renewalPrice": 120, "extraRenewalPrice": 2, "plan": {"price": 100, "billingCycle": "weekly"},
              "node": {"addedCost": 3}}
    assert starter.renew_cost(server) == starter.up_to_cent(120 + 5 * 7 / 30)
    assert starter.renew_cost({"renewalPrice": 0, "plan": {"price": 100}}) == 100
    # What Zero-Bot says a renewal costs wins: its location can price the plan above list.
    assert starter.renew_cost({"renewalCost": 131.5, "renewalPrice": 0, "plan": {"price": 100}}) == 131.5
    assert starter.your_price(starter.buy_cost(plan, {"addedCost": 10})) == 221


def test_a_buy_and_a_renew_send_their_cost_as_expected_total(fake):
    c = signed_in("cost@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    c.post(r.headers["location"] + "/pay", data={"csrf": csrf})
    buy = [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")][-1]
    assert buy[2]["expectedTotal"] == 100
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 99})
    assert r.status_code == 400  # a node Zero-Bot does not list
    sid = max(fake.servers)
    fake.servers[sid].update(renewalPrice=150)
    starter.refresh_server(sid)
    r = c.post(f"/servers/{sid}/renew", data={"csrf": csrf})
    c.post(r.headers["location"] + "/pay", data={"csrf": csrf})
    renew = [x for x in fake.calls if x[1] == f"/servers/{sid}/renew"][-1]
    assert renew[2] == {"cycles": 1, "expectedTotal": 150}
    assert "195.00" in c.get(r.headers["location"]).text


def test_a_form_without_its_token_is_refused(fake):
    c = signed_in("csrf@example.com")
    r = c.post("/order", data={"csrf": "wrong", "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    assert r.status_code == 403
    # A non-ASCII token is a mismatch (403), not a 500 from compare_digest.
    r = c.post("/order", data={"csrf": "é", "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    assert r.status_code == 403


def test_panel_sign_in(fake):
    anon = TestClient(starter.app, follow_redirects=False)
    r = anon.get("/sso/panel", params={"state": "S", "panel": "https://panel.example"})
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Fsso%2Fpanel")
    c = signed_in("sso@example.com")
    r = c.get("/sso/panel", params={"state": "S", "panel": "https://panel.example"})
    assert r.headers["location"] == "https://panel.example/auth/sso/callback?token=t"
    assert fake.calls[-1][2] == {"state": "S", "panel": "https://panel.example"}


def test_login_next_stays_on_this_site(fake):
    anon = TestClient(starter.app)
    for bad in ("//evil.example", "/\\evil.example", "/\\/evil.example", "/\t/evil.example", "/\n/evil.example",
                "https://evil.example", "evil.example"):
        assert starter.safe_next(bad) == "/", bad
    assert 'value="/"' in anon.get("/login", params={"next": "//evil.example"}).text
    assert starter.safe_next("/orders/3?x=1") == "/orders/3?x=1"
    assert starter.safe_next("/sso/panel?state=S&panel=https%3A%2F%2Fp") == "/sso/panel?state=S&panel=https%3A%2F%2Fp"


def test_webhook_is_verified_and_acted_on_once(fake):
    fake.servers[777] = {"id": 777, "userId": 1, "name": "w", "status": "running", "suspended": True}
    c = TestClient(starter.app)
    body = json.dumps({"id": 42, "type": "server.suspended", "data": {"serverId": 777}}).encode()
    t = int(time.time())
    sig = "t=%d,v1=%s" % (t, hmac.new(b"whsec_test", f"{t}.".encode() + body, hashlib.sha256).hexdigest())
    assert c.post("/webhooks/zero-bot", content=body, headers={"Webhook-Signature": "t=1,v1=00", "Webhook-Id": "42"}).status_code == 401
    h = {"Webhook-Signature": sig, "Webhook-Id": "42"}
    assert c.post("/webhooks/zero-bot", content=body, headers=h).text == "ok"
    assert c.post("/webhooks/zero-bot", content=body, headers=h).text == "seen"
    assert len([x for x in fake.calls if x[1] == "/servers/777"]) == 1


def test_a_malformed_webhook_body_is_refused_and_not_marked_seen(fake):
    raw = b"{not json"
    t = int(time.time())
    sig = "t=%d,v1=%s" % (t, hmac.new(b"whsec_test", f"{t}.".encode() + raw, hashlib.sha256).hexdigest())
    c = TestClient(starter.app)
    r = c.post("/webhooks/zero-bot", content=raw, headers={"Webhook-Signature": sig, "Webhook-Id": "49"})
    assert r.status_code == 400 and r.text == "bad body"
    # The same event id sent again with a good body is still acted on.
    assert _post_webhook(49, {"type": "ping", "data": {}}).text == "ok"
    assert _post_webhook(49, {"type": "ping", "data": {}}).text == "seen"


def test_a_webhook_does_its_blocking_work_off_the_event_loop(fake, monkeypatch):
    import asyncio
    where = []

    def refresh(sid):
        try:
            asyncio.get_running_loop()
            where.append("event loop")
        except RuntimeError:
            where.append("worker thread")
    monkeypatch.setattr(starter.servers, "refresh_server", refresh)
    body = json.dumps({"id": 43, "type": "server.renewed", "data": {"serverId": 5}}).encode()
    t = int(time.time())
    sig = "t=%d,v1=%s" % (t, hmac.new(b"whsec_test", f"{t}.".encode() + body, hashlib.sha256).hexdigest())
    r = TestClient(starter.app).post("/webhooks/zero-bot", content=body, headers={"Webhook-Signature": sig, "Webhook-Id": "43"})
    assert r.text == "ok" and where == ["worker thread"]


def test_renew_is_an_order_done_once_and_refreshes_the_server(fake):
    c = signed_in("renew@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "rbot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    c.post(r.headers["location"] + "/pay", data={"csrf": csrf})
    sid = int(re.search(r'action="/servers/(\d+)/renew"', c.get("/").text).group(1))
    fake.servers[sid]["expiresAt"] = "2031-01-01T00:00:00Z"
    r = c.post(f"/servers/{sid}/renew", data={"csrf": csrf})
    oid = r.headers["location"]
    c.post(oid + "/pay", data={"csrf": csrf})
    assert "Done." in c.get(oid).text
    renews = [x for x in fake.calls if x[1] == f"/servers/{sid}/renew"]
    assert len(renews) == 1 and renews[0][3].startswith("renew-")
    assert "2031-01-01" in c.get("/").text


def test_a_low_balance_warning_is_logged_and_needs_no_server(fake, caplog):
    body = json.dumps({"id": 44, "type": "wallet.low_balance",
                       "data": {"balance": 100, "needed": 300, "short": 200, "servers": 2, "until": "2026-11-21T00:00:00Z"}}).encode()
    t = int(time.time())
    sig = "t=%d,v1=%s" % (t, hmac.new(b"whsec_test", f"{t}.".encode() + body, hashlib.sha256).hexdigest())
    with caplog.at_level("WARNING"):
        r = TestClient(starter.app).post("/webhooks/zero-bot", content=body, headers={"Webhook-Signature": sig, "Webhook-Id": "44"})
    assert r.text == "ok"
    assert "200 short of 300 needed for 2 auto-renewal(s)" in caplog.text
    assert not [x for x in fake.calls if x[1].startswith("/servers/")]


def buy_a_server(c, fake, name="bot"):
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": name, "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    return max(fake.servers)


def test_a_server_page_shows_only_its_owners_server(fake):
    c = signed_in("srv@example.com")
    sid = buy_a_server(c, fake, "owned")
    fake.servers[sid].update(identifier="abc123", status="running", plan={"name": "Starter", "price": 100},
                             node={"name": "eu1", "locationName": "Germany"}, expiresAt="2031-01-01T00:00:00Z",
                             renewalCost=120.0, panelUrl="https://panel.example/reseller", autoRenew=True)
    r = TestClient(starter.app, follow_redirects=False).get(f"/servers/{sid}")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    page = c.get(f"/servers/{sid}")
    assert page.status_code == 200
    for want in ("owned", "abc123", "Starter", "eu1", "Germany", "2031-01-01", "Open panel",
                 "Turn auto-renew off", "Renew one cycle", "156.00"):
        assert want in page.text, want
    assert "120.00" not in page.text  # the shop's wallet cost is not shown to the customer
    other = signed_in("other@example.com")
    assert other.get(f"/servers/{sid}").status_code == 404
    assert c.get("/servers/999999").status_code == 404
    # A deleted row is no server any more, and leaves the cache.
    fake.servers[sid]["status"] = "deleted"
    assert c.get(f"/servers/{sid}").status_code == 404
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM servers WHERE id = ?", (sid,)).fetchone()


def test_customers_cannot_suspend_or_unsuspend_a_server(fake):
    """Suspension is the shop's control: the customer router has no such
    route and the server page offers no suspend/unsuspend form."""
    c = signed_in("susp@example.com")
    sid = buy_a_server(c, fake, "sbot")
    fake.servers[sid]["status"] = "running"
    csrf = csrf_of(c)
    for action in ("suspend", "unsuspend"):
        r = c.post(f"/servers/{sid}/{action}", data={"csrf": csrf})
        assert r.status_code in (404, 405), action
        assert ("POST", f"/servers/{sid}/{action}") not in [x[:2] for x in fake.calls]
    page = c.get(f"/servers/{sid}").text
    assert f'action="/servers/{sid}/suspend"' not in page
    assert f'action="/servers/{sid}/unsuspend"' not in page
    assert ">Suspend<" not in page and ">Unsuspend<" not in page
    assert f'action="/servers/{sid}/delete"' in page and f'action="/servers/{sid}/renew"' in page
    # A server the shop suspended still shows why, and renewing stays on offer.
    fake.servers[sid].update(suspended=True, suspendSource="shop")
    starter.servers.refresh_server(sid)
    page = c.get(f"/servers/{sid}").text
    assert "Suspended by the shop." in page
    assert "stays off until the shop switches it back on" in page
    assert f'action="/servers/{sid}/suspend"' not in page and f'action="/servers/{sid}/unsuspend"' not in page
    assert fake.servers[sid]["suspended"] is True


def test_auto_renew_toggles_through_the_api(fake):
    c = signed_in("autorenew@example.com")
    sid = buy_a_server(c, fake, "arbot")
    fake.servers[sid]["expiresAt"] = "2031-01-01T00:00:00Z"
    r = c.post(f"/servers/{sid}/auto-renew", data={"csrf": csrf_of(c), "enabled": "1"})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[1] == f"/servers/{sid}/auto-renew"][-1]
    assert call[2] == {"enabled": True}
    assert fake.servers[sid]["autoRenew"] is True
    page = c.get(r.headers["location"]).text
    assert "Auto-renew is on." in page and "Turn auto-renew off" in page
    r = c.post(f"/servers/{sid}/auto-renew", data={"csrf": csrf_of(c), "enabled": "0"})
    call = [x for x in fake.calls if x[1] == f"/servers/{sid}/auto-renew"][-1]
    assert call[2] == {"enabled": False}
    assert fake.servers[sid]["autoRenew"] is False
    fake.fail_route[("POST", f"/servers/{sid}/auto-renew")] = zb.ZBError(400, "Cannot enable auto-renew for a server without an expiry date")
    r = c.post(f"/servers/{sid}/auto-renew", data={"csrf": csrf_of(c), "enabled": "1"})
    assert "error=" in r.headers["location"] and "expiry date" in c.get(r.headers["location"]).text


def test_deleting_a_server_calls_the_api_and_drops_it(fake):
    c = signed_in("del@example.com")
    sid = buy_a_server(c, fake, "delbot")
    page = c.get(f"/servers/{sid}").text
    assert f'action="/servers/{sid}/delete"' in page and "nothing is refunded" in page
    r = c.post(f"/servers/{sid}/delete", data={"csrf": csrf_of(c)})
    assert r.status_code == 303 and r.headers["location"].startswith("/?ok=")
    assert ("DELETE", f"/servers/{sid}") in [x[:2] for x in fake.calls]
    assert sid not in fake.servers
    home = c.get(r.headers["location"]).text
    assert "Server deleted." in home and "delbot" not in home
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM servers WHERE id = ?", (sid,)).fetchone()


def test_home_links_to_the_server_page(fake):
    c = signed_in("link@example.com")
    sid = buy_a_server(c, fake, "linkbot")
    page = c.get("/").text
    assert f'href="/servers/{sid}"' in page and '>Manage</a>' in page
    assert f'action="/servers/{sid}/renew"' in page


def test_plan_change_estimate_prorates_the_daily_difference(monkeypatch):
    import types
    monkeypatch.setattr(catalog, "time", types.SimpleNamespace(time=lambda: 1_000_000.0))
    expires = datetime.fromtimestamp(1_000_000 + 30 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    server = {"expiresAt": expires, "renewalPrice": 120, "plan": {"price": 100, "priceTo": 140, "billingCycle": "monthly"}}
    new_plan = {"price": 150, "priceTo": 160, "billingCycle": "monthly"}
    assert catalog.plan_change_estimate(server, new_plan) == 40.0  # (160 - 120) for a full 30 days
    # Without renewalPrice the plan's dearest price is the base.
    assert catalog.plan_change_estimate({**server, "renewalPrice": 0}, new_plan) == 20.0
    # A downgrade costs nothing (and refunds nothing).
    assert catalog.plan_change_estimate(server, {"price": 60, "billingCycle": "monthly"}) == 0.0
    # Different cycles are compared by daily rate.
    yearly = {"expiresAt": expires, "plan": {"price": 365, "billingCycle": "yearly"}}
    assert catalog.plan_change_estimate(yearly, {"price": 60, "billingCycle": "monthly"}) == 30.0
    # Half the days left: half the difference.
    half = datetime.fromtimestamp(1_000_000 + 15 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    assert catalog.plan_change_estimate({**server, "expiresAt": half}, new_plan) == 20.0
    # No term, an ended term, or an unreadable one: None.
    past = datetime.fromtimestamp(1_000_000 - 60, timezone.utc).isoformat().replace("+00:00", "Z")
    assert catalog.plan_change_estimate({**server, "expiresAt": past}, new_plan) is None
    assert catalog.plan_change_estimate({**server, "expiresAt": None}, new_plan) is None
    assert catalog.plan_change_estimate({**server, "expiresAt": "soon"}, new_plan) is None
    assert catalog.plan_change_estimate({k: v for k, v in server.items() if k != "expiresAt"}, new_plan) is None


def _plan_server(fake, sid, days=15):
    fake.servers[sid].update(status="running", renewalPrice=100, plan=dict(PLANS[0]),
                             expiresAt=(datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z"))


def test_retiring_plans_are_off_sale_and_restrict_plan_choices():
    low = {"id": 10, "name": "Low", "tier": "basic", "panelId": 1, "planType": "server"}
    mid = {"id": 11, "name": "Mid", "tier": "basic", "panelId": 1, "planType": "server"}
    high = {"id": 12, "name": "High", "tier": "basic", "panelId": 1, "planType": "server"}
    # A retiring plan is never offered as a change target.
    gone = {**high, "retireAt": "2026-12-31T00:00:00Z"}
    assert [p["id"] for p in catalog.plan_change_options({"plan": low}, [low, mid, gone])] == [11]
    # A server on a retiring plan may move only to the plans offered for it.
    cur = {**low, "retireAt": "2026-12-31T00:00:00Z", "retireOptions": "12"}
    assert [p["id"] for p in catalog.plan_change_options({"plan": cur}, [low, mid, high])] == [12]
    assert [p["id"] for p in catalog.plan_change_options(
        {"plan": {**cur, "retireOptions": " 12 , x ,,0,-3"}}, [low, mid, high])] == [12]
    # Empty or unreadable retireOptions: no options at all.
    for opts in ("", None, "nope,0,-2"):
        assert catalog.plan_change_options({"plan": {**cur, "retireOptions": opts}}, [low, mid, high]) == [], opts


def test_the_server_page_offers_only_plans_of_its_tier_and_panel(fake):
    c = signed_in("plans@example.com")
    sid = buy_a_server(c, fake, "planbot")
    _plan_server(fake, sid)
    page = c.get(f"/servers/{sid}").text
    assert f'action="/servers/{sid}/plan"' in page
    assert '<option value="3">' in page  # Starter Plus: same tier, panel and type
    assert '<option value="1">' not in page  # its current plan
    assert '<option value="2">' not in page  # premium tier, not ours
    assert '<option value="4">' not in page  # another panel
    assert '<option value="5">' not in page  # another plan type
    assert "Estimated: Zero-Bot charges the prorated difference in daily rate" in page
    # No term yet (or an ended one): the plan form is hidden until renewed.
    for term in (None, "2001-01-01T00:00:00Z"):
        if term is None:
            fake.servers[sid].pop("expiresAt")
        else:
            fake.servers[sid]["expiresAt"] = term
        page = c.get(f"/servers/{sid}").text
        assert "Renew the server first to change its plan." in page
        assert f'action="/servers/{sid}/plan"' not in page


def test_the_server_page_and_plan_change_survive_a_catalog_failure(fake):
    c = signed_in("caterr@example.com")
    sid = buy_a_server(c, fake, "caterrbot")
    _plan_server(fake, sid)
    csrf = csrf_of(c)
    fake.fail_route[("GET", "/me")] = zb.ZBError(502, "Bad gateway")
    page = c.get(f"/servers/{sid}")
    assert page.status_code == 200 and "Bad gateway" in page.text and "Could not load plans" in page.text
    fake.fail_route[("GET", "/me")] = zb.ZBError(502, "Bad gateway")
    r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf, "new_plan_id": "3"})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "Bad gateway" in c.get(r.headers["location"]).text


def test_changing_the_plan_is_a_paid_order_done_once(fake):
    c = signed_in("planbuy@example.com")
    sid = buy_a_server(c, fake, "planbuy")
    _plan_server(fake, sid)
    csrf = csrf_of(c)
    r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf, "new_plan_id": "3"})
    assert r.status_code == 303 and r.headers["location"].startswith("/orders/")
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    pay = c.get(f"/orders/{oid}").text
    assert "Change plan: Starter Plus on server #" in pay and str(sid) in pay
    with starter.closing(starter.db()) as d:
        o = d.execute("SELECT kind, status, price, body FROM orders WHERE id = ?", (oid,)).fetchone()
    assert o["kind"] == "plan" and o["status"] == "unpaid"
    assert json.loads(o["body"]) == {"newPlanId": 3, "newPlanName": "Starter Plus", "expectedTotal": 30.0}
    assert 0 < o["price"] < 40  # the prorated difference of ~15 days, marked up
    assert f"{o['price']:.2f}" in pay
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert "Done." in c.get(f"/orders/{oid}").text and "Its plan has been changed." in c.get(f"/orders/{oid}").text
    plan_calls = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/servers/{sid}/plan"]
    assert len(plan_calls) == 1
    assert plan_calls[0][2] == {"newPlanId": 3, "expectedTotal": 30.0}
    assert plan_calls[0][3].startswith("plan-")
    # The cache was refreshed after fulfilment: the page shows the new plan.
    assert "Starter Plus" in c.get(f"/servers/{sid}").text
    starter.sync_once()
    assert len([x for x in fake.calls if x[1] == f"/servers/{sid}/plan"]) == 1


def test_a_plan_change_must_be_an_allowed_plan_of_a_live_term(fake):
    c = signed_in("planbad@example.com")
    sid = buy_a_server(c, fake, "badplan")
    _plan_server(fake, sid)
    csrf = csrf_of(c)
    for bad in ("1", "2", "4", "5", "99", "nope"):
        r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf, "new_plan_id": bad})
        assert r.status_code == 400, bad
    assert not [x for x in fake.calls if x[1] == f"/servers/{sid}/plan"]
    other = signed_in("planother@example.com")
    r = other.post(f"/servers/{sid}/plan", data={"csrf": csrf_of(other), "new_plan_id": "3"})
    assert r.status_code == 404
    # An ended term cannot be changed: renew first.
    fake.servers[sid]["expiresAt"] = "2001-01-01T00:00:00Z"
    r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf, "new_plan_id": "3"})
    assert r.status_code == 400 and "renew it first" in r.text


def customer_id_of(email):
    with starter.closing(starter.db()) as d:
        return d.execute("SELECT zb_customer_id FROM users WHERE email = ?", (email,)).fetchone()[0]


def test_a_customer_edits_their_account_details(fake):
    c = signed_in("acct@example.com")
    cid = customer_id_of("acct@example.com")
    page = c.get("/account").text
    assert 'value="acct@example.com"' in page and 'value="A"' in page and 'value="B"' in page
    r = c.post("/account", data={"csrf": csrf_of(c), "email": "Acct2@Example.com", "username": "accttwo",
                                 "first_name": "Bee", "last_name": "Cee"})
    assert r.status_code == 303 and "/account?ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[0] == "PATCH"][-1]
    assert call[1] == f"/customers/{cid}"
    assert call[2] == {"email": "acct2@example.com", "username": "accttwo", "firstName": "Bee", "lastName": "Cee"}
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT email FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()[0] == "acct2@example.com"
    page = c.get(r.headers["location"]).text
    assert "Your account was updated." in page
    assert 'value="Bee"' in page and 'value="accttwo"' in page and 'value="acct2@example.com"' in page
    r = TestClient(starter.app, follow_redirects=False).post(
        "/login", data={"email": "acct2@example.com", "password": "correct horse battery", "next": "/"})
    assert r.status_code == 303


def test_an_account_edit_the_api_refuses_is_shown_back(fake):
    c = signed_in("acctbad@example.com")
    cid = customer_id_of("acctbad@example.com")
    csrf = csrf_of(c)
    fake.fail_route[("PATCH", f"/customers/{cid}")] = zb.ZBError(
        400, "The username must be 3 to 30 characters: lowercase letters, digits, - and _, starting and ending with a letter or digit.")
    r = c.post("/account", data={"csrf": csrf, "email": "acctbad@example.com", "username": "x",
                                 "first_name": "A", "last_name": "B"})
    assert r.status_code == 200 and "The username must be 3 to 30 characters" in r.text
    assert 'value="x"' in r.text
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT email FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()[0] == "acctbad@example.com"
    # The API unreadable on GET: the page still fills from the local email.
    fake.fail_route[("GET", f"/customers/{cid}")] = zb.ZBError(502, "Bad Gateway")
    page = c.get("/account")
    assert page.status_code == 200 and 'value="acctbad@example.com"' in page.text
    # A form without its token is refused, as everywhere else.
    assert c.post("/account", data={"csrf": "wrong", "email": "a@b.c", "username": "abc", "first_name": "A",
                                    "last_name": "B"}).status_code == 403


def test_an_account_email_taken_here_is_refused_locally(fake):
    a = signed_in("collide1@example.com")
    signed_in("collide2@example.com")
    csrf = csrf_of(a)
    fake.calls.clear()
    r = a.post("/account", data={"csrf": csrf, "email": "collide2@example.com", "username": "collide1",
                                 "first_name": "A", "last_name": "B"})
    assert r.status_code == 200 and "That email has an account; sign in." in r.text
    # Zero-Bot is not touched when the local login already uses that email.
    assert not [x for x in fake.calls if x[0] == "PATCH" and x[1].startswith("/customers/")]


def _post_webhook(event_id, payload):
    body = json.dumps({"id": event_id, **payload}).encode()
    t = int(time.time())
    sig = "t=%d,v1=%s" % (t, hmac.new(b"whsec_test", f"{t}.".encode() + body, hashlib.sha256).hexdigest())
    return TestClient(starter.app).post("/webhooks/zero-bot", content=body,
                                        headers={"Webhook-Signature": sig, "Webhook-Id": str(event_id)})


def test_an_auto_renew_failure_webhook_logs_a_warning(fake, caplog):
    with caplog.at_level("WARNING"):
        r = _post_webhook(45, {"type": "server.auto_renew_failed",
                               "data": {"serverId": 778, "customerId": 55, "name": "mybot"}})
    assert r.text == "ok"
    assert "auto-renew failed for server 778 (mybot) of customer 55" in caplog.text
    assert "top up the Zero-Bot wallet" in caplog.text and "tell the customer" in caplog.text


def test_an_expired_server_webhook_logs_and_a_ping_is_logged(fake, caplog):
    with caplog.at_level("INFO"):
        r = _post_webhook(46, {"type": "server.expired",
                               "data": {"serverId": 779, "customerId": 56, "name": "oldbot", "held": False}})
        p = _post_webhook(47, {"type": "ping", "data": {}})
    assert r.text == "ok" and p.text == "ok"
    assert "server 779 (oldbot) of customer 56 expired" in caplog.text
    assert "Zero-Bot test webhook received" in caplog.text


def test_a_server_deleted_webhook_drops_the_cached_row(fake):
    starter.servers.store_server({"id": 780, "userId": 1234, "name": "gone", "status": "running"})
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT 1 FROM servers WHERE id = 780").fetchone()
    r = _post_webhook(48, {"type": "server.deleted", "data": {"serverId": 780, "name": "gone"}})
    assert r.text == "ok"
    assert ("GET", "/servers/780") in [x[:2] for x in fake.calls]  # the API answered 404
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM servers WHERE id = 780").fetchone()


# ------------------------------------------------------------- shop admin desk

def admin_client(monkeypatch, password="pw", user="admin"):
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_PASSWORD", password)
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_USER", user)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return TestClient(starter.app, follow_redirects=False, headers={"Authorization": f"Basic {token}"})


def admin_csrf(c, path="/shop/customers"):
    r = c.get(path)
    assert r.status_code == 200, r.text
    return re.search(r'name="csrf_admin" value="([^"]+)"', r.text).group(1)


def test_the_shop_admin_desk_is_off_without_a_password(fake, monkeypatch):
    c = admin_client(monkeypatch, password="")
    r = c.get("/shop")
    assert r.status_code == 404 and r.text == "Not found"
    assert c.get("/shop/customers").status_code == 404
    assert c.get("/shop/servers").status_code == 404
    assert c.post("/shop/customers/1/suspend", data={"csrf_admin": "x"}).status_code == 404
    assert not fake.calls


def test_shop_admin_needs_basic_auth_and_shows_the_shop(fake, monkeypatch):
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_USER", "admin")
    anon = TestClient(starter.app, follow_redirects=False)
    for path in ("/shop", "/shop/customers", "/shop/servers", "/shop/servers/1"):
        r = anon.get(path)
        assert r.status_code == 401, path
        assert r.text == "Sign in to manage this shop."
        assert 'Basic realm="shop"' in r.headers["www-authenticate"]
    bad = base64.b64encode(b"admin:wrong").decode()
    assert anon.get("/shop", headers={"Authorization": f"Basic {bad}"}).status_code == 401
    assert anon.get("/shop", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert anon.get("/shop", headers={"Authorization": "Bearer x"}).status_code == 401
    fake.me["tenant"]["allowedTiers"] = "basic,premium"
    c = admin_client(monkeypatch)
    page = c.get("/shop")
    assert page.status_code == 200
    for want in ("E2E Reseller", "rese2e", "active", "basic,premium", "346.67", "10.00", "500.00",
                 'href="/shop/customers"', 'href="/shop/servers"', "shop admin", "Customers", "Servers",
                 "shop.example.com"):
        assert want in page.text, want
    assert "{'" not in page.text and "&#39;" not in page.text  # domain hosts, not dict reprs
    # Empty allowedTiers means every tier, not none.
    fake.me["tenant"]["allowedTiers"] = ""
    page = c.get("/shop")
    assert page.status_code == 200 and "Tiers you may sell: all" in page.text
    # A failing /me shows the API's message in the page, not a 500.
    fake.fail_route[("GET", "/me")] = zb.ZBError(502, "Bad Gateway")
    page = c.get("/shop")
    assert page.status_code == 200 and "Bad Gateway" in page.text


def test_shop_admin_forms_need_the_csrf_cookie_token(fake, monkeypatch):
    cid = next(_ids)
    fake.customers.append({"id": cid, "email": "csrf@example.com", "username": "csrfc", "servers": 0,
                           "suspended": False, "suspendedBy": ""})
    c = admin_client(monkeypatch)
    r = c.get("/shop/customers")
    assert r.status_code == 200
    cookie_header = r.headers.get("set-cookie", "")
    assert "shop_csrf=" in cookie_header and "httponly" in cookie_header.lower()
    token = re.search(r'name="csrf_admin" value="([^"]+)"', r.text).group(1)
    assert token in cookie_header
    assert c.post(f"/shop/customers/{cid}/suspend", data={}).status_code == 403
    r = c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": "wrong"})
    assert r.status_code == 403 and "Form expired" in r.text
    # A non-ASCII token is a mismatch (403), not a 500 from compare_digest.
    assert c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": "é"}).status_code == 403
    assert not [x for x in fake.calls if x[1] == f"/customers/{cid}/suspend"]
    r = c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/customers?ok=")
    r2 = c.get("/shop/customers")
    assert "set-cookie" not in r2.headers  # the cookie is kept
    assert re.search(r'name="csrf_admin" value="([^"]+)"', r2.text).group(1) == token


def test_shop_customers_lists_marks_local_accounts_and_suspends(fake, monkeypatch):
    signed_in("shopcust@example.com")
    cid = customer_id_of("shopcust@example.com")
    other_id = next(_ids)
    fake.customers.append({"id": other_id, "email": "nologin@example.com", "username": "nologin",
                           "firstName": "No", "lastName": "Login", "servers": 2, "suspended": False,
                           "suspendedBy": "", "createdAt": "2026-01-02T03:04:05Z"})
    c = admin_client(monkeypatch)
    page = c.get("/shop/customers").text
    assert "shopcust@example.com" in page and "(site account)" in page
    assert "nologin@example.com" in page and "2026-01-02" in page and "No Login" in page
    assert page.count("(site account)") == 1  # only the customer with a local login
    assert f'action="/shop/customers/{cid}/suspend"' in page
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    with starter.closing(starter.db()) as d:
        uid = d.execute("SELECT id FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()[0]
        assert d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()
    r = c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[1] == f"/customers/{cid}/suspend"][-1]
    assert call[0] == "POST" and call[2] == {}
    assert next(x for x in fake.customers if x["id"] == cid)["suspended"] is True
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()
        assert not d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()
    page = c.get(r.headers["location"]).text
    assert "Customer suspended." in page and "suspended by shop" in page
    assert f'action="/shop/customers/{cid}/unsuspend"' in page
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    r = c.post(f"/shop/customers/{cid}/unsuspend", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert next(x for x in fake.customers if x["id"] == cid)["suspended"] is False
    fake.fail_route[("POST", f"/customers/{cid}/suspend")] = zb.ZBError(409, "Customer is held by support.")
    r = c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": token})
    assert "error=" in r.headers["location"]
    assert "Customer is held by support." in c.get(r.headers["location"]).text


def test_shop_suspend_partial_panel_failure_still_signs_the_customer_out(fake, monkeypatch):
    signed_in("part@example.com")
    cid = customer_id_of("part@example.com")
    c = admin_client(monkeypatch)
    token = admin_csrf(c)
    with starter.closing(starter.db()) as d:
        uid = d.execute("SELECT id FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()[0]
        assert d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()
    fake.fail_route[("POST", f"/customers/{cid}/suspend")] = zb.ZBError(
        502, "The customer is suspended, but the panel did not switch off every server. Suspend again to retry.")
    r = c.post(f"/shop/customers/{cid}/suspend", data={"csrf_admin": token})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert 'class="error"' in page and "did not switch off every server" in page
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()
        assert d.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()


def test_shop_admin_invite_and_delete_clean_up_local_accounts(fake, monkeypatch):
    signed_in("shopdel@example.com")
    cid = customer_id_of("shopdel@example.com")
    c = admin_client(monkeypatch)
    token = admin_csrf(c)
    r = c.post(f"/shop/customers/{cid}/invite", data={"csrf_admin": token})
    assert r.status_code == 200
    assert f"https://shop.example.com/auth/reset-password?token=inv{cid}" in r.text
    assert "<code>" in r.text and "2031-01-01" in r.text
    assert "set-password page" in r.text and "login password on this site too" in r.text
    assert ("POST", f"/customers/{cid}/invite") in [x[:2] for x in fake.calls]
    with starter.closing(starter.db()) as d:
        uid = d.execute("SELECT id FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()[0]
        assert d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()
    # A customer with a server cannot be deleted; the API's message comes back.
    sid = next(_ids)
    fake.servers[sid] = {"id": sid, "userId": cid, "name": "keep", "status": "running", "suspended": False}
    r = c.post(f"/shop/customers/{cid}/delete", data={"csrf_admin": token})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert 'class="error"' in page and "servers first." in page
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()
    del fake.servers[sid]
    r = c.post(f"/shop/customers/{cid}/delete", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert ("DELETE", f"/customers/{cid}") in [x[:2] for x in fake.calls]
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (cid,)).fetchone()
        assert not d.execute("SELECT 1 FROM sessions WHERE user_id = ?", (uid,)).fetchone()


def test_shop_servers_lists_filters_and_pages(fake, monkeypatch):
    for i in range(51):
        fake.servers[1000 + i] = {
            "id": 1000 + i, "userId": 42 if i % 2 else 7, "name": f"node-{i}", "identifier": f"id{i}",
            "status": "running", "suspended": i == 0, "suspendSource": "shop" if i == 0 else "",
            "autoRenew": False, "expiresAt": "2031-01-01T00:00:00Z",
            "plan": {"name": "Starter", "tier": "basic"}, "node": {"name": "eu1", "locationName": "Germany"},
            "user": {"email": "owner@example.com", "username": "owner"} if i == 50 else None}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers")
    assert page.status_code == 200
    body = page.text
    assert "node-50" in body and "node-49" in body and "node-0" not in body  # 50 per page
    assert "owner@example.com" in body and "#7" in body  # user row when present, else userId
    assert "Starter" in body and "eu1" in body and "Germany" in body
    assert f'href="/shop/servers/{1050}"' in body and "Manage" in body
    assert "Next page" in body and "before=1001" in body
    listing = [x for x in fake.calls if x[0] == "GET" and x[1] == "/servers"][-1]
    assert listing[4] == {"limit": 50}
    page2 = c.get("/shop/servers", params={"before": "1001"})
    assert page2.status_code == 200 and "node-0" in page2.text and "Back to first" in page2.text
    assert "Next page" not in page2.text
    assert "suspended" in page2.text and "yes" in page2.text
    page3 = c.get("/shop/servers", params={"q": "node-49"})
    assert "node-49" in page3.text and "node-48" not in page3.text
    qcall = [x for x in fake.calls if x[0] == "GET" and x[1] == "/servers"][-1]
    assert qcall[4]["q"] == "node-49"
    page4 = c.get("/shop/servers", params={"customer_id": "42"})
    assert page4.status_code == 200 and "node-49" in page4.text and "node-48" not in page4.text
    ccall = [x for x in fake.calls if x[0] == "GET" and x[1] == "/servers"][-1]
    assert ccall[4]["customerId"] == 42
    assert c.get("/shop/servers", params={"customer_id": "abc"}).status_code == 400


def test_shop_server_detail_and_actions(fake, monkeypatch):
    fake.servers[601] = {"id": 601, "userId": 42, "name": "detailbot", "identifier": "abc123",
                         "status": "running", "suspended": False, "suspendSource": "", "autoRenew": False,
                         "expiresAt": "2031-01-01T00:00:00Z", "renewalCost": 120.0,
                         "plan": {"name": "Starter", "tier": "basic"},
                         "node": {"name": "eu1", "locationName": "Germany"},
                         "user": {"email": "owner@example.com", "username": "owner"},
                         "panelUrl": "https://panel.example/reseller",
                         "customerPanelUrl": "https://panel.example/s"}
    starter.servers.store_server({"id": 601, "userId": 42, "name": "detailbot", "suspended": False})
    c = admin_client(monkeypatch)
    r = c.get("/shop/servers/601")
    assert r.status_code == 200, r.text
    for want in ("detailbot", "abc123", "owner@example.com", "Starter", "basic", "eu1", "Germany",
                 "running", "2031-01-01", "120.00", "https://panel.example/reseller",
                 "https://panel.example/s", "Turn auto-renew on", "Renewing and plan changes",
                 'action="/shop/servers/601/panel-access"', "Give my Zero-Bot account access",
                 f'action="/shop/servers/601/suspend"', f'action="/shop/servers/601/delete"',
                 "nothing is refunded"):
        assert want in r.text, want
    token = re.search(r'name="csrf_admin" value="([^"]+)"', r.text).group(1)
    r = c.post("/shop/servers/601/auto-renew", data={"csrf_admin": token, "enabled": "1"})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[1] == "/servers/601/auto-renew"][-1]
    assert call[0] == "POST" and call[2] == {"enabled": True}
    assert fake.servers[601]["autoRenew"] is True
    assert "Turn auto-renew off" in c.get("/shop/servers/601").text
    r = c.post("/shop/servers/601/suspend", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert fake.servers[601]["suspended"] is True
    with starter.closing(starter.db()) as d:
        cached = json.loads(d.execute("SELECT row FROM servers WHERE id = 601").fetchone()[0])
    assert cached["suspended"] is True
    assert "Unsuspend" in c.get("/shop/servers/601").text
    r = c.post("/shop/servers/601/unsuspend", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert fake.servers[601]["suspended"] is False
    r = c.post("/shop/servers/601/panel-access", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[1] == "/servers/601/panel-access"][-1]
    assert call[0] == "POST" and call[2] == {}
    assert "can now open this server on the panel" in c.get(r.headers["location"]).text
    fake.fail_route[("POST", "/servers/601/auto-renew")] = zb.ZBError(
        400, "Cannot enable auto-renew for a server without an expiry date")
    r = c.post("/shop/servers/601/auto-renew", data={"csrf_admin": token, "enabled": "0"})
    assert "error=" in r.headers["location"] and "expiry date" in c.get(r.headers["location"]).text
    r = c.post("/shop/servers/601/delete", data={"csrf_admin": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers?ok=")
    assert ("DELETE", "/servers/601") in [x[:2] for x in fake.calls]
    assert 601 not in fake.servers
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM servers WHERE id = 601").fetchone()
    assert "Server deleted." in c.get(r.headers["location"]).text


def test_shop_server_page_404(fake, monkeypatch):
    c = admin_client(monkeypatch)
    r = c.get("/shop/servers/999")
    assert r.status_code == 404 and r.text == "Server not found."


def test_shop_transactions_lists_and_filters(fake, monkeypatch):
    c = admin_client(monkeypatch)
    page = c.get("/shop/transactions")
    assert page.status_code == 200
    body = page.text
    for want in ("purchase_server", "renewal", "refund", "-130.00", "+50.00", "Order for customer 2",
                 "Renewal server 500", "ord-71", 'href="/shop/servers/501"', "reconciling what you billed",
                 'href="/shop/webhooks"', 'href="/shop/settings"'):
        assert want in body, want
    call = [x for x in fake.calls if x[0] == "GET" and x[1] == "/transactions"][-1]
    assert call[4] == {"limit": 50}
    page = c.get("/shop/transactions", params={"type": "purchase_server"})
    assert page.status_code == 200 and "Order for customer 2" in page.text and "ord-70" not in page.text
    call = [x for x in fake.calls if x[0] == "GET" and x[1] == "/transactions"][-1]
    assert call[4] == {"limit": 50, "type": "purchase_server"}
    fake.fail_route[("GET", "/transactions")] = zb.ZBError(502, "Bad Gateway")
    page = c.get("/shop/transactions")
    assert page.status_code == 200 and "Bad Gateway" in page.text


def test_shop_webhooks_page_test_retry_and_filter(fake, monkeypatch):
    c = admin_client(monkeypatch)
    page = c.get("/shop/webhooks")
    assert page.status_code == 200
    body = page.text
    for want in ("https://shop.example/hooks", "server.installed", "server.auto_renew_failed", "ping",
                 "wallet.low_balance", "connect timeout", "delivered", "failed", "Send again",
                 'action="/shop/webhooks/test"', "/shop/webhooks/deliveries/81/retry",
                 "changed in the Zero-Bot dashboard"):
        assert want in body, want
    assert "/shop/webhooks/deliveries/80/retry" not in body
    # A pending delivery has no last status yet: its cell is blank, not "0".
    row79 = re.search(r"<tr>\s*<td>79</td>.*?</tr>", body, re.S).group(0)
    assert re.search(r"<td>pending</td>\s*<td>0</td>\s*<td></td>", row79)
    call = [x for x in fake.calls if x[0] == "GET" and x[1] == "/webhook/deliveries"][-1]
    assert call[4] == {"limit": 50}
    token = re.search(r'name="csrf_admin" value="([^"]+)"', body).group(1)
    # CSRF is enforced on the admin POSTs too.
    r = c.post("/shop/webhooks/test", data={"csrf_admin": "wrong"})
    assert r.status_code == 403
    assert not [x for x in fake.calls if x[1] == "/webhook/test"]
    r = c.post("/shop/webhooks/test", data={"csrf_admin": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/webhooks?ok=")
    call = [x for x in fake.calls if x[1] == "/webhook/test"][-1]
    assert call[0] == "POST" and call[2] == {}
    assert "Test queued" in c.get(r.headers["location"]).text
    r = c.post("/shop/webhooks/deliveries/81/retry", data={"csrf_admin": token})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/webhooks?ok=")
    call = [x for x in fake.calls if x[1] == "/webhook/deliveries/81/retry"][-1]
    assert call[0] == "POST" and call[2] == {}
    assert "Queued again" in c.get(r.headers["location"]).text
    # API refusals come back as error=
    fake.fail_next_with = zb.ZBError(409, "Set a webhook first.")
    r = c.post("/shop/webhooks/test", data={"csrf_admin": token})
    assert "error=" in r.headers["location"]
    assert "Set a webhook first." in c.get(r.headers["location"]).text
    # status filter is sent and applied
    page = c.get("/shop/webhooks", params={"status": "delivered"})
    call = [x for x in fake.calls if x[0] == "GET" and x[1] == "/webhook/deliveries"][-1]
    assert call[4] == {"limit": 50, "status": "delivered"}
    assert "connect timeout" not in page.text and "Send again" not in page.text
    # a failing webhook page shows the error in-page
    fake.fail_route[("GET", "/webhook")] = zb.ZBError(502, "Bad Gateway")
    page = c.get("/shop/webhooks")
    assert page.status_code == 200 and "Bad Gateway" in page.text


def test_shop_settings_brand_and_panel_domain(fake, monkeypatch):
    fake.me["tenant"].update({"name": "E2E Brand", "logoUrl": "https://cdn.example/logo.png",
                              "accentColor": "#112233", "supportUrl": "https://support.example",
                              "siteUrl": "https://shop.example"})
    c = admin_client(monkeypatch)
    page = c.get("/shop/settings")
    assert page.status_code == 200
    body = page.text
    for want in ('value="E2E Brand"', 'value="https://cdn.example/logo.png"', 'value="#112233"',
                 'value="https://support.example"', 'value="https://shop.example"', "daily spending cap",
                 "No panel domain set.", "panels.zero-bot.net", 'action="/shop/settings/panel-domain"',
                 "/.well-known/zero-bot-panel", 'href="/shop/transactions"'):
        assert want in body, want
    assert 'action="/shop/settings/panel-domain/verify"' not in body
    token = re.search(r'name="csrf_admin" value="([^"]+)"', body).group(1)
    # CSRF refused without the token
    assert c.post("/shop/settings", data={"name": "Nope"}).status_code == 403
    assert not [x for x in fake.calls if x[0] == "PATCH" and x[1] == "/me"]
    # Save brand: the expected PATCH body (fields trimmed)
    r = c.post("/shop/settings", data={"csrf_admin": token, "name": " New Name ",
                                       "logo_url": "https://cdn.example/new.png", "accent_color": "#abcdef",
                                       "support_url": "https://help.example", "site_url": "https://new.example"})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/settings?ok=")
    call = [x for x in fake.calls if x[0] == "PATCH" and x[1] == "/me"][-1]
    assert call[2] == {"name": "New Name", "logoUrl": "https://cdn.example/new.png", "accentColor": "#abcdef",
                       "supportUrl": "https://help.example", "siteUrl": "https://new.example"}
    assert fake.me["tenant"]["name"] == "New Name"
    page = c.get(r.headers["location"]).text
    assert "Saved." in page and 'value="New Name"' in page
    # A refused save shows Zero-Bot's message
    fake.fail_route[("PATCH", "/me")] = zb.ZBError(400, "accentColor must be #rrggbb")
    r = c.post("/shop/settings", data={"csrf_admin": token, "name": "X", "logo_url": "", "accent_color": "red",
                                       "support_url": "", "site_url": ""})
    assert "error=" in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert 'class="error"' in page and "accentColor must be #rrggbb" in page
    # Set panel domain: host is stripped; page shows pending + verify/remove
    r = c.post("/shop/settings/panel-domain", data={"csrf_admin": token, "host": " panel.example.com "})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[0] == "PUT" and x[1] == "/panel-domain"][-1]
    assert call[2] == {"host": "panel.example.com"}
    page = c.get(r.headers["location"]).text
    assert "Panel domain pending verify: panel.example.com" in page
    assert 'value="panel.example.com"' in page and "pending" in page
    assert 'action="/shop/settings/panel-domain/verify"' in page
    assert 'action="/shop/settings/panel-domain/remove"' in page
    # Verify error comes back as error=
    fake.fail_route[("POST", "/panel-domain/verify")] = zb.ZBError(400, "The host does not answer yet.")
    r = c.post("/shop/settings/panel-domain/verify", data={"csrf_admin": token})
    assert "error=" in r.headers["location"] and "does not answer yet" in c.get(r.headers["location"]).text
    # Verify ok
    r = c.post("/shop/settings/panel-domain/verify", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == "/panel-domain/verify"][-1]
    assert call[2] == {}
    page = c.get(r.headers["location"]).text
    assert "Verified: panel.example.com" in page and "active" in page
    # Remove
    r = c.post("/shop/settings/panel-domain/remove", data={"csrf_admin": token})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert ("DELETE", "/panel-domain") in [x[:2] for x in fake.calls]
    page = c.get(r.headers["location"]).text
    assert "Panel domain removed" in page and "No panel domain set." in page


# ------------------------------------------------- shop admin buy, renew and plan

def _admin_customer(fake, email="buyer@example.com"):
    cid = next(_ids)
    fake.customers.append({"id": cid, "email": email, "username": email.split("@")[0], "firstName": "B",
                           "lastName": "U", "servers": 0, "suspended": False, "suspendedBy": "",
                           "createdAt": "2026-01-02T03:04:05Z"})
    return cid


def test_shop_buy_page_shows_customers_catalog_and_wallet(fake, monkeypatch):
    cid = _admin_customer(fake)
    c = admin_client(monkeypatch)
    anon = TestClient(starter.app, follow_redirects=False)
    assert anon.get("/shop/buy").status_code == 401
    r = c.get("/shop/buy")
    assert r.status_code == 200, r.text
    body = r.text
    for want in ("Buy a server", str(cid), "buyer@example.com", "Starter", "Starter Plus",
                 "346.67", 'action="/shop/buy"', 'href="/shop/servers"', 'href="/shop/customers"',
                 'name="csrf_admin"', 'name="cycles"', 'min="1"', 'max="100"',
                 'expectedTotal', "no customer payment step"):
        assert want in body, want
    assert re.search(r'name="idem_key" value="panel-buy-[0-9a-f]{24}"', body)
    call = [x for x in fake.calls if x[0] == "GET" and x[1] == "/customers"][-1]
    assert call[4] == {"limit": 500}
    r = c.get("/shop/buy", params={"customer_id": str(cid)})
    assert f'value="{cid}" selected' in r.text
    r = c.get("/shop/buy", params={"customer_id": "4242"})
    assert 'value="4242" selected' in r.text
    fake.fail_route[("GET", "/plans")] = zb.ZBError(502, "Bad Gateway")
    r = c.get("/shop/buy")
    assert r.status_code == 200 and "Bad Gateway" in r.text


def test_shop_buy_buys_a_server_for_a_customer(fake, monkeypatch):
    cid = _admin_customer(fake, "buyfor@example.com")
    c = admin_client(monkeypatch)
    page = c.get("/shop/buy")
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page.text).group(1)
    key = re.search(r'name="idem_key" value="(panel-buy-[0-9a-f]+)"', page.text).group(1)
    r = c.post("/shop/buy", data={"csrf_admin": token, "customer_id": cid, "name": "  hello bot  ",
                                  "plan_id": 1, "egg_id": 1, "node_id": 1, "cycles": 2, "idem_key": key})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers/900?ok=")
    buy = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/customers/{cid}/servers"][-1]
    assert buy[2] == {"name": "hello bot", "planId": 1, "eggId": 1, "nodeId": 1, "cycles": 2,
                      "expectedTotal": catalog.up_to_cent(catalog.buy_cost(PLANS[0], {"addedCost": 0}) * 2)}
    assert buy[2]["expectedTotal"] == 200.0
    assert buy[3] == key and buy[3].startswith("panel-buy-")
    assert fake.servers[900]["userId"] == cid and fake.servers[900]["name"] == "hello bot"
    with starter.closing(starter.db()) as d:
        cached = json.loads(d.execute("SELECT row FROM servers WHERE id = 900").fetchone()[0])
    assert cached["name"] == "hello bot" and cached["plan"]["id"] == 1
    followed = c.get(r.headers["location"])
    assert followed.status_code == 200
    for want in ("hello bot", "Server bought (id 900, Starter)", "charged up to 200.00",
                 "Open the customer's panel", "Renew one cycle",
                 "Renew the server first to change its plan."):
        assert want in followed.text, want


def test_shop_buy_refuses_bad_input_and_shows_api_errors(fake, monkeypatch):
    cid = _admin_customer(fake)
    c = admin_client(monkeypatch)
    token = re.search(r'name="csrf_admin" value="([^"]+)"', c.get("/shop/buy").text).group(1)
    base = {"csrf_admin": token, "customer_id": cid, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1,
            "cycles": 1, "idem_key": "panel-buy-0123456789abcdef01234567"}
    for csrf in ("", "wrong"):
        r = c.post("/shop/buy", data={**base, "csrf_admin": csrf})
        assert r.status_code == 403
    for cycles in ("0", "101", "-1"):
        before = len(fake.calls)
        r = c.post("/shop/buy", data={**base, "cycles": cycles})
        assert r.status_code == 303 and r.headers["location"].startswith("/shop/buy?error=")
        assert len(fake.calls) == before  # refused before the catalog or API
        assert "Cycles must be between 1 and 100." in c.get(r.headers["location"]).text
    for field in ("plan_id", "node_id", "egg_id"):
        r = c.post("/shop/buy", data={**base, field: 999})
        assert r.status_code == 303 and "error=" in r.headers["location"]
        assert "No such plan, server type or location." in c.get(r.headers["location"]).text
    assert not [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]
    fake.fail_route[("POST", f"/customers/{cid}/servers")] = zb.ZBError(
        409, "This plan is sold for: 1, 3, 6, 12 cycles")
    r = c.post("/shop/buy", data=base)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert 'class="error"' in page and "This plan is sold for: 1, 3, 6, 12 cycles" in page
    assert not fake.servers
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/customers/{cid}/servers"][-1]
    assert call[2]["expectedTotal"] == 100.0 and call[3] == "panel-buy-0123456789abcdef01234567"


def test_shop_server_detail_offers_renew_and_plan_options(fake, monkeypatch):
    fake.servers[700] = {"id": 700, "userId": 42, "name": "renewbot", "identifier": "rb1",
                         "status": "running", "suspended": False, "suspendSource": "", "autoRenew": False,
                         "expiresAt": "2035-01-01T00:00:00Z", "renewalCost": 120.0,
                         "plan": dict(PLANS[0]), "node": {"name": "eu1", "locationName": "Germany"}}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers/700")
    assert page.status_code == 200, page.text
    body = page.text
    assert 'action="/shop/servers/700/renew"' in body and "Renew one cycle" in body
    assert "max wallet charge 120.00" in body
    assert 'action="/shop/servers/700/plan"' in body and "Change plan" in body
    assert '<option value="3">' in body and "estimated up to" in body
    for absent in ('<option value="1">', '<option value="2">', '<option value="4">', '<option value="5">'):
        assert absent not in body, absent
    assert re.search(r'name="idem_key" value="panel-renew-[0-9a-f]{24}"', body)
    assert re.search(r'name="idem_key" value="panel-plan-[0-9a-f]{24}"', body)
    fake.fail_route[("GET", "/plans")] = zb.ZBError(502, "Bad gateway")
    body = c.get("/shop/servers/700").text
    assert "Bad gateway" in body and 'action="/shop/servers/700/renew"' in body
    assert "Change plan" not in body and "No other plans" not in body


def test_shop_server_renew_from_admin_desk(fake, monkeypatch):
    fake.servers[701] = {"id": 701, "userId": 42, "name": "rb", "identifier": "r1", "status": "running",
                         "suspended": False, "suspendSource": "", "autoRenew": False,
                         "expiresAt": "2035-01-01T00:00:00Z", "renewalCost": 120.0,
                         "plan": dict(PLANS[0])}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers/701").text
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    key = re.search(r'name="idem_key" value="(panel-renew-[0-9a-f]+)"', page).group(1)
    assert c.post("/shop/servers/701/renew", data={"idem_key": key}).status_code == 403
    assert not [x for x in fake.calls if x[1] == "/servers/701/renew"]
    r = c.post("/shop/servers/701/renew", data={"csrf_admin": token, "idem_key": key})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers/701?ok=")
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == "/servers/701/renew"][-1]
    assert call[2] == {"cycles": 1, "expectedTotal": 120.0}
    assert call[3] == key and call[3].startswith("panel-renew-")
    assert "Renewed one cycle; charged up to 120.00." in c.get(r.headers["location"]).text
    fake.fail_route[("POST", "/servers/701/renew")] = zb.ZBError(409, "This server's term has ended.")
    r = c.post("/shop/servers/701/renew", data={"csrf_admin": token, "idem_key": key})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "term has ended" in c.get(r.headers["location"]).text
    fake.fail_route[("POST", "/servers/701/renew")] = httpx.ConnectTimeout("timeout")
    r = c.post("/shop/servers/701/renew", data={"csrf_admin": token, "idem_key": key})
    assert r.status_code == 303 and "error=" in r.headers["location"] and "idem_renew=" + key in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert "Zero-Bot did not answer" in page
    assert re.search(r'name="idem_key" value="' + key + r'"', page)


def test_shop_server_change_plan_from_admin_desk(fake, monkeypatch):
    fake.servers[702] = {"id": 702, "userId": 42, "name": "pl", "identifier": "p1", "status": "running",
                         "suspended": False, "suspendSource": "", "autoRenew": False,
                         "expiresAt": "2035-01-01T00:00:00Z", "renewalCost": 120.0,
                         "plan": dict(PLANS[0])}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers/702").text
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    key = re.search(r'name="idem_key" value="(panel-plan-[0-9a-f]+)"', page).group(1)
    assert c.post("/shop/servers/702/plan", data={"new_plan_id": 3}).status_code == 403
    for bad in (1, 2, 4, 5, 99):
        r = c.post("/shop/servers/702/plan", data={"csrf_admin": token, "new_plan_id": bad, "idem_key": key})
        assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers/702?error=")
        assert "That plan is not available for this server." in c.get(r.headers["location"]).text
    retiring = {"id": 6, "name": "Old", "tier": "basic", "panelId": 1, "planType": "server",
                "price": 10, "priceTo": 10, "billingCycle": "monthly", "retireAt": "2026-12-31T00:00:00Z"}
    PLANS.append(retiring)
    try:
        r = c.post("/shop/servers/702/plan", data={"csrf_admin": token, "new_plan_id": 6, "idem_key": key})
        assert r.status_code == 303 and "error=" in r.headers["location"]
        assert "That plan is not available" in c.get(r.headers["location"]).text
    finally:
        PLANS.remove(retiring)
    assert not [x for x in fake.calls if x[0] == "POST" and x[1] == "/servers/702/plan"]
    want = catalog.plan_change_estimate(fake.servers[702], PLANS[2], None)
    assert want > 0
    r = c.post("/shop/servers/702/plan", data={"csrf_admin": token, "new_plan_id": 3, "idem_key": key})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers/702?ok=")
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == "/servers/702/plan"][-1]
    assert call[2] == {"newPlanId": 3, "expectedTotal": want} and call[3] == key and call[3].startswith("panel-plan-")
    assert fake.servers[702]["plan"]["id"] == 3
    followed = c.get(r.headers["location"]).text
    assert "Plan change done." in followed and "Starter Plus" in followed
    fake.servers[702]["plan"] = dict(PLANS[0])
    fake.fail_route[("POST", "/servers/702/plan")] = zb.ZBError(409, "This server is suspended.")
    r = c.post("/shop/servers/702/plan", data={"csrf_admin": token, "new_plan_id": 3, "idem_key": key})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "This server is suspended." in c.get(r.headers["location"]).text


# ------------------------------------------------- customer buy flow gaps and fixes

def test_the_catalog_keeps_only_server_plans_and_sellable_nodes(fake, monkeypatch):
    plans, eggs, nodes = catalog.catalog()
    assert [p["id"] for p in plans] == [1, 3, 4]  # no app plan (5), no premium (2)
    assert [n["id"] for n in nodes] == [1] and eggs
    c = signed_in("catfilter@example.com")
    page = c.get("/order").text
    assert '<option value="1">' in page and '<option value="5">' not in page
    admin = admin_client(monkeypatch)
    page = admin.get("/shop/buy").text
    assert '<option value="1">' in page and '<option value="5">' not in page
    # A node's surcharge is shown and an unsellable node is left out.
    fake.nodes = [{"id": 1, "name": "x", "panelId": 1, "tier": "basic", "sellable": True, "addedCost": 10},
                  {"id": 2, "name": "gone", "panelId": 1, "tier": "basic", "sellable": False, "addedCost": 0}]
    page = c.get("/order").text
    assert "+10.00/month" in page and "gone" not in page
    assert "Final price for your chosen location and server type is shown on the payment page" in page
    # A node of a tier this shop may not sell is left out too.
    fake.nodes = [{"id": 1, "name": "x", "panelId": 1, "tier": "basic", "sellable": True},
                  {"id": 3, "name": "prem", "panelId": 1, "tier": "premium", "sellable": True}]
    assert [n["id"] for n in catalog.catalog()[2]] == [1]


def test_compatible_problem_reports_the_api_messages_and_tolerates_missing_fields():
    plan = {"id": 1, "tier": "basic", "panelId": 1}
    assert catalog.compatible_problem(plan, {"panelId": 1}, {"panelId": 1, "tier": "basic", "sellable": True}) == ""
    assert catalog.compatible_problem(plan, {"panelId": 2}, {"panelId": 1}) == \
        "That server type is not available for this plan."
    assert catalog.compatible_problem(plan, {"panelId": 1}, {"panelId": 2}) == \
        "The selected location does not match the plan's cluster type."
    assert catalog.compatible_problem(plan, None, {"panelId": 1, "sellable": False}) == \
        "This location is not available for new servers right now."
    assert catalog.compatible_problem(plan, {"panelId": 1}, {"panelId": 1, "tier": " Premium ", "sellable": True}) == \
        "The selected location does not offer this plan's tier."
    # Missing fields are compatible, not a crash.
    assert catalog.compatible_problem({}, {}, {}) == ""
    assert catalog.compatible_problem(plan, {}, {}) == ""


def test_an_order_refuses_an_egg_or_node_that_does_not_match_the_plan(fake):
    c = signed_in("compat@example.com")
    csrf = csrf_of(c)
    fake.eggs.append({"id": 2, "name": "other-panel", "panelId": 2})
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 2, "node_id": 1})
    assert r.status_code == 400 and r.text == "That server type is not available for this plan."
    fake.nodes.append({"id": 2, "name": "other-panel", "panelId": 2, "tier": "basic", "sellable": True})
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 2})
    assert r.status_code == 400 and r.text == "The selected location does not match the plan's cluster type."
    # With every tier allowed the premium node reaches the shop and is refused.
    fake.me["tenant"]["allowedTiers"] = ""
    fake.nodes.append({"id": 3, "name": "prem", "panelId": 1, "tier": "premium", "sellable": True})
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 3})
    assert r.status_code == 400 and r.text == "The selected location does not offer this plan's tier."
    assert not [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM orders WHERE user_id = (SELECT id FROM users WHERE email = ?)",
                             ("compat@example.com",)).fetchone()


def test_a_customer_renew_uses_a_fresh_server_row_not_the_cache(fake):
    c = signed_in("fresh@example.com")
    sid = buy_a_server(c, fake, "freshbot")
    # The API row changed; this site's cached row is still the old one.
    fake.servers[sid]["renewalPrice"] = 150
    csrf = csrf_of(c)
    r = c.post(f"/servers/{sid}/renew", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"].startswith("/orders/")
    oid = r.headers["location"]
    c.post(oid + "/pay", data={"csrf": csrf})
    renew = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/servers/{sid}/renew"][-1]
    assert renew[2] == {"cycles": 1, "expectedTotal": 150}
    assert "195.00" in c.get(oid).text


def test_a_done_buy_order_shows_its_details_and_links_to_the_server(fake):
    c = signed_in("details@example.com")
    fake.nodes[0].update(name="eu-west", locationName="Germany")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "detailbot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    unpaid = c.get(f"/orders/{oid}").text
    for want in ("Plan Starter", "Server type python3", "Location eu-west · Germany"):
        assert want in unpaid, want
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    sid = max(fake.servers)
    page = c.get(f"/orders/{oid}").text
    assert "Done." in page and f'href="/servers/{sid}"' in page and "Open your server" in page
    assert "Plan Starter" in page and "Server type python3" in page and "eu-west · Germany" in page
    home = c.get("/").text
    assert "Recent orders" in home and f'href="/orders/{oid}"' in home and f"#{oid}" in home


def test_shop_buy_refuses_an_incompatible_egg_or_node(fake, monkeypatch):
    cid = _admin_customer(fake, "incompat@example.com")
    c = admin_client(monkeypatch)
    token = re.search(r'name="csrf_admin" value="([^"]+)"', c.get("/shop/buy").text).group(1)
    fake.eggs.append({"id": 2, "name": "other-panel", "panelId": 2})
    fake.nodes.append({"id": 2, "name": "elsewhere", "panelId": 2, "tier": "basic", "sellable": True})
    base = {"csrf_admin": token, "customer_id": cid, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1,
            "cycles": 1, "idem_key": "panel-buy-incompat"}
    r = c.post("/shop/buy", data={**base, "egg_id": 2})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "That server type is not available for this plan." in c.get(r.headers["location"]).text
    r = c.post("/shop/buy", data={**base, "node_id": 2})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "does not match the plan" in c.get(r.headers["location"]).text
    assert not [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]


def test_a_zero_bot_failure_on_a_page_is_a_502_with_its_message(fake):
    c = signed_in("down@example.com")
    sid = buy_a_server(c, fake, "downbot")
    fake.fail_route[("GET", "/plans")] = zb.ZBError(502, "Bad gateway")
    r = c.get("/order")
    assert r.status_code == 502 and "Zero-Bot did not answer: Bad gateway" in r.text
    fake.fail_route[("GET", f"/servers/{sid}")] = zb.ZBError(503, "Service unavailable")
    r = c.get(f"/servers/{sid}")
    assert r.status_code == 502 and "Zero-Bot did not answer: Service unavailable" in r.text
    fake.fail_route[("GET", "/plans")] = httpx.ConnectTimeout("timeout")
    r = c.get("/order")
    assert r.status_code == 502 and r.text == "Zero-Bot did not answer. Try again in a moment."


# ---------------------------------------------------- second review fixes

def test_node_pricing_uses_exact_prices_and_location_percent():
    plan = {"id": 9, "price": 100, "priceTo": 140, "billingCycle": "monthly"}
    assert catalog.buy_cost(plan, {"addedCost": 10, "pricePercentBp": 2000}) == 130
    assert catalog.buy_cost(plan, {"addedCost": 10, "exactPrices": {"9": 90}}) == 100
    assert catalog.buy_cost({**plan, "id": 8}, {"addedCost": 10, "exactPrices": {"9": 90},
                                               "pricePercentBp": 2000}) == 130
    p150 = {"id": 7, "price": 150, "priceTo": 150, "billingCycle": "monthly"}
    assert catalog.buy_cost(p150, {"addedCost": 2, "pricePercentBp": 2500}) == 190  # 187.5 -> 188 + 2
    assert catalog.node_cycle_price({"id": 5, "price": 150}, {"exactPrices": {5: 88}}) == 88
    assert catalog.node_cycle_price({"id": 5, "price": 150}, {"pricePercentBp": 0}) == 150
    assert catalog.node_cycle_price({"id": 5, "price": 150}, {"pricePercentBp": -100000}) == 0
    assert catalog.node_cycle_price({"id": 5, "price": 150}, {}) is None
    assert catalog.node_cycle_price({"id": 5, "price": 150}, None) is None


def test_plan_change_estimate_uses_server_node_prices_and_next_renewal_price(monkeypatch):
    import types
    monkeypatch.setattr(catalog, "time", types.SimpleNamespace(time=lambda: 1_000_000.0))
    expires = datetime.fromtimestamp(1_000_000 + 15 * 86400, timezone.utc).isoformat().replace("+00:00", "Z")
    past = datetime.fromtimestamp(1_000_000 - 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    future = datetime.fromtimestamp(1_000_000 + 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    cur_plan = {"id": 1, "price": 100, "priceTo": 100, "billingCycle": "monthly"}
    new_plan = {"id": 3, "price": 150, "priceFrom": 120, "priceTo": 160, "billingCycle": "monthly"}
    server = {"expiresAt": expires, "renewalPrice": 100, "plan": cur_plan, "node": {"id": 9}}
    node = {"id": 9, "exactPrices": {"3": 120}}
    assert catalog.plan_change_estimate(server, new_plan, node) == 10.0
    assert catalog.plan_change_estimate(server, new_plan, None) == 30.0
    assert catalog.plan_change_estimate(server, new_plan, {"id": 9, "pricePercentBp": -2000}) == 10.0
    # A due, lower next renewal price sets the current daily rate.
    lower = {**server, "nextRenewalPrice": 90, "nextRenewalPriceFrom": past}
    assert catalog.plan_change_estimate(lower, new_plan, node) == 15.0
    future_next = {**server, "nextRenewalPrice": 90, "nextRenewalPriceFrom": future}
    assert catalog.plan_change_estimate(future_next, new_plan, node) == 10.0
    higher = {**server, "nextRenewalPrice": 110, "nextRenewalPriceFrom": past}
    assert catalog.plan_change_estimate(higher, new_plan, node) == 10.0
    assert catalog.plan_change_estimate(server, {**new_plan, "price": 100, "priceTo": 100}, None) == 0.0


def test_a_customer_plan_change_uses_the_nodes_exact_price_and_sends_expected_total(fake):
    c = signed_in("nodeplan@example.com")
    sid = buy_a_server(c, fake, "nodeplan")
    _plan_server(fake, sid)
    fake.servers[sid].update(node={"id": 9}, renewalPrice=100)
    fake.nodes = [{"id": 9, "name": "eu", "panelId": 1, "tier": "basic", "sellable": True,
                   "exactPrices": {"3": 120}}]
    csrf = csrf_of(c)
    r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf, "new_plan_id": "3"})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    with starter.closing(starter.db()) as d:
        o = d.execute("SELECT price, body FROM orders WHERE id = ?", (oid,)).fetchone()
    assert json.loads(o["body"]) == {"newPlanId": 3, "newPlanName": "Starter Plus", "expectedTotal": 10.0}
    assert o["price"] == 13.0
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/servers/{sid}/plan"][-1]
    assert call[2] == {"newPlanId": 3, "expectedTotal": 10.0}


def test_the_order_page_and_buy_store_the_chosen_nodes_price(fake, monkeypatch):
    fake.nodes = [
        {"id": 1, "name": "dear", "panelId": 1, "tier": "basic", "sellable": True,
         "exactPrices": {"1": 120}, "addedCost": 12},
        {"id": 2, "name": "cheap", "panelId": 1, "tier": "basic", "sellable": True,
         "exactPrices": {"1": 100}, "addedCost": 0},
    ]
    c = signed_in("nodeprice@example.com")
    page = c.get("/order").text
    assert "from 130.00" in page
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "dearbot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    with starter.closing(starter.db()) as d:
        o = d.execute("SELECT price, body FROM orders WHERE id = ?", (oid,)).fetchone()
    assert o["price"] == 171.6
    assert json.loads(o["body"])["expectedTotal"] == 132.0
    admin = admin_client(monkeypatch)
    page = admin.get("/shop/buy").text
    assert "up to 132.00/cycle" in page


def test_retiring_plans_are_off_sale_everywhere(fake, monkeypatch):
    retiring = {"id": 7, "name": "Going Away", "tier": "basic", "panelId": 1, "planType": "server",
                "price": 100, "priceTo": 100, "memory": 1024, "billingCycle": "monthly",
                "retireAt": "2027-01-01T00:00:00Z"}
    PLANS.append(retiring)
    try:
        assert [p["id"] for p in catalog.catalog()[0]] == [1, 3, 4]
        assert catalog.compatible_problem(retiring, {"panelId": 1},
                                          {"panelId": 1, "tier": "basic", "sellable": True}) == \
            "This plan is no longer sold. Please choose another."
        c = signed_in("retire@example.com")
        assert '<option value="7">' not in c.get("/order").text
        admin = admin_client(monkeypatch)
        assert '<option value="7">' not in admin.get("/shop/buy").text
        csrf = csrf_of(c)
        r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 7, "egg_id": 1, "node_id": 1})
        assert r.status_code == 400
        with starter.closing(starter.db()) as d:
            assert not d.execute("SELECT 1 FROM orders WHERE user_id = (SELECT id FROM users WHERE email = ?)",
                                 ("retire@example.com",)).fetchone()
    finally:
        PLANS.remove(retiring)


def test_the_server_page_links_its_orders(fake):
    c = signed_in("srvorders@example.com")
    sid = buy_a_server(c, fake, "orderbot")
    with starter.closing(starter.db()) as d:
        oid = d.execute("SELECT id FROM orders WHERE server_id = ? ORDER BY id DESC LIMIT 1",
                        (sid,)).fetchone()[0]
    page = c.get(f"/servers/{sid}").text
    assert f'href="/orders/{oid}"' in page and f"#{oid} buy · done" in page
    _plan_server(fake, sid)
    r = c.post(f"/servers/{sid}/plan", data={"csrf": csrf_of(c), "new_plan_id": "3"})
    plan_oid = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/servers/{sid}").text
    assert f'href="/orders/{plan_oid}"' in page and f"#{plan_oid} plan · unpaid" in page


def test_admin_buy_keeps_its_idempotency_key_on_errors_and_a_retry(fake, monkeypatch):
    cid = _admin_customer(fake, "keybuy@example.com")
    c = admin_client(monkeypatch)
    page = c.get("/shop/buy").text
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    key = re.search(r'name="idem_key" value="(panel-buy-[0-9a-f]{24})"', page).group(1)
    base = {"csrf_admin": token, "customer_id": cid, "name": "bot", "plan_id": 1, "egg_id": 1,
            "node_id": 1, "cycles": 1, "idem_key": key}
    r = c.post("/shop/buy", data={**base, "cycles": 0})
    assert r.status_code == 303 and "idem_key=" + key in r.headers["location"]
    fake.fail_route[("POST", f"/customers/{cid}/servers")] = zb.ZBError(502, "Bad Gateway")
    r = c.post("/shop/buy", data=base)
    assert r.status_code == 303 and "idem_key=" + key in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert "Bad Gateway" in page and re.search(r'name="idem_key" value="' + key + r'"', page)
    fake.fail_route[("POST", f"/customers/{cid}/servers")] = zb.ZBError(403, "Insufficient credits")
    r = c.post("/shop/buy", data={**base, "idem_key": key})
    assert "idem_key=" + key in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert "Insufficient credits" in page and re.search(r'name="idem_key" value="' + key + r'"', page)
    r = c.post("/shop/buy", data={**base, "idem_key": key})
    assert r.status_code == 303 and r.headers["location"].startswith("/shop/servers/900?ok=")
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/customers/{cid}/servers"][-1]
    assert call[3] == key
    fresh = re.search(r'name="idem_key" value="(panel-buy-[0-9a-f]{24})"', c.get("/shop/buy").text).group(1)
    assert fresh != key


def test_admin_renew_and_plan_keep_their_keys_across_retryable_409(fake, monkeypatch):
    fake.servers[704] = {"id": 704, "userId": 42, "name": "keybot", "status": "running",
                         "suspended": False, "autoRenew": False, "expiresAt": "2035-01-01T00:00:00Z",
                         "renewalCost": 120.0, "plan": dict(PLANS[0])}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers/704").text
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    renew_key = re.search(r'name="idem_key" value="(panel-renew-[0-9a-f]{24})"', page).group(1)
    plan_key = re.search(r'name="idem_key" value="(panel-plan-[0-9a-f]{24})"', page).group(1)
    fake.fail_route[("POST", "/servers/704/renew")] = zb.ZBError(
        409, "A request with this Idempotency-Key is still running.")
    r = c.post("/shop/servers/704/renew", data={"csrf_admin": token, "idem_key": renew_key})
    assert r.status_code == 303 and "idem_renew=" + renew_key in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert "still running" in page and re.search(r'name="idem_key" value="' + renew_key + r'"', page)
    fake.fail_route[("POST", "/servers/704/plan")] = zb.ZBError(
        409, "A request with this Idempotency-Key is still running.")
    r = c.post("/shop/servers/704/plan", data={"csrf_admin": token, "new_plan_id": 3, "idem_key": plan_key})
    assert r.status_code == 303 and "idem_plan=" + plan_key in r.headers["location"]
    page = c.get(r.headers["location"]).text
    assert "still running" in page and re.search(r'name="idem_key" value="' + plan_key + r'"', page)
    r = c.post("/shop/servers/704/plan", data={"csrf_admin": token, "new_plan_id": 3, "idem_key": plan_key})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    call = [x for x in fake.calls if x[0] == "POST" and x[1] == "/servers/704/plan"][-1]
    assert call[3] == plan_key and call[2]["newPlanId"] == 3 and call[2]["expectedTotal"] > 0


def test_admin_plan_form_is_hidden_when_the_term_has_ended(fake, monkeypatch):
    fake.servers[703] = {"id": 703, "userId": 42, "name": "deadterm", "status": "running",
                         "suspended": False, "autoRenew": False, "expiresAt": "2001-01-01T00:00:00Z",
                         "plan": dict(PLANS[0])}
    c = admin_client(monkeypatch)
    page = c.get("/shop/servers/703").text
    assert "Renew the server first to change its plan." in page
    assert 'name="new_plan_id"' not in page
    token = re.search(r'name="csrf_admin" value="([^"]+)"', page).group(1)
    r = c.post("/shop/servers/703/plan", data={"csrf_admin": token, "new_plan_id": 3,
                                               "idem_key": "panel-plan-0123456789abcdef01234567"})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "term has ended" in c.get(r.headers["location"]).text
    assert not [x for x in fake.calls if x[0] == "POST" and x[1] == "/servers/703/plan"]


def test_shop_dashboard_http_failure_is_a_502(fake, monkeypatch):
    c = admin_client(monkeypatch)
    fake.fail_route[("GET", "/me")] = httpx.ConnectTimeout("timeout")
    r = c.get("/shop")
    assert r.status_code == 502 and "Zero-Bot did not answer" in r.text
    fake.fail_route[("GET", "/me")] = zb.ZBError(502, "Bad Gateway")
    r = c.get("/shop")
    assert r.status_code == 200 and "Bad Gateway" in r.text


def test_shop_admin_refuses_non_ascii_basic_credentials_with_401(fake, monkeypatch):
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_PASSWORD", "pw")
    monkeypatch.setattr(starter.config, "SHOP_ADMIN_USER", "admin")
    anon = TestClient(starter.app, follow_redirects=False)
    for creds in ("admín:pw", "admin:päpw", "ádmín:päpw"):
        token = base64.b64encode(creds.encode()).decode()
        r = anon.get("/shop", headers={"Authorization": f"Basic {token}"})
        assert r.status_code == 401, creds


def test_a_spend_lock_409_waits_and_retries_with_the_same_key(fake):
    c = signed_in("lock@example.com")
    cid = customer_id_of("lock@example.com")
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    fake.fail_route[("POST", f"/customers/{cid}/servers")] = zb.ZBError(
        409, "Another purchase from this shop is running. Try again.")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    page = c.get(f"/orders/{oid}").text
    assert "Paid." in page and "Still working on it" in page and "refunded" not in page
    with starter.closing(starter.db()) as d:
        o = d.execute("SELECT status, error, idem_key FROM orders WHERE id = ?", (oid,)).fetchone()
    assert o["status"] == "paid" and o["error"] == "Still working on it."
    starter.sync_once()
    assert "Done." in c.get(f"/orders/{oid}").text
    buys = [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")]
    assert len(buys) == 2 and buys[0][3] == buys[1][3] == o["idem_key"]


def test_a_customer_chooses_cycles_on_the_order_page(fake):
    c = signed_in("cycles@example.com")
    page = c.get("/order").text
    assert 'name="cycles"' in page and 'max="100"' in page
    csrf = csrf_of(c)
    for bad in ("0", "101", "-1"):
        r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1,
                                   "cycles": bad})
        assert r.status_code == 400 and "Cycles must be between 1 and 100." in r.text
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM orders WHERE user_id = (SELECT id FROM users WHERE email = ?)",
                             ("cycles@example.com",)).fetchone()
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1,
                               "cycles": 3})
    oid = int(r.headers["location"].rsplit("/", 1)[1])
    with starter.closing(starter.db()) as d:
        o = d.execute("SELECT price, body FROM orders WHERE id = ?", (oid,)).fetchone()
    assert json.loads(o["body"])["cycles"] == 3
    assert json.loads(o["body"])["expectedTotal"] == 300.0
    assert o["price"] == 390.0
    page = c.get(f"/orders/{oid}").text
    assert "390.00" in page and "3 cycles" in page
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    buy = [x for x in fake.calls if x[0] == "POST" and x[1].endswith("/servers")][-1]
    assert buy[2]["cycles"] == 3 and buy[2]["expectedTotal"] == 300.0


def test_signup_does_not_adopt_a_fresh_customer_the_site_did_not_make(fake):
    cid = next(_ids)
    fake.customers.append({"id": cid, "email": "dash@example.com", "username": "dash", "servers": 0,
                           "createdAt": datetime.now(timezone.utc).isoformat()})
    r = TestClient(starter.app, follow_redirects=False).post("/signup", data={
        "email": "dash@example.com", "username": "dash2", "first_name": "A", "last_name": "B",
        "password": "correct horse battery"})
    assert r.status_code == 200 and "already have a customer" in r.text
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM users WHERE email = ?", ("dash@example.com",)).fetchone()


def test_signup_does_not_adopt_a_pending_customer_that_has_servers(fake):
    cid = next(_ids)
    fake.customers.append({"id": cid, "email": "busy@example.com", "username": "busy", "servers": 1,
                           "createdAt": datetime.now(timezone.utc).isoformat()})
    starter.auth.remember_pending(cid, "busy@example.com")
    r = TestClient(starter.app, follow_redirects=False).post("/signup", data={
        "email": "busy@example.com", "username": "busy2", "first_name": "A", "last_name": "B",
        "password": "correct horse battery"})
    assert r.status_code == 200 and "already have a customer" in r.text
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM users WHERE email = ?", ("busy@example.com",)).fetchone()
        assert not d.execute("SELECT 1 FROM pending_customers WHERE zb_customer_id = ?", (cid,)).fetchone()


def test_a_pending_customer_is_taken_on_a_409_and_the_row_cleared(fake):
    cid = next(_ids)
    fake.customers.append({"id": cid, "email": "pend@example.com", "username": "pend", "servers": 0,
                           "createdAt": datetime.now(timezone.utc).isoformat()})
    starter.auth.remember_pending(cid, "Pend@Example.com")
    signed_in("pend@example.com")
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT zb_customer_id FROM users WHERE email = ?",
                         ("pend@example.com",)).fetchone()[0] == cid
        assert not d.execute("SELECT 1 FROM pending_customers WHERE zb_customer_id = ?", (cid,)).fetchone()


@pytest.fixture()
def paystation(monkeypatch):
    """PayStation answers as a small fake; the merchant is configured."""
    monkeypatch.setattr(config, "STUB_PAYMENTS", False)
    monkeypatch.setattr(config, "PAYSTATION_MERCHANT_ID", "mid-test")
    monkeypatch.setattr(config, "PAYSTATION_PASSWORD", "pw-test")
    monkeypatch.setattr(config, "SITE_URL", "https://shop.example")
    ps = {"calls": [], "state": "processing", "amount": "130.00",
          "init": ("200", "https://pay.example/checkout/1"), "fail_status": False}

    def send(path, data=None, headers=None):
        ps["calls"].append((path, dict(data or {}), dict(headers or {})))
        if path == "/initiate-payment":
            code, url = ps["init"]
            body = {"status_code": code, "message": "Payment gateway is busy"}
            if url:
                body["payment_url"] = url
            return 200, body
        if path == "/transaction-status":
            if ps["fail_status"]:
                raise payments.PayStationError("transport: timeout")
            if ps["state"] is None:
                return 200, {"status_code": "2001", "message": "not found"}
            return 200, {"status_code": "200", "data": {
                "invoice_number": data["invoice_number"], "trx_status": ps["state"],
                "trx_amount": ps["amount"], "trx_id": "TRX1"}}
        raise AssertionError(path)

    monkeypatch.setattr(payments, "_send", send)
    return ps


def _order_for_payment(fake, email):
    c = signed_in(email)
    csrf = csrf_of(c)
    r = c.post("/order", data={"csrf": csrf, "name": "bot", "plan_id": 1, "egg_id": 1, "node_id": 1})
    return c, csrf, int(r.headers["location"].rsplit("/", 1)[1])


def test_paystation_pay_starts_a_checkout_and_the_callback_settles_once(fake, paystation):
    c, csrf, oid = _order_for_payment(fake, "psflow@example.com")
    page = c.get(f"/orders/{oid}").text
    assert "Pay 130.00 with PayStation" in page and "Payments are not set up yet" not in page
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "https://pay.example/checkout/1"
    init = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][0]
    ref = init[1]["invoice_number"]
    assert ref.startswith("WH-PS-") and len(ref) <= 64
    assert init[1]["merchantId"] == "mid-test" and init[1]["password"] == "pw-test"
    assert init[1]["payment_amount"] == "130" and init[1]["currency"] == "BDT"
    assert init[1]["pay_with_charge"] == "0" and init[1]["cust_email"] == "psflow@example.com"
    assert init[1]["callback_url"] == "https://shop.example/payments/paystation/callback"
    # A retry uses the same invoice number, never a second one.
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    inits = [x for x in paystation["calls"] if x[0] == "/initiate-payment"]
    assert len(inits) == 2 and inits[1][1]["invoice_number"] == ref
    page = c.get(f"/orders/{oid}").text
    assert ref in page and "Check payment" in page
    # The browser's query alone (status=Success) settles nothing.
    r = c.get("/payments/paystation/callback", params={"invoice_number": ref, "status": "Success"})
    assert r.status_code == 303 and "still being confirmed" in c.get(r.headers["location"]).text
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()[0] == "unpaid"
    assert not [x for x in fake.calls if x[1].endswith("/servers")]
    # Paid: the callback settles from the status API and fulfils once.
    paystation["state"] = "Success"
    r = c.get("/payments/paystation/callback", params={"invoice_number": ref})
    loc = r.headers["location"]
    done = c.get(loc).text
    assert r.status_code == 303 and loc.startswith(f"/orders/{oid}") and "Payment confirmed." in done and "Done." in done
    buys = [x for x in fake.calls if x[1].endswith("/servers")]
    assert len(buys) == 1 and buys[0][3].startswith("buy-")
    # A repeated callback does not fulfil (or charge) again.
    c.get("/payments/paystation/callback", params={"invoice_number": ref})
    assert len([x for x in fake.calls if x[1].endswith("/servers")]) == 1


def test_paystation_refuses_a_short_payment_and_leaves_the_order_unpaid(fake, paystation):
    c, csrf, oid = _order_for_payment(fake, "psshort@example.com")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    ref = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][0][1]["invoice_number"]
    paystation.update(state="success", amount="100.00")
    r = c.get("/payments/paystation/callback", params={"invoice_number": ref})
    assert r.status_code == 303 and "does not match" in c.get(r.headers["location"]).text
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()[0] == "unpaid"
    assert not [x for x in fake.calls if x[1].endswith("/servers")]
    # The IPN for the same short payment is refused too.
    r = TestClient(starter.app).post("/payments/paystation/ipn", json={"invoice_number": ref})
    assert r.status_code == 200 and r.json()["status"] == "error"
    assert not [x for x in fake.calls if x[1].endswith("/servers")]


def test_paystation_ipn_settles_and_ignores_unknown_invoices(fake, paystation):
    c, csrf, oid = _order_for_payment(fake, "psipn@example.com")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    ref = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][0][1]["invoice_number"]
    paystation.update(state="success", amount="130.00")
    anon = TestClient(starter.app)
    r = anon.post("/payments/paystation/ipn", json={"invoice_number": ref, "trx_status": "Success"})
    assert r.status_code == 200 and r.json() == {"status": "success"}
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()[0] == "done"
    assert len([x for x in fake.calls if x[1].endswith("/servers")]) == 1
    assert anon.post("/payments/paystation/ipn", json={"invoice_number": "WH-PS-unknown"}).json()["status"] == "ignored"
    assert anon.post("/payments/paystation/ipn", json={}).status_code == 400
    assert anon.post("/payments/paystation/ipn", content=b"not json").status_code == 400
    # A status API that cannot be reached makes PayStation retry (503).
    c2, csrf2, oid2 = _order_for_payment(fake, "psipn2@example.com")
    c2.post(f"/orders/{oid2}/pay", data={"csrf": csrf2})
    ref2 = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][-1][1]["invoice_number"]
    paystation["fail_status"] = True
    r = anon.post("/payments/paystation/ipn", json={"invoice_number": ref2})
    assert r.status_code == 503 and r.json()["status"] == "error"


def test_paystation_initiate_error_and_check_button(fake, paystation):
    c, csrf, oid = _order_for_payment(fake, "pserr@example.com")
    paystation["init"] = ("500", None)
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert r.status_code == 303 and "did not answer" in c.get(r.headers["location"]).text
    # The reference is kept; the next try reuses it.
    ref = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][0][1]["invoice_number"]
    paystation["init"] = ("200", "https://pay.example/checkout/2")
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    init = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][-1][1]
    assert r.headers["location"] == "https://pay.example/checkout/2" and init["invoice_number"] == ref
    # Check payment: an unreachable status API says so; a paid answer settles.
    paystation["fail_status"] = True
    r = c.post(f"/orders/{oid}/check", data={"csrf": csrf})
    assert r.status_code == 303 and "could not confirm" in c.get(r.headers["location"]).text
    paystation["fail_status"] = False
    paystation.update(state="success", amount="130.00")
    r = c.post(f"/orders/{oid}/check", data={"csrf": csrf})
    assert "Payment confirmed." in c.get(r.headers["location"]).text
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()[0] == "done"


def test_payments_are_not_set_up_without_a_provider(fake, monkeypatch):
    monkeypatch.setattr(config, "STUB_PAYMENTS", False)
    monkeypatch.setattr(config, "PAYSTATION_MERCHANT_ID", "")
    monkeypatch.setattr(config, "PAYSTATION_PASSWORD", "")
    monkeypatch.setattr(config, "SITE_URL", "")
    c, csrf, oid = _order_for_payment(fake, "nopay@example.com")
    assert "Payments are not set up yet." in c.get(f"/orders/{oid}").text
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert r.status_code == 501 and "Payments are not set up yet." in r.text


def test_paystation_amount_format_and_status_words():
    assert payments._fmt_amount(130.0) == "130"
    assert payments._fmt_amount(130.5) == "130.5"
    assert payments._fmt_amount(130.55) == "130.55"
    refs = {payments.new_reference() for _ in range(50)}
    assert len(refs) == 50 and all(r.startswith("WH-PS-") and len(r) <= 64 for r in refs)
    for raw, want in [("Success", "success"), ("successful", "success"), ("completed", "success"),
                      ("Processing", "processing"), ("pending", "processing"), ("initiated", "processing"),
                      ("Failed", "failed"), ("fail", "failed"), ("cancelled", "cancelled"), ("Canceled", "cancelled"),
                      ("refund", "refunded"), ("weird", "unknown"), ("", "unknown")]:
        assert payments.normalize_status(raw) == want, raw


def test_paystation_duplicate_checkout_keeps_the_reference_and_points_to_check_payment(fake, paystation):
    c, csrf, oid = _order_for_payment(fake, "psdup@example.com")
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    ref = [x for x in paystation["calls"] if x[0] == "/initiate-payment"][0][1]["invoice_number"]
    paystation["init"] = ("1008", None)  # PayStation: Duplicate invoice number
    r = c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert r.status_code == 303 and "already open" in c.get(r.headers["location"]).text
    page = c.get(f"/orders/{oid}").text
    assert ref in page and "Check payment" in page
    inits = [x for x in paystation["calls"] if x[0] == "/initiate-payment"]
    assert len(inits) == 2 and inits[1][1]["invoice_number"] == ref
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()[0] == "unpaid"


def test_reset_password_link_sets_zero_bot_and_this_sites_password(fake, monkeypatch):
    c = signed_in("resetme@example.com")
    cid = customer_id_of("resetme@example.com")
    admin = admin_client(monkeypatch)
    token_admin = admin_csrf(admin)
    r = admin.post(f"/shop/customers/{cid}/invite", data={"csrf_admin": token_admin})
    assert r.status_code == 200 and f"token=inv{cid}" in r.text
    anon = TestClient(starter.app, follow_redirects=False)
    # No token: back to login.
    r = anon.get("/auth/reset-password")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    # The link opens the page with the token kept in the form.
    r = anon.get(f"/auth/reset-password?token=inv{cid}")
    assert r.status_code == 200 and 'name="token" value="inv' + str(cid) + '"' in r.text
    # Short or mismatched passwords never reach Zero-Bot.
    r = anon.post("/auth/reset-password", data={"token": f"inv{cid}", "password": "short",
                                                "password2": "short"})
    assert r.status_code == 200 and "at least 10 characters" in r.text and not fake.reset_calls
    r = anon.post("/auth/reset-password", data={"token": f"inv{cid}", "password": "longenough1",
                                                "password2": "longenough2"})
    assert r.status_code == 200 and "two passwords are different" in r.text and not fake.reset_calls
    # The same password sets the Zero-Bot account and this site's login.
    new_pw = "brand new secret 42"
    r = anon.post("/auth/reset-password", data={"token": f"inv{cid}", "password": new_pw,
                                                "password2": new_pw})
    assert r.status_code == 303 and r.headers["location"] == "/login?reset=1"
    assert fake.reset_calls == [(f"inv{cid}", new_pw)]
    page = anon.get("/login?reset=1").text
    assert "Password updated. Sign in with your new password." in page
    # Old session is signed out; old password refused; new password works.
    assert c.get("/", follow_redirects=False).status_code == 303
    bad = TestClient(starter.app, follow_redirects=False).post(
        "/login", data={"email": "resetme@example.com", "password": "correct horse battery"})
    assert bad.status_code == 200 and "Wrong email or password." in bad.text
    good = TestClient(starter.app, follow_redirects=False).post(
        "/login", data={"email": "resetme@example.com", "password": new_pw})
    assert good.status_code == 303 and good.headers["location"] == "/"
    # The token mapping is spent; a second use hits Zero-Bot (which would
    # refuse the old token) without touching local passwords.
    r = anon.post("/auth/reset-password", data={"token": f"inv{cid}", "password": new_pw,
                                                "password2": new_pw})
    assert r.status_code == 303
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM password_resets WHERE zb_customer_id = ?", (cid,)).fetchone()


def test_reset_password_bad_token_shows_zero_bot_message_and_keeps_local_password(fake):
    c = signed_in("badreset@example.com")
    cid = customer_id_of("badreset@example.com")
    anon = TestClient(starter.app, follow_redirects=False)
    # A token this site never issued passes through to Zero-Bot, whose
    # refusal is shown; the local account stays as it was.
    r = anon.post("/auth/reset-password", data={"token": "not-a-real-token", "password": "longenough1",
                                                "password2": "longenough1"})
    assert r.status_code == 200 and "Invalid or expired reset token" in r.text
    assert fake.reset_calls == [("not-a-real-token", "longenough1")]
    assert TestClient(starter.app, follow_redirects=False).post(
        "/login", data={"email": "badreset@example.com", "password": "correct horse battery"}
    ).status_code == 303


def test_reset_password_for_a_customer_with_no_local_account_still_works(fake, monkeypatch):
    fake.customers.append({"id": 7777, "email": "remote@example.com", "username": "remote",
                           "firstName": "R", "lastName": "M", "servers": 0, "suspended": False,
                           "createdAt": datetime.now(timezone.utc).isoformat()})
    admin = admin_client(monkeypatch)
    token_admin = admin_csrf(admin)
    r = admin.post("/shop/customers/7777/invite", data={"csrf_admin": token_admin})
    assert r.status_code == 200 and "token=inv7777" in r.text
    anon = TestClient(starter.app, follow_redirects=False)
    r = anon.post("/auth/reset-password", data={"token": "inv7777", "password": "longenough1",
                                                "password2": "longenough1"})
    assert r.status_code == 303 and r.headers["location"] == "/login?reset=1"
    assert fake.reset_calls == [("inv7777", "longenough1")]
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM users WHERE email = 'remote@example.com'").fetchone()


def test_forgot_password_flags_the_account_for_the_shop(fake, monkeypatch):
    signed_in("forgot@example.com")
    cid = customer_id_of("forgot@example.com")
    anon = TestClient(starter.app, follow_redirects=False)
    page = anon.get("/login").text
    assert 'href="/forgot-password"' in page
    assert anon.get("/forgot-password").status_code == 200
    r = anon.post("/forgot-password", data={"email": "forgot@example.com"})
    assert r.status_code == 200 and "the shop has been told" in r.text
    with starter.closing(starter.db()) as d:
        row = d.execute("SELECT reset_requested_at FROM users WHERE email = 'forgot@example.com'").fetchone()
        assert row["reset_requested_at"]
    # Unknown email gets the same answer and writes nothing.
    r = anon.post("/forgot-password", data={"email": "nobody@example.com"})
    assert r.status_code == 200 and "the shop has been told" in r.text
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM users WHERE email = 'nobody@example.com'").fetchone()
    # The shop admin sees the request on the customers page.
    admin = admin_client(monkeypatch)
    page = admin.get("/shop/customers").text
    assert "forgot@example.com" in page and "(reset requested)" in page
    # Invite clears the flag only once the customer completes the reset; a
    # fresh invite's link works and the reset clears the flag.
    token = admin_csrf(admin)
    r = admin.post(f"/shop/customers/{cid}/invite", data={"csrf_admin": token})
    assert "token=inv%d" % cid in r.text
    anon.post("/auth/reset-password", data={"token": f"inv{cid}", "password": "longenough1",
                                            "password2": "longenough1"})
    with starter.closing(starter.db()) as d:
        assert d.execute("SELECT reset_requested_at FROM users WHERE email = 'forgot@example.com'").fetchone()[0] is None
    assert "(reset requested)" not in admin.get("/shop/customers").text


def test_zb_reset_password_posts_the_token_to_zero_bot(monkeypatch):
    calls = {}

    class R:
        status_code = 400
        reason_phrase = "Bad Request"

        def json(self):
            return {"message": "Invalid or expired reset token"}

    def post(url, json=None, timeout=None):
        calls.update(url=url, json=json, timeout=timeout)
        return R()

    monkeypatch.setattr(zb.httpx, "post", post)
    with pytest.raises(zb.ZBError) as e:
        zb.reset_password("tok", "longenough1")
    assert e.value.status == 400 and "Invalid or expired reset token" in e.value.message
    assert calls["url"] == "https://zero-bot.net/api/auth/reset-password"
    assert calls["json"] == {"token": "tok", "newPassword": "longenough1"}
