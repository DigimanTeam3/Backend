"""FastAPI application: CORS, error contract, `/api` routes and static badge images."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers

# Resolved from the package, so it works whatever the working directory is.
STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app() -> FastAPI:
    settings = get_settings()
    prefix = settings.api_prefix

    app = FastAPI(
        title="Digiman Backend API",
        version="0.1.0",
        docs_url=f"{prefix}/docs",
        redoc_url=f"{prefix}/redoc",
        openapi_url=f"{prefix}/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_origin_regex=settings.cors_origin_regex or None,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # The client reads Retry-After on 429 (M12); it is not a CORS-safelisted header.
        expose_headers=["Retry-After"],
    )

    register_exception_handlers(app)
    app.include_router(api_router, prefix=prefix)

    # Badge images are stored as `/static/badges/<file>.svg` by the reward RPCs.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    if prefix:
        # Same files under the API prefix: the frontend host only proxies `/api/*`.
        app.mount(f"{prefix}/static", StaticFiles(directory=STATIC_DIR), name="api-static")

    return app


app = create_app()
