"""Accounts: passwords, sessions, Zero-Bot customers."""

import hashlib
import hmac
import re
import secrets
from contextlib import closing
from datetime import datetime

from fastapi import Request
from fastapi.responses import RedirectResponse

import zb
from starter import config
from starter.db import db, now

# How new a Zero-Bot customer must be to count as a signup's orphan: one is
# made a moment before the save that failed.
ORPHAN_MINUTES = 60
USERNAME = re.compile(r"^[a-z0-9_-]{3,30}$")


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + h.hex()


def check_password(pw: str, stored: str) -> bool:
    salt, h = stored.split(":")
    got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(got.hex(), h)


def current_user(request: Request):
    """(user row, session row) for the request's cookie, or (None, None)."""
    token = request.cookies.get("sid", "")
    if not token:
        return None, None
    with closing(db()) as c:
        s = c.execute("SELECT * FROM sessions WHERE token = ? AND expires_at > ?", (token, now())).fetchone()
        if not s:
            return None, None
        u = c.execute("SELECT * FROM users WHERE id = ?", (s["user_id"],)).fetchone()
    return u, s


def start_session(user_id: int, to: str) -> RedirectResponse:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(16)
    with closing(db()) as c:
        c.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (token, user_id, csrf, now() + config.SESSION_DAYS * 86400))
        c.commit()
    r = RedirectResponse(to, status_code=303)
    r.set_cookie("sid", token, max_age=config.SESSION_DAYS * 86400, httponly=True, secure=config.COOKIE_SECURE, samesite="lax")
    return r


def orphan_customer(email: str):
    """The Zero-Bot customer with this email that no account here has: a
    signup made it, then could not save its account (a double submit, a
    locked database). Without this every later signup with the email gets
    Zero-Bot's 409 and the address is locked out.

    Only a customer made within ORPHAN_MINUTES, with no servers, is taken.
    This starter does not verify addresses, so anyone may sign up with any
    email: taking an older one would hand a stranger a customer you made
    from the dashboard, or one whose servers were deleted, and through
    /sso/panel their panel account. A minutes-old one is a signup's own."""
    for row in zb.all_pages("/customers", q=email):
        if (row.get("email") or "").lower() != email or row.get("servers") or not just_made(row.get("createdAt")):
            continue
        with closing(db()) as c:
            if not c.execute("SELECT 1 FROM users WHERE zb_customer_id = ?", (row["id"],)).fetchone():
                return row
    return None


def just_made(created_at) -> bool:
    """createdAt (RFC 3339, from Zero-Bot) is within ORPHAN_MINUTES of now.
    Missing or unreadable is not."""
    try:
        made = datetime.fromisoformat(str(created_at).replace("Z", "+00:00")).timestamp()  # noqa: FURB162 - 3.10
    except ValueError:
        return False
    return abs(now() - made) <= ORPHAN_MINUTES * 60
