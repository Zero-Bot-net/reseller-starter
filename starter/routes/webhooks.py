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
    with closing(db()) as c:
        # A retry carries the same id: act once.
        if c.execute("INSERT OR IGNORE INTO webhook_seen VALUES (?, ?)", (event_id, now())).rowcount == 0:
            return PlainTextResponse("seen")
        c.commit()
    event = json.loads(raw)
    sid = (event.get("data") or {}).get("serverId")
    log.info("webhook %s %s server %s", event_id, event.get("type"), sid)
    if sid:
        # The event says what happened; the server's full row (its panel
        # link, plan) comes from the API.
        try:
            servers.refresh_server(int(sid))
        except Exception as e:  # noqa: BLE001 - the sync catches up
            log.warning("webhook %s: refresh server %s: %s", event_id, sid, e)
    if event.get("type") == "wallet.low_balance":
        # Your Zero-Bot wallet does not hold the auto-renewals due before
        # `until`: top it up before they fail. Sent at most once a day.
        d = event.get("data") or {}
        log.warning("Zero-Bot wallet is %s short of %s needed for %s auto-renewal(s) before %s: top it up",
                    d.get("short"), d.get("needed"), d.get("servers"), d.get("until"))
    # server.auto_renew_failed: your wallet was short. Top it up, and tell
    # your customer if you want to. server.expired: ask your customer to pay.
    return PlainTextResponse("ok")
