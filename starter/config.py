"""Settings read from the environment."""

import os

SITE_NAME = os.environ.get("SITE_NAME", "My Hosting")
DB_PATH = os.environ.get("DB_PATH", "starter.db")
WEBHOOK_SECRET = os.environ.get("ZB_WEBHOOK_SECRET", "")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
SYNC_MINUTES = int(os.environ.get("SYNC_MINUTES", "10"))
# The payment step only pretends until you put your provider in pay_stub.
STUB_PAYMENTS = os.environ.get("STUB_PAYMENTS", "0") == "1"
SESSION_DAYS = 7
