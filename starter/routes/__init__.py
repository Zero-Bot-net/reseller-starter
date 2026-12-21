"""Route modules, registered in page order."""

from starter.routes import account, admin, auth, panel, payments, shop, webhooks

ROUTERS = [auth.router, panel.router, shop.router, account.router, webhooks.router, admin.router,
           payments.router]
