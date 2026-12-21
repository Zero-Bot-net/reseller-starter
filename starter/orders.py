"""Orders: create, pay and fulfil on Zero-Bot, safely retryable."""

import json
import logging
import secrets
import threading
from contextlib import closing

import httpx

import zb
from starter import config, servers
from starter.db import db, now

log = logging.getLogger("starter")

# Zero-Bot keeps an Idempotency-Key for 24 hours from its first request. A
# retry after that could be charged again, so an order not settled within
# RETRY_HOURS of its first try waits for you instead. From the first try,
# not from the order: one paid a day after it was made has its whole window.
RETRY_HOURS = 20

_fulfil_lock = threading.Lock()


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


def my_order(user, oid: int):
    with closing(db()) as c:
        return c.execute("SELECT * FROM orders WHERE id = ? AND user_id = ?", (oid, user["id"])).fetchone()


def pay_stub(order) -> bool:
    """YOUR PAYMENT PROVIDER GOES HERE. Start the payment, and mark the order
    paid only from the provider's own confirmation (its webhook or a
    verified callback), never from what the customer's browser says. This
    starter marks it paid when STUB_PAYMENTS=1, for trying it out."""
    return config.STUB_PAYMENTS


def in_flight(e: zb.ZBError) -> bool:
    """A 409 that means "the first request with this key has not finished":
    ask again later with the same key."""
    m = e.message.lower()
    return e.status == 409 and ("still running" in m or "already in progress." in m
                                or "another purchase from this shop is running" in m)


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
    if o["kind"] in ("renew", "plan"):
        try:
            servers.refresh_server(o["server_id"])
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
                servers.store_server(row)
            elif o["kind"] == "plan":
                payload = {"newPlanId": body["newPlanId"]}
                if "expectedTotal" in body:
                    payload["expectedTotal"] = body["expectedTotal"]
                zb.call("POST", f"/servers/{o['server_id']}/plan", payload,
                        idempotency_key=o["idem_key"])
                c.execute("UPDATE orders SET status = 'done' WHERE id = ?", (oid,))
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
