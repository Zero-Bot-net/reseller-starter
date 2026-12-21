"""Keeping the server cache (and paid orders) in step with Zero-Bot."""

import logging
import os
import threading
import time
from contextlib import closing

import zb
from starter import config, orders, servers
from starter.db import db, now

log = logging.getLogger("starter")


def sync_once():
    """Every server from the API into the cache, and paid orders finished.
    Webhooks keep the cache fresh between runs; this catches a missed one."""
    seen = set()
    for row in zb.all_pages("/servers"):
        servers.store_server(row)
        seen.add(row["id"])
    with closing(db()) as c:
        for r in c.execute("SELECT id FROM servers").fetchall():
            if r["id"] not in seen:
                c.execute("DELETE FROM servers WHERE id = ?", (r["id"],))
        c.execute("DELETE FROM webhook_seen WHERE at < ?", (now() - 7 * 86400,))
        c.execute("DELETE FROM pending_customers WHERE created_at < ?", (now() - 7 * 86400,))
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),))
        c.commit()
        paid = [r["id"] for r in c.execute("SELECT id FROM orders WHERE status = 'paid'").fetchall()]
    for oid in paid:
        orders.fulfil(oid)


def sync_loop():
    while True:
        try:
            sync_once()
        except Exception as e:  # noqa: BLE001 - keep the loop alive
            log.warning("sync: %s", e)
        time.sleep(config.SYNC_MINUTES * 60)


def start_sync():
    if os.environ.get("SYNC", "1") != "0":
        threading.Thread(target=sync_loop, daemon=True).start()
