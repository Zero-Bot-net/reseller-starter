"""The shop admin desk's sign-in, form token and page helper.

The desk is guarded by HTTP Basic against SHOP_ADMIN_USER and
SHOP_ADMIN_PASSWORD, read at request time. An empty password switches the
whole desk off (404), so a copy of the starter has none until one is set.
The admin is the reseller: pages here call the Zero-Bot API with ZB_KEY and
do not need a customer login. Forms use a double-submit token in their own
cookie, separate from a customer's session.
"""

import base64
import binascii
import secrets
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from starter import config, web

CSRF_COOKIE = "shop_csrf"
CSRF_MAX_AGE = 8 * 3600


class Denied(Exception):
    """A ready response to send instead of running the route."""

    def __init__(self, response):
        super().__init__(str(response.status_code))
        self.response = response


async def denied_handler(request: Request, exc: Denied):
    return exc.response


def auth_ok(request: Request) -> bool:
    """True when the request carries the admin's Basic credentials. Both
    fields are compared in constant time; an unset password never matches."""
    password = config.SHOP_ADMIN_PASSWORD
    if not password:
        return False
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic" or not token:
        return False
    try:
        got = base64.b64decode(token, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    user, sep, pw = got.partition(":")
    if not sep:
        return False
    return bool(secrets.compare_digest(user.encode("utf-8"), config.SHOP_ADMIN_USER.encode("utf-8"))
                & secrets.compare_digest(pw.encode("utf-8"), password.encode("utf-8")))


def require_admin(request: Request):
    """FastAPI dependency on the /shop router: 404 while the desk is off,
    else 401 until the browser sends the right Basic credentials."""
    if not config.SHOP_ADMIN_PASSWORD:
        raise Denied(PlainTextResponse("Not found", status_code=404))
    if not auth_ok(request):
        raise Denied(PlainTextResponse(
            "Sign in to manage this shop.", status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="shop", charset="UTF-8"'}))


def admin_page(request: Request, name: str, **ctx):
    """An admin page with its CSRF token: the cookie's, or a fresh one set on
    this answer. `admin=True` switches base.html to the shop header."""
    token = request.cookies.get(CSRF_COOKIE, "")
    fresh = not token
    if fresh:
        token = secrets.token_urlsafe(16)
    r = web.page(request, name, admin=True, admin_csrf=token, **ctx)
    if fresh:
        r.set_cookie(CSRF_COOKIE, token, max_age=CSRF_MAX_AGE, httponly=True,
                     secure=config.COOKIE_SECURE, samesite="lax")
    return r


def check_csrf(request: Request, csrf_admin: str):
    """None when an admin POST's token matches the cookie; else 403."""
    cookie = request.cookies.get(CSRF_COOKIE, "")
    if not cookie or not csrf_admin or not secrets.compare_digest(csrf_admin.encode("utf-8"), cookie.encode("utf-8")):
        return PlainTextResponse("Form expired; go back and try again.", status_code=403)
    return None


def back(path: str, **msg):
    """Back to a page with one message in the query string (ok= or error=)."""
    return RedirectResponse(path + "?" + urlencode(msg), status_code=303)
