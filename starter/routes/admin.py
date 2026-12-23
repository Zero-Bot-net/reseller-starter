"""The shop admin desk: the reseller's view of customers and servers.

Every page is behind /shop's Basic auth and refills from the reseller API,
so it shows what Zero-Bot has now rather than this site's cache. Actions
change the customer or server on Zero-Bot, then clean up what this site
kept locally (sessions, the users row, the cached server row). The desk can
also buy a server for any customer and renew or change the plan of a server
through the reseller API, with an Idempotency-Key on every charge.

Wallet transactions, webhook deliveries and brand / panel-domain settings
are read or changed here too; anything only the signed-in Zero-Bot dashboard
may change (daily cap, webhook URL/secret, API keys) is shown as a note.
"""

import logging
import re
import secrets
from contextlib import closing

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

import zb
from starter import auth, catalog, servers
from starter.admin import admin_page, back, check_csrf, require_admin
from starter.db import db

router = APIRouter(prefix="/shop", dependencies=[Depends(require_admin)])
log = logging.getLogger("starter")


def _local_customers() -> dict[int, int]:
    """zb_customer_id -> reset_requested_at (0 if none) for accounts here."""
    with closing(db()) as c:
        return {r["zb_customer_id"]: r["reset_requested_at"] or 0
                for r in c.execute("SELECT zb_customer_id, reset_requested_at FROM users")}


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
    auth.clear_reset(customer_id)


def _refresh(server_id: int):
    """Best effort: keep the local cache in step after an action that worked.
    The API call already succeeded, so a cache refresh must not fail it."""
    try:
        servers.refresh_server(server_id)
    except Exception as e:  # noqa: BLE001 - the cache is worth a warning, not an error
        log.warning("refresh of server %s after an admin action failed: %s", server_id, e)


def _form_key(given: str, prefix: str) -> str:
    """The Idempotency-Key this desk already minted (a submitted hidden field
    or the query string on an error page), or a fresh one. Keeping the same
    key across retries means the wallet is charged at most once."""
    given = (given or "").strip()
    if re.fullmatch(rf"{re.escape(prefix)}-[0-9a-f]{{24}}", given):
        return given
    return f"{prefix}-{secrets.token_hex(12)}"


_RETRY_MSG = ("Zero-Bot did not answer. Try again — the same request key is kept, "
              "so your wallet is charged at most once.")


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


# ------------------------------------------------------------------ buy a server

@router.get("/buy", response_class=HTMLResponse)
def buy_page(request: Request, customer_id: str = "", idem_key: str = ""):
    customer_id = customer_id.strip()
    customers, error = [], request.query_params.get("error", "")
    try:
        customers, _headers = zb.call("GET", "/customers", params={"limit": 500})
    except zb.ZBError as e:
        error = error or e.message
    except httpx.HTTPError:
        error = error or "Zero-Bot did not answer."
    plans, eggs, nodes = [], [], []
    try:
        plans, eggs, nodes = catalog.catalog()
    except zb.ZBError as e:
        error = error or e.message
    except httpx.HTTPError:
        error = error or "Zero-Bot did not answer."
    me = {}
    try:
        me = zb.get("/me")
    except (zb.ZBError, httpx.HTTPError):
        me = {}
    for p in plans:
        compat = [n for n in nodes if not catalog.compatible_problem(p, None, n)]
        cost = max(catalog.buy_cost(p, n) for n in compat) if compat else catalog.buy_cost(p, None)
        p["maxCost"] = cost
    if customer_id and not any(str(c.get("id")) == customer_id for c in customers):
        customers = [{"id": customer_id, "email": "", "username": ""}, *customers]
    return admin_page(request, "shop_buy.html", customers=customers, customer_id=customer_id,
                      plans=plans, eggs=eggs, nodes=nodes, me=me if isinstance(me, dict) else {},
                      idem_key=_form_key(idem_key, "panel-buy"),
                      ok=request.query_params.get("ok", ""), error=error)


@router.post("/buy")
def buy_server(request: Request, csrf_admin: str = Form(""), customer_id: int = Form(0), name: str = Form(""),
               plan_id: int = Form(0), egg_id: int = Form(0), node_id: int = Form(0), cycles: int = Form(0),
               idem_key: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    key = _form_key(idem_key, "panel-buy")
    if not 1 <= cycles <= 100:
        return back("/shop/buy", error="Cycles must be between 1 and 100.", customer_id=str(customer_id),
                    idem_key=key)
    try:
        plans, eggs, nodes = catalog.catalog()
    except zb.ZBError as e:
        return back("/shop/buy", error=e.message, customer_id=str(customer_id), idem_key=key)
    except httpx.HTTPError:
        return back("/shop/buy", error=_RETRY_MSG, customer_id=str(customer_id), idem_key=key)
    plan = next((p for p in plans if p.get("id") == plan_id), None)
    egg = next((e for e in eggs if e.get("id") == egg_id), None)
    node = next((n for n in nodes if n.get("id") == node_id), None)
    if not plan or not egg or not node:
        return back("/shop/buy", error="No such plan, server type or location.", customer_id=str(customer_id),
                    idem_key=key)
    problem = catalog.compatible_problem(plan, egg, node)
    if problem:
        return back("/shop/buy", error=problem, customer_id=str(customer_id), idem_key=key)
    cost = catalog.up_to_cent(catalog.buy_cost(plan, node) * cycles)
    body = {"name": name.strip()[:60] or "server", "planId": plan_id, "eggId": egg_id, "nodeId": node_id,
            "cycles": cycles, "expectedTotal": cost}
    try:
        row, _ = zb.call("POST", f"/customers/{customer_id}/servers", body, idempotency_key=key)
    except zb.ZBError as e:
        return back("/shop/buy", error=e.message, customer_id=str(customer_id), idem_key=key)
    except httpx.HTTPError:
        return back("/shop/buy", error=_RETRY_MSG, customer_id=str(customer_id), idem_key=key)
    servers.store_server(row)
    return back(f"/shop/servers/{row['id']}",
                ok=f"Server bought (id {row['id']}, {plan.get('name') or 'plan'}), charged up to {cost:.2f}.")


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
    local = _local_customers()
    for row in rows:
        row["has_account"] = row.get("id") in local
        row["reset_requested"] = bool(local.get(row.get("id")))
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
        # A 502 here says the account is suspended already, only a server's
        # panel switch-off failed: the customer is still signed out here.
        if e.status == 502 and "customer is suspended" in e.message.lower():
            _drop_sessions(customer_id)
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
    link = data.get("setPasswordLink") or ""
    auth.remember_invite(link, customer_id)
    return admin_page(request, "shop_invite.html", customer_id=customer_id,
                      link=link,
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
def server_page(request: Request, server_id: int, idem_renew: str = "", idem_plan: str = ""):
    try:
        row = zb.get(f"/servers/{server_id}")
    except zb.ZBError as e:
        if e.status == 404:
            return PlainTextResponse("Server not found.", status_code=404)
        raise
    try:
        renew_cost = catalog.renew_cost(row)
    except (TypeError, ValueError):
        renew_cost = None
    plan_options, plan_error, plan_note = [], "", ""
    try:
        plans, _, nodes = catalog.catalog()
        node_store = catalog.store_node_for(row, nodes)
        for p in catalog.plan_change_options(row, plans):
            plan_options.append({"id": p["id"], "name": p.get("name") or "plan",
                                 "estimate": catalog.plan_change_estimate(row, p, node_store)})
        if plan_options and all(o["estimate"] is None for o in plan_options):
            plan_options, plan_note = [], "Renew the server first to change its plan."
    except zb.ZBError as e:
        plan_error = e.message
    except httpx.HTTPError:
        plan_error = "Zero-Bot did not answer."
    return admin_page(request, "shop_server.html", s=row, renew_cost=renew_cost,
                      plan_options=plan_options, plan_error=plan_error, plan_note=plan_note,
                      idem_renew=_form_key(idem_renew, "panel-renew"),
                      idem_plan=_form_key(idem_plan, "panel-plan"),
                      ok=request.query_params.get("ok", ""), error=request.query_params.get("error", ""))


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


@router.post("/servers/{server_id}/renew")
def renew_server(request: Request, server_id: int, csrf_admin: str = Form(""), idem_key: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    key = _form_key(idem_key, "panel-renew")
    try:
        row = zb.get(f"/servers/{server_id}")
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message, idem_renew=key)
    except httpx.HTTPError:
        return back(f"/shop/servers/{server_id}", error=_RETRY_MSG, idem_renew=key)
    cost = catalog.renew_cost(row)
    try:
        zb.call("POST", f"/servers/{server_id}/renew", {"cycles": 1, "expectedTotal": cost}, idempotency_key=key)
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message, idem_renew=key)
    except httpx.HTTPError:
        return back(f"/shop/servers/{server_id}", error=_RETRY_MSG, idem_renew=key)
    _refresh(server_id)
    return back(f"/shop/servers/{server_id}", ok=f"Renewed one cycle; charged up to {cost:.2f}.")


@router.post("/servers/{server_id}/plan")
def change_server_plan(request: Request, server_id: int, csrf_admin: str = Form(""),
                       new_plan_id: int = Form(0), idem_key: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    key = _form_key(idem_key, "panel-plan")
    try:
        row = zb.get(f"/servers/{server_id}")
        plans, _, nodes = catalog.catalog()
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message, idem_plan=key)
    except httpx.HTTPError:
        return back(f"/shop/servers/{server_id}", error=_RETRY_MSG, idem_plan=key)
    chosen = next((p for p in catalog.plan_change_options(row, plans) if p.get("id") == new_plan_id), None)
    if not chosen:
        return back(f"/shop/servers/{server_id}", error="That plan is not available for this server.",
                    idem_plan=key)
    estimate = catalog.plan_change_estimate(row, chosen, catalog.store_node_for(row, nodes))
    if estimate is None:
        return back(f"/shop/servers/{server_id}",
                    error="This server's term has ended. Renew it first, then change the plan.", idem_plan=key)
    try:
        zb.call("POST", f"/servers/{server_id}/plan", {"newPlanId": new_plan_id, "expectedTotal": estimate},
                idempotency_key=key)
    except zb.ZBError as e:
        return back(f"/shop/servers/{server_id}", error=e.message, idem_plan=key)
    except httpx.HTTPError:
        return back(f"/shop/servers/{server_id}", error=_RETRY_MSG, idem_plan=key)
    _refresh(server_id)
    return back(f"/shop/servers/{server_id}", ok="Plan change done.")


# --------------------------------------------------------------- transactions

@router.get("/transactions", response_class=HTMLResponse)
def transactions_page(request: Request, before: str = "", type_: str = Query("", alias="type")):
    params = {"limit": 50}
    if before:
        params["before"] = before
    if type_:
        params["type"] = type_
    rows, next_before, error = [], "", request.query_params.get("error", "")
    try:
        rows, headers = zb.call("GET", "/transactions", params=params)
        next_before = headers.get("X-Next-Before") or ""
    except zb.ZBError as e:
        error = error or e.message
    return admin_page(request, "shop_transactions.html", rows=rows, next_before=next_before, before=before,
                      tx_type=type_, ok=request.query_params.get("ok", ""), error=error)


# -------------------------------------------------------------------- webhooks

@router.get("/webhooks", response_class=HTMLResponse)
def webhooks_page(request: Request, before: str = "", status: str = ""):
    wh, rows, next_before, error = {}, [], "", request.query_params.get("error", "")
    try:
        wh = zb.get("/webhook")
    except zb.ZBError as e:
        error = error or e.message
    params = {"limit": 50}
    if before:
        params["before"] = before
    if status:
        params["status"] = status
    try:
        rows, headers = zb.call("GET", "/webhook/deliveries", params=params)
        next_before = headers.get("X-Next-Before") or ""
    except zb.ZBError as e:
        error = error or e.message
    return admin_page(request, "shop_webhooks.html", wh=wh, rows=rows, next_before=next_before, before=before,
                      status=status, ok=request.query_params.get("ok", ""), error=error)


@router.post("/webhooks/test")
def webhook_test(request: Request, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("POST", "/webhook/test", {})
    except zb.ZBError as e:
        return back("/shop/webhooks", error=e.message)
    return back("/shop/webhooks", ok=(data or {}).get("message") or "Test queued.")


@router.post("/webhooks/deliveries/{delivery_id}/retry")
def retry_delivery(request: Request, delivery_id: int, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("POST", f"/webhook/deliveries/{delivery_id}/retry", {})
    except zb.ZBError as e:
        return back("/shop/webhooks", error=e.message)
    return back("/shop/webhooks", ok=(data or {}).get("message") or "Queued again.")


# -------------------------------------------------------------------- settings

@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    me, pd, error = {}, {}, request.query_params.get("error", "")
    try:
        me = zb.get("/me")
    except zb.ZBError as e:
        error = error or e.message
    try:
        pd = zb.get("/panel-domain")
    except zb.ZBError as e:
        error = error or e.message
    tenant = (me.get("tenant") or {}) if isinstance(me, dict) else {}
    return admin_page(request, "shop_settings.html", t=tenant, pd=pd if isinstance(pd, dict) else {},
                      ok=request.query_params.get("ok", ""), error=error)


@router.post("/settings")
def save_settings(request: Request, csrf_admin: str = Form(""), name: str = Form(""), logo_url: str = Form(""),
                  accent_color: str = Form(""), support_url: str = Form(""), site_url: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    # Only the brand fields here: dailySpendCap is dashboard-only (403 with a key).
    body = {"name": name.strip(), "logoUrl": logo_url.strip(), "accentColor": accent_color.strip(),
            "supportUrl": support_url.strip(), "siteUrl": site_url.strip()}
    try:
        zb.call("PATCH", "/me", body)
    except zb.ZBError as e:
        return back("/shop/settings", error=e.message)
    return back("/shop/settings", ok="Saved.")


@router.post("/settings/panel-domain")
def set_panel_domain(request: Request, csrf_admin: str = Form(""), host: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    host = host.strip()
    try:
        data, _ = zb.call("PUT", "/panel-domain", {"host": host})
    except zb.ZBError as e:
        return back("/shop/settings", error=e.message)
    ok = f"Panel domain pending verify: {host}"
    if isinstance(data, dict) and data.get("status"):
        ok += f" ({data['status']})"
    return back("/shop/settings", ok=ok)


@router.post("/settings/panel-domain/verify")
def verify_panel_domain(request: Request, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("POST", "/panel-domain/verify", {})
    except zb.ZBError as e:
        return back("/shop/settings", error=e.message)
    data = data if isinstance(data, dict) else {}
    ok = f"Verified: {data['host']}" if data.get("host") else "Verified."
    if data.get("status"):
        ok += f" ({data['status']})"
    return back("/shop/settings", ok=ok)


@router.post("/settings/panel-domain/remove")
def remove_panel_domain(request: Request, csrf_admin: str = Form("")):
    go = check_csrf(request, csrf_admin)
    if go:
        return go
    try:
        data, _ = zb.call("DELETE", "/panel-domain")
    except zb.ZBError as e:
        return back("/shop/settings", error=e.message)
    msg = data.get("message") if isinstance(data, dict) else ""
    return back("/shop/settings", ok=msg or "Panel domain removed.")
