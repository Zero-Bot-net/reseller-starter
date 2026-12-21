"""Pages, sessions and safe redirects."""

import hmac
import os
from urllib.parse import urlencode, urlparse

from fastapi import Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from starter import auth, config

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates"))


def safe_next(to: str) -> str:
    """Only a path on this site, so a login link cannot send someone away.
    Browsers read a backslash as a slash and drop tabs and newlines, so
    "/\\evil.example" and "/<tab>/evil.example" are other sites too: a path
    with a backslash or any control character is refused."""
    if not to.startswith("/") or to.startswith("//") or "\\" in to:
        return "/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in to):
        return "/"
    u = urlparse(to)
    return to if not u.scheme and not u.netloc else "/"


def page(request: Request, name: str, **ctx):
    user, sess = auth.current_user(request)
    return templates.TemplateResponse(request, name, {"site": config.SITE_NAME, "user": user, "csrf": sess["csrf"] if sess else "", **ctx})


def need_user(request: Request, csrf: str | None = None):
    """The signed-in user, or a redirect to /login. With csrf (a POST), the
    form's token must be the session's."""
    user, sess = auth.current_user(request)
    if not user:
        return None, RedirectResponse("/login?" + urlencode({"next": request.url.path}), status_code=303)
    if csrf is not None and not hmac.compare_digest(csrf.encode("utf-8"), sess["csrf"].encode("utf-8")):
        return None, PlainTextResponse("Form expired; go back and try again.", status_code=403)
    return user, None
