"""Build the FastAPI app from the route modules."""

import logging

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

import zb
from starter.admin import Denied, denied_handler
from starter.db import init_db
from starter.routes import ROUTERS
from starter.sync import start_sync

log = logging.getLogger("starter")


async def zb_error_handler(request: Request, exc: zb.ZBError):
    """Zero-Bot answered with an error no route caught: its own message is
    safe to show, and the page says which service did not answer."""
    log.warning("Zero-Bot API error on %s %s: %s", request.method, request.url.path, exc)
    return PlainTextResponse(f"Zero-Bot did not answer: {exc.message}", status_code=502)


async def http_error_handler(request: Request, exc: httpx.HTTPError):
    """Zero-Bot could not be reached (network, timeout, TLS): no message of
    its own to show."""
    log.warning("Zero-Bot request failed on %s %s: %s", request.method, request.url.path, exc)
    return PlainTextResponse("Zero-Bot did not answer. Try again in a moment.", status_code=502)


def create_app():
    init_db()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(Denied, denied_handler)
    app.add_exception_handler(zb.ZBError, zb_error_handler)
    app.add_exception_handler(httpx.HTTPError, http_error_handler)
    for router in ROUTERS:
        app.include_router(router)
    app.on_event("startup")(start_sync)
    return app
