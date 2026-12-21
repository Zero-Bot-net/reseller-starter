"""Home, order, pay, server and renew pages."""

import json
import logging
from contextlib import closing
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

import zb
from starter import catalog, config, orders, payments, servers, web
from starter.db import db

router = APIRouter()
log = logging.getLogger("starter")

# What switched a server off, as its suspendSource names it, in the shop's
# words to the customer. Zero-Bot's own values: shop = this shop's reseller
# suspended it, admin = Zero-Bot support, user = the customer's account,
# reseller = the shop itself is switched off, expiry = its term ran out.
SUSPEND_REASONS = {
    "shop": "by the shop",
    "admin": "by Zero-Bot support",
    "user": "with your account",
    "reseller": "by Zero-Bot support",
    "expiry": "because its term ran out",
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
        orders_rows = c.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 10",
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
        # From: the cheapest location that may sell this plan, at its own
        # price. The order page shows the whole price for the node picked,
        # before paying.
        compat = [n for n in nodes if not catalog.compatible_problem(p, None, n)]
        p["yourPrice"] = catalog.your_price(
            min(catalog.buy_cost(p, n) for n in compat) if compat else catalog.buy_cost(p, None))
    return web.page(request, "order.html", plans=plans, eggs=eggs, nodes=nodes, error="")


@router.post("/order")
def order(request: Request, csrf: str = Form(...), name: str = Form(...), plan_id: int = Form(...),
          egg_id: int = Form(...), node_id: int = Form(...), cycles: int = Form(1)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    if not 1 <= cycles <= 100:
        return PlainTextResponse("Cycles must be between 1 and 100.", status_code=400)
    plans, eggs, nodes = catalog.catalog()
    plan = next((p for p in plans if p["id"] == plan_id), None)
    egg = next((e for e in eggs if e["id"] == egg_id), None)
    node = next((n for n in nodes if n["id"] == node_id), None)
    if not plan or not egg or not node:
        return PlainTextResponse("No such plan, server type or location.", status_code=400)
    problem = catalog.compatible_problem(plan, egg, node)
    if problem:
        return PlainTextResponse(problem, status_code=400)
    cost = catalog.up_to_cent(catalog.buy_cost(plan, node) * cycles)
    body = {"name": name.strip()[:60] or "server", "planId": plan_id, "eggId": egg_id, "nodeId": node_id,
            "cycles": cycles, "expectedTotal": cost}
    oid = orders.new_order(user, "buy", body, catalog.your_price(cost))
    return RedirectResponse(f"/orders/{oid}", status_code=303)


@router.post("/servers/{server_id}/renew")
def renew(request: Request, server_id: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    mine = servers.owned_server(user, server_id)
    if not mine:
        return PlainTextResponse("No such server.", status_code=404)
    cost = catalog.renew_cost(mine)
    oid = orders.new_order(user, "renew", {"cycles": 1, "expectedTotal": cost}, catalog.your_price(cost), server_id)
    return RedirectResponse(f"/orders/{oid}", status_code=303)


def _plan_options(server: dict, plans: list[dict], nodes: list[dict]) -> tuple[list[dict], str]:
    """The plans this server may move to, each with what the change costs
    this shop over the days left and the customer's price of it, and a note
    when the server has no live term (no plan can be priced then)."""
    node_store = catalog.store_node_for(server, nodes)
    out = []
    for p in catalog.plan_change_options(server, plans):
        est = catalog.plan_change_estimate(server, p, node_store)
        out.append({**p, "change": est, "changePrice": catalog.your_price(est) if est is not None else None})
    if out and all(o["change"] is None for o in out):
        return [], "Renew the server first to change its plan."
    return out, ""


@router.get("/servers/{server_id}", response_class=HTMLResponse)
def server_page(request: Request, server_id: int):
    user, go = web.need_user(request)
    if go:
        return go
    server = servers.owned_server(user, server_id)
    if not server:
        return PlainTextResponse("No such server.", status_code=404)
    options, plan_note, plan_error = [], "", ""
    try:
        plans, _, nodes = catalog.catalog()
    except zb.ZBError as e:
        plans, nodes, plan_error = [], [], e.message
    except httpx.HTTPError:
        plans, nodes, plan_error = [], [], "Zero-Bot did not answer."
    if not plan_error:
        options, plan_note = _plan_options(server, plans, nodes)
    with closing(db()) as c:
        server_orders = c.execute(
            "SELECT id, kind, status FROM orders WHERE user_id = ? AND server_id = ? ORDER BY id DESC LIMIT 5",
            (user["id"], server_id)).fetchall()
    return web.page(request, "server.html", s=server,
                    suspend_reason=SUSPEND_REASONS.get(server.get("suspendSource") or "", ""),
                    renew_price=catalog.your_price(catalog.renew_cost(server)), plans=options, plan_error=plan_error,
                    plan_note=plan_note, server_orders=server_orders,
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
    try:
        plans, _, nodes = catalog.catalog()
    except zb.ZBError as e:
        return _server_back(server_id, error=e.message)
    plan = next((p for p in catalog.plan_change_options(server, plans) if p["id"] == wanted), None)
    if not plan:
        return PlainTextResponse("No such plan for this server.", status_code=400)
    estimate = catalog.plan_change_estimate(server, plan, catalog.store_node_for(server, nodes))
    if estimate is None:
        return PlainTextResponse("This server's term has ended; renew it first, then change the plan.", status_code=400)
    oid = orders.new_order(user, "plan", {"newPlanId": plan["id"], "newPlanName": plan["name"],
                                          "expectedTotal": estimate},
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
    body = json.loads(o["body"])
    buy_plan = buy_egg = buy_node = ""
    if o["kind"] == "buy":
        # The names picked when the order was made, from the catalog now; a
        # catalog failure just leaves them out, the payment page still works.
        try:
            plans, eggs, nodes = catalog.catalog()
            plan = next((p for p in plans if p.get("id") == body.get("planId")), None)
            egg = next((e for e in eggs if e.get("id") == body.get("eggId")), None)
            node = next((n for n in nodes if n.get("id") == body.get("nodeId")), None)
            buy_plan = (plan or {}).get("name") or ""
            buy_egg = (egg or {}).get("name") or ""
            buy_node = " · ".join(x for x in ((node or {}).get("name") or "",
                                              (node or {}).get("locationName") or "") if x)
        except (zb.ZBError, httpx.HTTPError):
            pass
    return web.page(request, "pay.html", order=o, body=body, stub=config.STUB_PAYMENTS,
                    payment_enabled=payments.enabled(), pay_ok=request.query_params.get("ok", ""),
                    pay_error=request.query_params.get("error", ""),
                    buy_plan=buy_plan, buy_egg=buy_egg, buy_node=buy_node)


@router.post("/orders/{oid}/pay")
def pay(request: Request, oid: int, csrf: str = Form(...)):
    user, go = web.need_user(request, csrf)
    if go:
        return go
    o = orders.my_order(user, oid)
    if not o or o["status"] != "unpaid":
        return RedirectResponse(f"/orders/{oid}", status_code=303)
    if orders.pay_stub(o):
        with closing(db()) as c:
            c.execute("UPDATE orders SET status = 'paid' WHERE id = ? AND status = 'unpaid'", (oid,))
            c.commit()
        orders.fulfil(oid)
        return RedirectResponse(f"/orders/{oid}", status_code=303)
    if not payments.enabled():
        return PlainTextResponse("Payments are not set up yet.", status_code=501)
    # One PayStation invoice per order: a retry starts (or reopens) the same
    # checkout, never a second invoice number.
    ref = o["pay_ref"] or ""
    if not ref:
        ref = payments.new_reference()
        with closing(db()) as c:
            c.execute("UPDATE orders SET pay_ref = ? WHERE id = ? AND status = 'unpaid' AND pay_ref = ''", (ref, oid))
            c.commit()
        o = orders.my_order(user, oid)
        ref = o["pay_ref"] or ref
    try:
        url = payments.initiate(oid, float(o["price"]), ref, user)
    except payments.PayStationError as e:
        if e.code == "duplicate":
            return RedirectResponse(f"/orders/{oid}?" + urlencode(
                {"error": "A PayStation checkout for this order is already open. Pay there, then press Check payment."}),
                status_code=303)
        log.warning("order %s: paystation initiate: %s", oid, e)
        return RedirectResponse(f"/orders/{oid}?" + urlencode(
            {"error": "The payment gateway did not answer. Try again in a moment."}), status_code=303)
    return RedirectResponse(url, status_code=303)


@router.post("/orders/{oid}/check")
def check_payment(request: Request, oid: int, csrf: str = Form(...)):
    """Ask PayStation about an order's payment now (the customer came back
    before the callback, or wants to check). Settles on a verified paid
    answer, the same as the callback and IPN."""
    user, go = web.need_user(request, csrf)
    if go:
        return go
    o = orders.my_order(user, oid)
    if not o or o["status"] != "unpaid" or not payments.enabled():
        return RedirectResponse(f"/orders/{oid}", status_code=303)
    outcome = payments.confirm(o)
    if outcome == "paid":
        return RedirectResponse(f"/orders/{oid}?" + urlencode({"ok": "Payment confirmed."}), status_code=303)
    if outcome == "failed":
        return RedirectResponse(f"/orders/{oid}?" + urlencode(
            {"error": "The payment was not completed."}), status_code=303)
    if outcome == "refused":
        return RedirectResponse(f"/orders/{oid}?" + urlencode(
            {"error": "The amount paid does not match this order."}), status_code=303)
    if outcome == "pending":
        return RedirectResponse(f"/orders/{oid}?" + urlencode(
            {"error": "The payment is still being confirmed. Try again in a moment."}), status_code=303)
    return RedirectResponse(f"/orders/{oid}?" + urlencode(
        {"error": "We could not confirm the payment yet. Try again in a moment."}), status_code=303)
