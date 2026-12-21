"""python -m pytest -q: the starter against a fake Zero-Bot API."""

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
from starter import catalog  # noqa: E402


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

    def __call__(self, method, path, body=None, idempotency_key=None, params=None):
        self.calls.append((method, path, body, idempotency_key))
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
                   "createdAt": datetime.now(timezone.utc).isoformat()}
            self.customers.append(row)
            return {**row, "setPasswordLink": "x"}, {}
        if (method, path) == ("GET", "/customers"):
            q = (params or {}).get("q", "")
            return [c for c in self.customers if q in c["email"] or q in c["username"]], {}
        if method in ("GET", "PATCH") and path.startswith("/customers/"):
            cid = int(path.split("/")[2])
            row = next((c for c in self.customers if c["id"] == cid), None)
            if not row:
                raise zb.ZBError(404, "Customer not found")
            if method == "PATCH":
                row.update({"email": body["email"], "username": body["username"],
                            "firstName": body["firstName"], "lastName": body["lastName"]})
            return row, {}
        if method == "POST" and path.endswith("/servers"):
            cid = int(path.split("/")[2])
            row = {"id": 900 + len(self.servers), "userId": cid, "name": body["name"], "status": "installing",
                   "suspended": False, "suspendSource": "", "autoRenew": False, "identifier": f"srv{len(self.servers)}",
                   "plan": dict(PLANS[0]), "customerPanelUrl": "https://panel.example/s"}
            self.servers[row["id"]] = row
            return row, {}
        if method == "POST" and path.endswith("/renew"):
            return {"message": "Renewed"}, {}
        if method == "POST" and path.endswith("/auto-renew"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            self.servers[sid]["autoRenew"] = bool(body["enabled"])
            return {"autoRenew": bool(body["enabled"])}, {}
        if method == "POST" and path.endswith(("/suspend", "/unsuspend")):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            on = path.endswith("/unsuspend")
            self.servers[sid]["suspended"] = not on
            self.servers[sid]["suspendSource"] = "" if on else "shop"
            return {"suspended": not on}, {}
        if method == "DELETE" and path.startswith("/servers/"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            del self.servers[sid]
            return {"message": "Server deleted successfully. No refund has been issued."}, {}
        if method == "POST" and path.endswith("/panel-sso"):
            return {"url": "https://panel.example/auth/sso/callback?token=t"}, {}
        if method == "GET" and path.startswith("/servers/"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            return self.servers[sid], {}
        if (method, path) == ("GET", "/servers"):
            return list(self.servers.values()), {}
        if (method, path) == ("GET", "/me"):
            return {"tenant": {"allowedTiers": "basic"}}, {}
        if method == "POST" and path.endswith("/plan"):
            sid = int(path.split("/")[2])
            if sid not in self.servers:
                raise zb.ZBError(404, "Server not found")
            plan = next(p for p in PLANS if p["id"] == body["newPlanId"])
            self.servers[sid]["plan"] = dict(plan)
            return {"message": "Plan changed"}, {}
        if (method, path) == ("GET", "/plans"):
            return {"data": [dict(p) for p in PLANS]}, {}
        if (method, path) in (("GET", "/eggs"), ("GET", "/nodes")):
            return {"data": [{"id": 1, "name": "x"}]}, {}
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture()
def fake(monkeypatch):
    f = FakeZB()
    monkeypatch.setattr(zb, "call", f)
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
    assert starter.buy_cost({**plan, "preorderTo": 200}, {"addedCost": 0}) == 200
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
    for want in ("owned", "abc123", "Starter", "eu1", "Germany", "2031-01-01", "120.00", "Open panel",
                 "Turn auto-renew off", "Renew one cycle"):
        assert want in page.text, want
    other = signed_in("other@example.com")
    assert other.get(f"/servers/{sid}").status_code == 404
    assert c.get("/servers/999999").status_code == 404
    # A deleted row is no server any more, and leaves the cache.
    fake.servers[sid]["status"] = "deleted"
    assert c.get(f"/servers/{sid}").status_code == 404
    with starter.closing(starter.db()) as d:
        assert not d.execute("SELECT 1 FROM servers WHERE id = ?", (sid,)).fetchone()


def test_suspend_and_unsuspend_a_server(fake):
    c = signed_in("susp@example.com")
    sid = buy_a_server(c, fake, "sbot")
    fake.servers[sid]["status"] = "running"
    page = c.get(f"/servers/{sid}").text
    assert f'action="/servers/{sid}/suspend"' in page and "Unsuspend" not in page
    r = c.post(f"/servers/{sid}/suspend", data={"csrf": csrf_of(c)})
    assert r.status_code == 303 and r.headers["location"].startswith(f"/servers/{sid}?ok=")
    assert ("POST", f"/servers/{sid}/suspend") in [x[:2] for x in fake.calls]
    assert fake.servers[sid]["suspended"] is True
    page = c.get(f"/servers/{sid}").text
    assert "Unsuspend" in page and "switched off by the shop" in page
    fake.fail_route[("POST", f"/servers/{sid}/unsuspend")] = zb.ZBError(409, "This server is held by support; you cannot switch it on.")
    r = c.post(f"/servers/{sid}/unsuspend", data={"csrf": csrf_of(c)})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    assert "cannot switch it on" in c.get(r.headers["location"]).text
    assert fake.servers[sid]["suspended"] is True
    r = c.post(f"/servers/{sid}/unsuspend", data={"csrf": csrf_of(c)})
    assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert fake.servers[sid]["suspended"] is False
    page = c.get(f"/servers/{sid}").text
    assert f'action="/servers/{sid}/suspend"' in page and "Unsuspend" not in page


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
    # No term yet: no estimate, and the form still shows the plan without a price.
    fake.servers[sid].pop("expiresAt")
    page = c.get(f"/servers/{sid}").text
    assert '<option value="3">' in page and "price shown after renewal" in page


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
    assert json.loads(o["body"]) == {"newPlanId": 3, "newPlanName": "Starter Plus"}
    assert 0 < o["price"] < 40  # the prorated difference of ~15 days, marked up
    assert f"{o['price']:.2f}" in pay
    c.post(f"/orders/{oid}/pay", data={"csrf": csrf})
    assert "Done." in c.get(f"/orders/{oid}").text and "Its plan has been changed." in c.get(f"/orders/{oid}").text
    plan_calls = [x for x in fake.calls if x[0] == "POST" and x[1] == f"/servers/{sid}/plan"]
    assert len(plan_calls) == 1
    assert plan_calls[0][2] == {"newPlanId": 3}  # no expectedTotal, no extra fields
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
    r = a.post("/account", data={"csrf": csrf_of(a), "email": "collide2@example.com", "username": "collide1",
                                 "first_name": "A", "last_name": "B"})
    assert r.status_code == 200 and "That email has an account; sign in." in r.text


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
