"""Signup, login and logout routes."""

import sqlite3
from contextlib import closing

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import zb
from starter import auth, web
from starter.db import db, now

router = APIRouter()


@router.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
    return web.page(request, "signup.html", error="", form={})


@router.post("/signup")
def signup(request: Request, email: str = Form(...), username: str = Form(...), first_name: str = Form(...),
           last_name: str = Form(...), password: str = Form(...)):
    form = {"email": email.strip().lower(), "username": username.strip().lower(),
            "first_name": first_name.strip(), "last_name": last_name.strip()}
    if len(password) < 10:
        return web.page(request, "signup.html", error="Use a password of at least 10 characters.", form=form)
    if not auth.USERNAME.match(form["username"]):
        return web.page(request, "signup.html", error="Username: 3 to 30 of a-z, 0-9, - and _.", form=form)
    with closing(db()) as c:
        if c.execute("SELECT 1 FROM users WHERE email = ?", (form["email"],)).fetchone():
            return web.page(request, "signup.html", error="That email has an account; sign in.", form=form)
    # The Zero-Bot customer first: without it this account could buy nothing.
    # Its set-password link is not needed: your customers sign in here.
    try:
        made, _ = zb.call("POST", "/customers", {"email": form["email"], "username": form["username"],
                                                  "firstName": form["first_name"], "lastName": form["last_name"]})
        # Ours, before the slow password hash and local insert: a failed
        # save leaves this pending row for the next signup to take over.
        auth.remember_pending(made["id"], form["email"])
    except zb.ZBError as e:
        made = auth.adopt_pending(form["email"]) if e.status == 409 else None
        if not made:
            return web.page(request, "signup.html", error=e.message, form=form)
    try:
        with closing(db()) as c:
            cur = c.execute("INSERT INTO users (email, pw_hash, zb_customer_id, created_at) VALUES (?, ?, ?, ?)",
                            (form["email"], auth.hash_password(password), made["id"], now()))
            c.execute("DELETE FROM pending_customers WHERE zb_customer_id = ?", (made["id"],))
            c.commit()
            uid = cur.lastrowid
    except sqlite3.IntegrityError:
        # A second submit of the same form got here first.
        return web.page(request, "signup.html", error="That email has an account; sign in.", form=form)
    return auth.start_session(uid, "/")


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", reset: str = ""):
    ok = "Password updated. Sign in with your new password." if reset else ""
    return web.page(request, "login.html", error="", ok=ok, next=web.safe_next(next))


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/")):
    with closing(db()) as c:
        u = c.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
    if not u or not auth.check_password(password, u["pw_hash"]):
        return web.page(request, "login.html", error="Wrong email or password.", ok="", next=web.safe_next(next))
    return auth.start_session(u["id"], web.safe_next(next))


@router.get("/forgot-password", response_class=HTMLResponse)
def forgot_password_page(request: Request):
    return web.page(request, "forgot_password.html", error="", sent=False, email="", msg="")


@router.post("/forgot-password")
def forgot_password(request: Request, email: str = Form("")):
    email = (email or "").strip().lower()
    if email:
        with closing(db()) as c:
            u = c.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            if u:
                c.execute("UPDATE users SET reset_requested_at = ? WHERE id = ?", (now(), u["id"]))
                c.commit()
    return web.page(request, "forgot_password.html", error="", sent=True, email=email,
                    msg="If that email has an account here, the shop has been told. "
                        "Ask the shop for your reset link.")


@router.get("/auth/reset-password", response_class=HTMLResponse)
def reset_password_page(request: Request, token: str = ""):
    if not token:
        return RedirectResponse("/login", status_code=303)
    return web.page(request, "reset_password.html", error="", token=token)


@router.post("/auth/reset-password", response_class=HTMLResponse)
def reset_password(request: Request, token: str = Form(""), password: str = Form(""),
                   password2: str = Form("")):
    if not token:
        return RedirectResponse("/login", status_code=303)
    if len(password) < 10:
        return web.page(request, "reset_password.html",
                        error="Use a password of at least 10 characters.", token=token)
    if password != password2:
        return web.page(request, "reset_password.html",
                        error="The two passwords are different.", token=token)
    try:
        zb.reset_password(token, password)
    except zb.ZBError as e:
        return web.page(request, "reset_password.html", error=e.message, token=token)
    # The link names the Zero-Bot account; if this shop issued it, set the
    # same customer's login password here too.
    auth.complete_reset(token, password)
    return RedirectResponse("/login?reset=1", status_code=303)


@router.post("/logout")
def logout(request: Request):
    token = request.cookies.get("sid", "")
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE token = ?", (token,))
        c.commit()
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie("sid")
    return r
