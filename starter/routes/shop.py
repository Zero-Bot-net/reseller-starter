"""Home, order, pay, server and renew pages."""

import json
from contextlib import closing
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

import zb
from starter import catalog, config, orders, servers, web
from starter.db import db

router = APIRouter()

# What switched a server off, as its suspendSource names it, in the shop's
# words to the customer. Zero-Bot's own values: shop = this shop's reseller
# suspended it, admin = Zero-Bot support, user = the customer's account,
# reseller = the shop itself is switched off, expiry = its term ran out.
SUSPEND_REASONS = {
    "shop": "switched off by the shop",
    "admin": "switched off by Zero-Bot support",
    "user": "switched off with your account",
    "reseller": "switched off by Zero-Bot support",
    "expiry": "switched off because its term ran out",
}


def _server_back(server_id: int, **msg):
    """Back to the server's page with one message (ok= or error=)."""
    return RedirectResponse(f"/servers/{server_id}?" + urlencode(msg), status_code=303)


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    user, go = web.need_user(request)
    if go:
        return go
    with closing(db()) as c:
        orders_rows = c.execute("SELECT * FROM orders WHERE user_id = ? AND status != 'done' ORDER BY id DESC LIMIT 10",
                                (user["id"],)).fetchall()
    return web.page(request, "home.html", servers=servers.my_servers(user), orders=orders_rows,
                    ok=request.query_params.get("ok", ""))


@router.get("/order", response_class=HTMLResponse)
def order_page(request: Request):
    _user, go = web.need_user(request)
    if go:
        return go
    plans, eggs, nodes = catalog.catalog()
    for p in plans:
        # From: the cheapest location, before a node's surcharge. The order
        # page shows the whole price for the node picked, before paying.
        p["yourPrice"] = catalog.your_price(float(p.get("priceFrom") or p.get("price") or 0))
    return web.page(request, "order.html", plans=plans, eggs=eggs, nodes=nodes, error="")


@router.post("/order")
def order(request: Request, csrf: str = Form(...), name: str = Form(...), plan_id: int = Form(...),
          egg_id: int = Form(...), node_id: int = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    plans, _, nodes = catalog.catalog()
    plan = next((p for p in plans if p["id"] == plan_id), None)
    node = next((n for n in nodes if n["id"] == node_id), None)
    if not plan or not node:
        return PlainTextResponse("No such plan or location.", status_code=400)
    cost = catalog.buy_cost(plan, node)
    body = {"name": name.strip()[:60] or "server", "planId": plan_id, "eggId": egg_id, "nodeId": node_id, "cycles": 1,
            "expectedTotal": cost}
    oid = orders.new_order(user, "buy", body, catalog.your_price(cost))
    return RedirectResponse(f"/orders/{oid}", status_code=303)


@router.post("/servers/{server_id}/renew")
def renew(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    mine = next((s for s in servers.my_servers(user) if s["id"] == server_id), None)
    if not mine:
        return PlainTextResponse("No such server.", status_code=404)
    cost = catalog.renew_cost(mine)
    oid = orders.new_order(user, "renew", {"cycles": 1, "expectedTotal": cost}, catalog.your_price(cost), server_id)
    return RedirectResponse(f"/orders/{oid}", status_code=303)


def _plan_options(server: dict) -> list[dict]:
    """The plans this server may move to, each with what the change costs
    this shop over the days left and the customer's price of it."""
    plans = catalog.catalog()[0]
    out = []
    for p in catalog.plan_change_options(server, plans):
        est = catalog.plan_change_estimate(server, p)
        out.append({**p, "change": est, "changePrice": catalog.your_price(est) if est is not None else None})
    return out


@router.get("/servers/{server_id}", response_class=HTMLResponse)
def server_page(request: Request, server_id: int):
    user, go = web.need_user(request)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    return web.page(request, "server.html", s=server,
                    suspend_reason=SUSPEND_REASONS.get(server.get("suspendSource") or "", "switched off"),
                    renew_price=catalog.your_price(catalog.renew_cost(server)), plans=_plan_options(server),
                    ok=request.query_params.get("ok", ""), error=request.query_params.get("error", ""))


@router.post("/servers/{server_id}/plan")
def change_plan(request: Request, server_id: int, csrf: str = Form(...), new_plan_id: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    try:
        wanted = int(new_plan_id)
    except ValueError:
        wanted = 0
    plan = next((p for p in catalog.plan_change_options(server, catalog.catalog()[0]) if p["id"] == wanted), None)
    if not plan:
        return PlainTextResponse("No such plan for this server.", status_code=400)
    estimate = catalog.plan_change_estimate(server, plan)
    if estimate is None:
        return PlainTextResponse("This server's term has ended; renew it first, then change the plan.", status_code=400)
    oid = orders.new_order(user, "plan", {"newPlanId": plan["id"], "newPlanName": plan["name"]},
                           catalog.your_price(estimate), server_id)
    return RedirectResponse(f"/orders/{oid}", status_code=303)


@router.post("/servers/{server_id}/auto-renew")
def auto_renew(request: Request, server_id: int, csrf: str = Form(...), enabled: str = Form("0")):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    on = enabled.strip().lower() in ("1", "on", "true", "yes")
    try:
        zb.call("POST", f"/servers/{server_id}/auto-renew", {"enabled": on})
    except zb.ZBError as e:
        return _server_back(server_id, error=e.message)
    # Show it at once; the next refresh or webhook carries Zero-Bot's row.
    server["autoRenew"] = on
    servers.store_server(server)
    return _server_back(server_id, ok="Auto-renew is on." if on else "Auto-renew is off.")


@router.post("/servers/{server_id}/suspend")
def suspend(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    try:
        zb.call("POST", f"/servers/{server_id}/suspend")
    except zb.ZBError as e:
        return _server_back(server_id, error=e.message)
    servers.refresh_server(server_id)
    return _server_back(server_id, ok="Server suspended.")


@router.post("/servers/{server_id}/unsuspend")
def unsuspend(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    try:
        zb.call("POST", f"/servers/{server_id}/unsuspend")
    except zb.ZBError as e:
        return _server_back(server_id, error=e.message)
    servers.refresh_server(server_id)
    return _server_back(server_id, ok="Server switched back on.")


@router.post("/servers/{server_id}/delete")
def delete(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    try:
        zb.call("DELETE", f"/servers/{server_id}")
    except zb.ZBError as e:
        return _server_back(server_id, error=e.message)
    servers.remove_server(server_id)
    return RedirectResponse("/?" + urlencode({"ok": "Server deleted."}), status_code=303)


@router.get("/orders/{oid}", response_class=HTMLResponse)
def order_view(request: Request, oid: int):
    user, go = web.need_user(request)
    if go:
        return go
    o = orders.my_order(user, oid)
    if not o:
        return PlainTextResponse("No such order.", status_code=404)
    return web.page(request, "pay.html", order=o, body=json.loads(o["body"]), stub=config.STUB_PAYMENTS)


@router.post("/orders/{oid}/pay")
def pay(request: Request, oid: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    o = orders.my_order(user, oid)
    if not o or o["status"] != "unpaid":
        return RedirectResponse(f"/orders/{oid}", status_code=303)
    if not orders.pay_stub(o):
        return PlainTextResponse("Payments are not set up yet.", status_code=501)
    with closing(db()) as c:
        c.execute("UPDATE orders SET status = 'paid' WHERE id = ? AND status = 'unpaid'", (oid,))
        c.commit()
    orders.fulfil(oid)
    return RedirectResponse(f"/orders/{oid}", status_code=303)
