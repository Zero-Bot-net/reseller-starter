"""PayStation's pages: the customer's browser callback and its IPN."""

import json
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from starter import payments

router = APIRouter()
log = logging.getLogger("starter")


def _back(o, outcome: str) -> RedirectResponse:
    if outcome == "paid":
        return RedirectResponse(f"/orders/{o['id']}?" + urlencode({"ok": "Payment confirmed."}), status_code=303)
    if outcome == "failed":
        return RedirectResponse(f"/orders/{o['id']}?" + urlencode({"error": "The payment was not completed."}), status_code=303)
    if outcome == "refused":
        return RedirectResponse(f"/orders/{o['id']}?" + urlencode({"error": "The amount paid does not match this order."}), status_code=303)
    if outcome == "pending":
        return RedirectResponse(f"/orders/{o['id']}?" + urlencode(
            {"error": "The payment is still being confirmed. Try Check payment in a moment."}), status_code=303)
    return RedirectResponse(f"/orders/{o['id']}?" + urlencode(
        {"error": "We could not confirm the payment yet. Try Check payment in a moment."}), status_code=303)


@router.get("/payments/paystation/callback")
def paystation_callback(request: Request):
    """Where PayStation sends the customer's browser back (GET, with
    invoice_number among the query). The query is only a hint: the order is
    settled from PayStation's own status answer."""
    ref = (request.query_params.get("invoice_number") or "").strip()
    o = payments.order_by_ref(ref) if len(ref) <= 64 else None
    if not o:
        return PlainTextResponse("Unknown payment.", status_code=404)
    return _back(o, payments.confirm(o))


@router.post("/payments/paystation/ipn")
async def paystation_ipn(request: Request):
    """PayStation's server-to-server notice (JSON, no authentication). Only
    invoice_number is used to find the order; the payment is confirmed with
    the status API. A non-2xx makes PayStation retry, which is wanted only
    when the status API could not be reached."""
    raw = await request.body()
    return await run_in_threadpool(handle_ipn, raw)


def handle_ipn(raw: bytes):
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse({"status": "error", "message": "invalid body"}, status_code=400)
    if not isinstance(body, dict) or not isinstance(body.get("invoice_number"), str) \
            or not body["invoice_number"].strip():
        return JSONResponse({"status": "error", "message": "invoice_number required"}, status_code=400)
    ref = body["invoice_number"].strip()
    o = payments.order_by_ref(ref) if len(ref) <= 64 else None
    if not o:
        return JSONResponse({"status": "ignored", "message": "unknown invoice"})
    outcome = payments.confirm(o)
    if outcome == "error":
        return JSONResponse({"status": "error", "message": "status check unavailable, retry"}, status_code=503)
    if outcome == "refused":
        return JSONResponse({"status": "error", "message": "amount does not match the order"})
    return JSONResponse({"status": "success"})
