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

import sqlite3
from contextlib import closing

from starter import auth, config, servers
from starter.catalog import buy_cost, renew_cost, up_to_cent, your_price
from starter.db import db, now
from starter.orders import fulfil
from starter.server import create_app
from starter.servers import refresh_server
from starter.sync import sync_once
from starter.web import safe_next

__all__ = [
    "app",
    "auth",
    "buy_cost",
    "closing",
    "config",
    "db",
    "fulfil",
    "now",
    "refresh_server",
    "renew_cost",
    "safe_next",
    "servers",
    "sqlite3",
    "sync_once",
    "up_to_cent",
    "your_price",
]

app = create_app()
