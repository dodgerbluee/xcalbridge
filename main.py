"""xCalBridge — FastAPI application."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from config import VERSION, ensure_dirs
from database import connect, init_db
from routes import admin, api, auth, feeds, preferences, ui
from services import accounts, logs, venues
from services.access import BodyLimit, access_middleware
from services.errors import UserError
from services.scheduler import start_scheduler, stop_scheduler
from services.web import render

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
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


app = FastAPI(
    title="xCalBridge",
    description="Convert sports schedules to ICS calendar feeds",
    version=VERSION,
    lifespan=lifespan,
)

app.middleware("http")(access_middleware)
app.add_middleware(BodyLimit)

# Mount static files
app.mount("/static", StaticFiles(directory="static"), name="static")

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
