"""Settings read from the environment."""

import os

SITE_NAME = os.environ.get("SITE_NAME", "My Hosting")
DB_PATH = os.environ.get("DB_PATH", "starter.db")
WEBHOOK_SECRET = os.environ.get("ZB_WEBHOOK_SECRET", "")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "1") != "0"
SYNC_MINUTES = int(os.environ.get("SYNC_MINUTES", "10"))
# The payment step only pretends until you put your provider in pay_stub.
STUB_PAYMENTS = os.environ.get("STUB_PAYMENTS", "0") == "1"
# Optional PayStation integration (starter/payments.py). With the merchant
# id, password and this site's public origin set, the Pay button starts a
# PayStation hosted checkout; without them it says payments are not set up.
PAYSTATION_MERCHANT_ID = os.environ.get("PAYSTATION_MERCHANT_ID", "")
PAYSTATION_PASSWORD = os.environ.get("PAYSTATION_PASSWORD", "")
PAYSTATION_SANDBOX = os.environ.get("PAYSTATION_SANDBOX", "0") == "1"
# This site's public origin, e.g. https://shop.example.com: PayStation
# sends the customer back to <SITE_URL>/payments/paystation/callback.
SITE_URL = os.environ.get("SITE_URL", "").rstrip("/")
SESSION_DAYS = 7
# The shop admin desk at /shop. Basic auth against these two; an empty
# password leaves the desk off (404) until you set one in the environment.
SHOP_ADMIN_USER = os.environ.get("SHOP_ADMIN_USER", "admin")
SHOP_ADMIN_PASSWORD = os.environ.get("SHOP_ADMIN_PASSWORD", "")
