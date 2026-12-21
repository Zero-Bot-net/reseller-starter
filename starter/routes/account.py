"""The account page: a customer changes their details on Zero-Bot."""

import sqlite3
from contextlib import closing
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import zb
from starter import web
from starter.db import db

router = APIRouter()


def _form_from_api(user) -> dict:
    """The form filled from the customer's Zero-Bot row; the local email
    when the API cannot be read."""
    form = {"email": user["email"], "username": user["email"].split("@")[0], "first_name": "", "last_name": ""}
    try:
        row = zb.get(f"/customers/{user['zb_customer_id']}")
    except zb.ZBError:
        return form
    return {"email": row.get("email") or form["email"], "username": row.get("username") or form["username"],
            "first_name": row.get("firstName") or "", "last_name": row.get("lastName") or ""}


@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
    user, go = web.need_user(request)
    if go:
        return go
    return web.page(request, "account.html", error="", form=_form_from_api(user),
                    ok=request.query_params.get("ok", ""))


@router.post("/account", response_class=HTMLResponse)
def account(request: Request, csrf: str = Form(...), email: str = Form(...), username: str = Form(...),
            first_name: str = Form(...), last_name: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    form = {"email": email.strip().lower(), "username": username.strip().lower(),
            "first_name": first_name.strip(), "last_name": last_name.strip()}
    try:
        # Zero-Bot validates the fields (the username's shape, the names'
        # length); its message is shown to the customer as it came.
        zb.call("PATCH", f"/customers/{user['zb_customer_id']}",
                {"email": form["email"], "username": form["username"],
                 "firstName": form["first_name"], "lastName": form["last_name"]})
    except zb.ZBError as e:
        return web.page(request, "account.html", error=e.message, form=form, ok="")
    try:
        with closing(db()) as c:
            c.execute("UPDATE users SET email = ? WHERE id = ?", (form["email"], user["id"]))
            c.commit()
    except sqlite3.IntegrityError:
        return web.page(request, "account.html", error="That email has an account; sign in.", form=form, ok="")
    return RedirectResponse("/account?" + urlencode({"ok": "Your account was updated."}), status_code=303)
