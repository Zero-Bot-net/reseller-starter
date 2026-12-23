"""SQLite storage: schema, connections and the clock."""

import sqlite3
import time
from contextlib import closing

from starter import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  zb_customer_id INTEGER UNIQUE NOT NULL, created_at INTEGER NOT NULL,
  reset_requested_at INTEGER);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, csrf TEXT NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL,       -- buy | renew | plan
  body TEXT NOT NULL, server_id INTEGER, price REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL,                                                      -- unpaid | paid | done | failed | check
  idem_key TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
  first_try_at INTEGER,                                                      -- first call with idem_key
  pay_ref TEXT NOT NULL DEFAULT '');                                         -- PayStation invoice number
CREATE TABLE IF NOT EXISTS servers (
  id INTEGER PRIMARY KEY, zb_customer_id INTEGER NOT NULL, row TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_seen (id TEXT PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pending_customers (
  zb_customer_id INTEGER PRIMARY KEY, email TEXT NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS password_resets (
  token_hash TEXT PRIMARY KEY, zb_customer_id INTEGER NOT NULL, created_at INTEGER NOT NULL);
"""


def db() -> sqlite3.Connection:
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with closing(db()) as _c:
        _c.executescript(SCHEMA)
        try:  # a database made before first_try_at
            _c.execute("ALTER TABLE orders ADD COLUMN first_try_at INTEGER")
        except sqlite3.OperationalError:
            pass  # already there
        try:  # a database made before PayStation payments
            _c.execute("ALTER TABLE orders ADD COLUMN pay_ref TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # already there
        try:  # a database made before forgot-password
            _c.execute("ALTER TABLE users ADD COLUMN reset_requested_at INTEGER")
        except sqlite3.OperationalError:
            pass  # already there
        _c.commit()


def now() -> int:
    return int(time.time())
