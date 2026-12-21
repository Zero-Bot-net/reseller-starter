"""The shop admin desk: the reseller's view of customers and servers.

Every page is behind /shop's Basic auth and refills from the reseller API,
so it shows what Zero-Bot has now rather than this site's cache. Actions
change the customer or server on Zero-Bot, then clean up what this site
kept locally (sessions, the users row, the cached server row). Renewing and
plan changes stay with the customer's own server page.
"""

import logging
from contextlib import closing

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

import zb
from starter import servers
from starter.admin import admin_page, back, check_csrf, require_admin
from starter.db import db

router = APIRouter(prefix="/shop", dependencies=[Depends(require_admin)])
log = logging.getLogger("starter")


def _local_customer_ids() -> set[int]:
    with closing(db()) as c:
        return {r[0] for r in c.execute("SELECT zb_customer_id FROM users")}


def _drop_sessions(customer_id: int):
    """A suspended or deleted customer is signed out of this site too."""
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE zb_customer_id = ?)",
                  (customer_id,))
        c.commit()


def _drop_customer(customer_id: int):
    with closing(db()) as c:
        c.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE zb_customer_id = ?)",
                  (customer_id,))
        c.execute("DELETE FROM users WHERE zb_customer_id = ?", (customer_id,))
        c.commit()


def _refresh(server_id: int):
    """Best effort: keep the local cache in step after an action that worked.
    The API call already succeeded, so a cache refresh must not fail it."""
    try:
        servers.refresh_server(server_id)
    except Exception as e:  # noqa: BLE001 - the cache is worth a warning, not an error
        log.warning("refresh of server %s after an admin action failed: %s", server_id, e)


# ------------------------------------------------------------------ dashboard

@router.get("", response_class=HTMLResponse)
def dashboard(request: Request):
    me, error = {}, request.query_params.get("error", "")
    try:
        me = zb.get("/me")
    except zb.ZBError as e:
        error = error or e.message
    return admin_page(request, "shop_dashboard.html", me=me, ok=request.query_params.get("ok", ""),
                      error=error)


# ------------------------------------------------------------------ customers

@router.get("/customers", response_class=HTMLResponse)
def customers_page(request: Request, before: str = "", q: str = ""):
    params = {"limit": 50}
    if before:
        params["before"] = before
    if q:
        params["q"] = q
    rows, next_before, error = [], "", request.query_params.get("error", "")
    try:
        rows, headers = zb.call("GET", "/customers", params=params)
        next_before = headers.get("X-Next-Before") or ""
    except zb.ZBError as e:
        error = error or e.message
    # Mark which Zero-Bot customers have an account here, so the admin knows
    # whether a login on this site exists (separate from the Zero-Bot one).
    local = _local_customer_ids()
    for row in rows:
        row["has_account"] = row.get("id") in local
    return admin_page(request, "shop_customers.html", rows=rows, next_before=next_before, before=before,
                      q=q, ok=request.query_params.get("ok", ""), error=error)


@router.post("/customers/{customer_id}/suspend")
def suspend_customer(request: Request, customer_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("POST", f"/customers/{customer_id}/suspend", {})
    except zb.ZBError as e:
        return back("/shop/customers", error=e.message)
    _drop_sessions(customer_id)
    return back("/shop/customers", ok="Customer suspended.")


@router.post("/customers/{customer_id}/unsuspend")
def unsuspend_customer(request: Request, customer_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("POST", f"/customers/{customer_id}/unsuspend", {})
    except zb.ZBError as e:
        return back("/shop/customers", error=e.message)
    return back("/shop/customers", ok="Customer unsuspended.")


@router.post("/customers/{customer_id}/delete")
def delete_customer(request: Request, customer_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("DELETE", f"/customers/{customer_id}")
    except zb.ZBError as e:
        # e.g. "Delete this customer's servers first."
        return back("/shop/customers", error=e.message)
    _drop_customer(customer_id)
    return back("/shop/customers", ok="Customer deleted.")


@router.post("/customers/{customer_id}/invite", response_class=HTMLResponse)
def invite_customer(request: Request, customer_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("POST", f"/customers/{customer_id}/invite", {})
    except zb.ZBError as e:
        return back("/shop/customers", error=e.message)
    return admin_page(request, "shop_invite.html", customer_id=customer_id,
                      link=data.get("setPasswordLink") or "",
                      expires_at=data.get("setPasswordLinkExpiresAt") or "")


# -------------------------------------------------------------------- servers

@router.get("/servers", response_class=HTMLResponse)
def servers_page(request: Request, before: str = "", q: str = "", customer_id: str = ""):
    customer_id = customer_id.strip()
    params = {"limit": 50}
    if before:
        params["before"] = before
    if q:
        params["q"] = q
    if customer_id:
        try:
            params["customerId"] = int(customer_id)
        except ValueError:
            return PlainTextResponse("customer_id must be a number.", status_code=400)
    rows, next_before, error = [], "", request.query_params.get("error", "")
    try:
        rows, headers = zb.call("GET", "/servers", params=params)
        next_before = headers.get("X-Next-Before") or ""
    except zb.ZBError as e:
        error = error or e.message
    return admin_page(request, "shop_servers.html", rows=rows, next_before=next_before, before=before,
                      q=q, customer_id=customer_id, ok=request.query_params.get("ok", ""), error=error)


@router.get("/servers/{server_id}", response_class=HTMLResponse)
def server_page(request: Request, server_id: int):
    try:
        row = zb.get(f"/servers/{server_id}")
    except zb.ZBError as e:
        if e.status == 404:
            return PlainTextResponse("Server not found.", status_code=404)
        raise
    return admin_page(request, "shop_server.html", s=row, ok=request.query_params.get("ok", ""),
                      error=request.query_params.get("error", ""))


@router.post("/servers/{server_id}/suspend")
def suspend_server(request: Request, server_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("POST", f"/servers/{server_id}/suspend")
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message)
    _refresh(server_id)
    return back(f"/shop/servers/{server_id}", ok="Server suspended.")


@router.post("/servers/{server_id}/unsuspend")
def unsuspend_server(request: Request, server_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("POST", f"/servers/{server_id}/unsuspend")
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message)
    _refresh(server_id)
    return back(f"/shop/servers/{server_id}", ok="Server switched back on.")


@router.post("/servers/{server_id}/auto-renew")
def auto_renew_server(request: Request, server_id: int, csrf_admin: str = Form(""), enabled: str = Form("0")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    on = enabled.strip().lower() in ("1", "on", "true", "yes")
    try:
        zb.call("POST", f"/servers/{server_id}/auto-renew", {"enabled": on})
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message)
    _refresh(server_id)
    return back(f"/shop/servers/{server_id}", ok="Auto-renew is on." if on else "Auto-renew is off.")


@router.post("/servers/{server_id}/panel-access")
def panel_access(request: Request, server_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("POST", f"/servers/{server_id}/panel-access", {})
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message)
    return back(f"/shop/servers/{server_id}", ok=data.get("message") or "Panel access granted.")


@router.post("/servers/{server_id}/delete")
def delete_server(request: Request, server_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        zb.call("DELETE", f"/servers/{server_id}")
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message)
    servers.remove_server(server_id)
    return back("/shop/servers", ok="Server deleted.")
