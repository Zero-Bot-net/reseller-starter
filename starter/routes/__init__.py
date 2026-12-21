"""Route modules, registered in page order."""

from starter.routes import auth, panel, shop, webhooks

ROUTERS = [auth.router, panel.router, shop.router, webhooks.router]
