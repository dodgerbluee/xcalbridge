"""xCalBridge — FastAPI application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from config import VERSION, ensure_dirs
from database import connect, init_db
from routes import admin, api, auth, feeds, preferences, ui
from services import accounts, logs, venues
from services.access import BodyLimit, access_middleware
from services.errors import UserError
from services.scheduler import start_scheduler, stop_scheduler
from services.web import STATIC_VERSION, render

logs.install()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan — startup and shutdown."""
    # Startup
    logger.info("Starting xCalBridge %s", VERSION)
    ensure_dirs()
    init_db()
    venues.learn_places()
    accounts.announce_setup_code()
    start_scheduler()
    logger.info("Application ready")
    yield
    # Shutdown
    stop_scheduler()
    logger.info("Shutting down")


class Static(StaticFiles):
    """Pages link to a file with the version of all files, so a browser can keep that one for good."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        # A new font gets a new name, as the style sheet cannot add the version
        if scope["query_string"] == f"v={STATIC_VERSION}".encode() or path.startswith("fonts/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app = FastAPI(
    title="xCalBridge",
    description="Convert sports schedules to ICS calendar feeds",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,  # FastAPI's own pages load their viewer from another website
    redoc_url=None,
)

app.middleware("http")(access_middleware)
app.add_middleware(BodyLimit)

# Mount static files
app.mount("/static", Static(directory="static"), name="static")

# Include routers
app.include_router(api.router)
app.include_router(feeds.router)
app.include_router(auth.router)
app.include_router(preferences.router)
app.include_router(admin.router)
app.include_router(ui.router)


@app.get("/healthz", include_in_schema=False)
def health() -> dict:
    with connect() as conn:
        conn.execute("SELECT 1 FROM sources LIMIT 1")
    return {"status": "ok", "version": VERSION}


@app.get("/docs", include_in_schema=False)
def api_reference(request: Request) -> Response:
    return render(request, "docs.html")


@app.get("/redoc", include_in_schema=False)
def other_api_reference() -> Response:
    return RedirectResponse("/docs", status_code=303)


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return FileResponse("static/icon-192.png", media_type="image/png")


@app.exception_handler(UserError)
async def explain_mistake(request: Request, exc: UserError) -> Response:
    return JSONResponse({"detail": str(exc), "field": exc.field}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def explain_invalid(request: Request, exc: RequestValidationError) -> Response:
    # "detail" keeps FastAPI's shape for scripts, without echoing what was sent
    problems = [{"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse({"detail": problems}, status_code=422)


@app.exception_handler(StarletteHTTPException)
async def explain_refusal(request: Request, exc: HTTPException) -> Response:
    path = request.url.path
    if (request.method == "GET" and not path.startswith(("/api/", "/feeds/", "/static/"))
            and "x-requested-with" not in request.headers and hasattr(request.state, "accounts")):
        return render(request, "error.html", status_code=exc.status_code, message=exc.detail)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(Exception)
async def explain_crash(request: Request, exc: Exception) -> Response:
    logger.error("%s %s failed", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": "Something went wrong. The details are in the server log."}, status_code=500)


if __name__ == "__main__":
    import uvicorn
    from config import HOST, PORT

    uvicorn.run("main:app", host=HOST, port=PORT, reload=True, proxy_headers=False)
