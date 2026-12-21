"""Home, order, pay and renew pages."""

import json
from contextlib import closing

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from starter import catalog, config, orders, servers, web
from starter.db import db

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def home(request: Request):
    user, go = web.need_user(request)
    if go:
        return go
    with closing(db()) as c:
        orders_rows = c.execute("SELECT * FROM orders WHERE user_id = ? AND status != 'done' ORDER BY id DESC LIMIT 10",
                                (user["id"],)).fetchall()
    return web.page(request, "home.html", servers=servers.my_servers(user), orders=orders_rows)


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
