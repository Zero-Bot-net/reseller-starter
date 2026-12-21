"""Build the FastAPI app from the route modules."""

from fastapi import FastAPI

from starter.db import init_db
from starter.routes import ROUTERS
from starter.sync import start_sync


def create_app():
    init_db()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    for router in ROUTERS:
        app.include_router(router)
    app.on_event("startup")(start_sync)
    return app
