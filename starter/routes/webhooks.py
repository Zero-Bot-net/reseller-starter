"""Zero-Bot webhooks: verify, deduplicate and refresh the cache."""

import json
import logging
from contextlib import closing

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from starlette.concurrency import run_in_threadpool

import zb
from starter import config, servers
from starter.db import db, now

router = APIRouter()
log = logging.getLogger("starter")


@router.post("/webhooks/zero-bot")
async def webhook(request: Request):
    """Set https://<this site>/webhooks/zero-bot as the webhook in the
    Zero-Bot dashboard, and its secret as ZB_WEBHOOK_SECRET."""
    raw = await request.body()
    # The rest is SQLite and a blocking API call: in a worker thread, so
    # the site keeps answering while it runs.
    return await run_in_threadpool(handle_webhook, raw, request.headers.get("Webhook-Signature", ""),
                                   request.headers.get("Webhook-Id", ""))


def handle_webhook(raw: bytes, signature: str, event_id: str):
    if not zb.verify_webhook(config.WEBHOOK_SECRET, raw, signature):
        return PlainTextResponse("bad signature", status_code=401)
    # A body that is not a JSON object is refused before the id is kept, so
    # a retry of the same event with a good body is still acted on.
    try:
        event = json.loads(raw)
    except ValueError:
        log.warning("webhook %s: bad JSON body", event_id)
        return PlainTextResponse("bad body", status_code=400)
    if not isinstance(event, dict):
        log.warning("webhook %s: body is not a JSON object", event_id)
        return PlainTextResponse("bad body", status_code=400)
    with closing(db()) as c:
        # A retry carries the same id: act once.
        if c.execute("INSERT OR IGNORE INTO webhook_seen VALUES (?, ?)", (event_id, now())).rowcount == 0:
            return PlainTextResponse("seen")
        c.commit()
    etype = event.get("type")
    data = event.get("data") or {}
    sid = data.get("serverId")
    log.info("webhook %s %s server %s", event_id, etype, sid)
    if sid:
        # The event says what happened; the server's full row (its panel
        # link, plan) comes from the API. A deleted one (404 or "deleted")
        # leaves the cache in refresh_server.
        try:
            servers.refresh_server(int(sid))
        except Exception as e:  # noqa: BLE001 - the sync catches up
            log.warning("webhook %s: refresh server %s: %s", event_id, sid, e)
    if etype == "wallet.low_balance":
        # Your Zero-Bot wallet does not hold the auto-renewals due before
        # `until`: top it up before they fail. Sent at most once a day.
        log.warning("Zero-Bot wallet is %s short of %s needed for %s auto-renewal(s) before %s: top it up",
                    data.get("short"), data.get("needed"), data.get("servers"), data.get("until"))
    elif etype == "server.auto_renew_failed":
        # Your wallet was short when an auto-renewal ran: top it up, and
        # tell the customer their server was not renewed.
        log.warning("webhook %s: auto-renew failed for server %s (%s) of customer %s: top up the Zero-Bot wallet "
                    "and tell the customer", event_id, sid, data.get("name"), data.get("customerId"))
    elif etype == "server.expired":
        # The term ran out and the server is off; ask the customer to pay.
        log.warning("webhook %s: server %s (%s) of customer %s expired: ask the customer to renew",
                    event_id, sid, data.get("name"), data.get("customerId"))
    elif etype == "ping":
        log.info("Zero-Bot test webhook received (event %s)", event_id)
    # Every other event (server.installed, server.renewed, server.deleted,
    # server.plan_changed, server.suspended, server.unsuspended) is in the
    # webhook line above and in the refreshed cache.
    return PlainTextResponse("ok")
