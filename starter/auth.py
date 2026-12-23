"""Accounts: passwords, sessions, Zero-Bot customers."""

import hashlib
import hmac
import re
import secrets
from contextlib import closing
from urllib.parse import parse_qs, urlparse

import httpx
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


def remember_pending(customer_id: int, email: str):
    """A Zero-Bot customer this site's signup just made, before its local
    account was saved. A failed save leaves the row behind so the next
    signup with the email can take that customer (and not be locked out by
    Zero-Bot's 409)."""
    with closing(db()) as c:
        c.execute("INSERT OR REPLACE INTO pending_customers VALUES (?, ?, ?)",
                  (customer_id, email.strip().lower(), now()))
        c.commit()


def forget_pending(customer_id: int):
    with closing(db()) as c:
        c.execute("DELETE FROM pending_customers WHERE zb_customer_id = ?", (customer_id,))
        c.commit()


def adopt_pending(email: str):
    """The Zero-Bot customer a recent signup made with this email and could
    not save (a double submit, a locked database). Only a row this site
    wrote, at most ORPHAN_MINUTES old, whose Zero-Bot customer still has the
    same email and no servers is taken; a customer made elsewhere (the
    dashboard) has no pending row and is never adopted. The row is deleted
    only when it does not match or Zero-Bot no longer knows it; a matched
    one is deleted by the signup once the local account is saved."""
    email = email.strip().lower()
    cutoff = now() - ORPHAN_MINUTES * 60
    with closing(db()) as c:
        rows = c.execute("SELECT zb_customer_id FROM pending_customers WHERE email = ? AND created_at >= ? "
                         "ORDER BY created_at DESC", (email, cutoff)).fetchall()
    for r in rows:
        cid = r["zb_customer_id"]
        try:
            row = zb.get(f"/customers/{cid}")
        except (zb.ZBError, httpx.HTTPError):
            forget_pending(cid)
            continue
        if (row.get("email") or "").lower() == email and not row.get("servers"):
            return row
        forget_pending(cid)
    return None


def token_from_link(link: str) -> str:
    """The ?token= from a reseller-issued set-password link, or ''."""
    try:
        q = urlparse(link or "").query
    except ValueError:
        return ""
    return (parse_qs(q).get("token") or [""])[0]


def remember_invite(link: str, customer_id: int):
    """Remember the token of a set-password link this desk just made, so
    when the customer follows it this site can set its own login password
    too. The link itself only names the Zero-Bot account; one per customer
    (a new link replaces the previous one)."""
    token = token_from_link(link)
    if not token:
        return
    h = hashlib.sha256(token.encode()).hexdigest()
    with closing(db()) as c:
        c.execute("DELETE FROM password_resets WHERE zb_customer_id = ?", (customer_id,))
        c.execute("INSERT INTO password_resets (token_hash, zb_customer_id, created_at) VALUES (?, ?, ?)",
                  (h, customer_id, now()))
        c.commit()


def complete_reset(token: str, new_password: str) -> bool:
    """After Zero-Bot accepted the token: if this site's desk issued it, set
    the same customer's login password here and sign out old sessions."""
    h = hashlib.sha256((token or "").encode()).hexdigest()
    with closing(db()) as c:
        row = c.execute("SELECT zb_customer_id FROM password_resets WHERE token_hash = ?", (h,)).fetchone()
        if not row:
            return False
        u = c.execute("SELECT id FROM users WHERE zb_customer_id = ?", (row["zb_customer_id"],)).fetchone()
        if u:
            c.execute("UPDATE users SET pw_hash = ?, reset_requested_at = NULL WHERE id = ?",
                      (hash_password(new_password), u["id"]))
            c.execute("DELETE FROM sessions WHERE user_id = ?", (u["id"],))
        c.execute("DELETE FROM password_resets WHERE zb_customer_id = ?", (row["zb_customer_id"],))
        c.commit()
        return bool(u)


def clear_reset(customer_id: int):
    with closing(db()) as c:
        c.execute("DELETE FROM password_resets WHERE zb_customer_id = ?", (customer_id,))
        c.commit()
