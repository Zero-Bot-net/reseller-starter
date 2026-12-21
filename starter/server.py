"""Build the FastAPI app from the route modules."""

from fastapi import FastAPI

from starter.admin import Denied, denied_handler
from starter.db import init_db
from starter.routes import ROUTERS
from starter.sync import start_sync


def create_app():
    init_db()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(Denied, denied_handler)
    for router in ROUTERS:
        app.include_router(router)
    app.on_event("startup")(start_sync)
    return app
