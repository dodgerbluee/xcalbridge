"""Decides who may make a request, before any route runs."""

from __future__ import annotations

import base64
import binascii
from typing import Awaitable, Callable, Optional, Tuple
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from config import MAX_UPLOAD_SIZE
from database import get_setting
from services import accounts

COOKIE = "xcalbridge_session"

# Calendar apps fetch feeds without signing in. That must never change.
_PUBLIC_PREFIXES = ("/feeds/", "/static/")
_PUBLIC_PATHS = {"/healthz", "/favicon.ico", "/sign-in", "/setup"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
    ),
}


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def is_https(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return (forwarded or request.url.scheme) == "https"


def set_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=accounts.MAX_SECONDS, path="/",
                        httponly=True, samesite="lax", secure=is_https(request))


def _basic_credentials(request: Request) -> Optional[Tuple[str, str]]:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        username, _, password = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return username, password


def _identify(request: Request) -> None:
    """Fill in request.state: who this is, and whether accounts are in use at all."""
    state = request.state
    state.user = state.session = None
    state.accounts = accounts.any_users()
    state.setup_required = not state.accounts and get_setting("setup_required") == "1"
    if not state.accounts:
        return
    token = request.cookies.get(COOKIE)
    found = accounts.find_session(token) if token else None
    if found:
        state.user, state.session = found
        return
    credentials = _basic_credentials(request) if path_is_api(request) else None
    if credentials:
        try:
            state.user = accounts.authenticate(*credentials, client_address(request))
        except accounts.AccountError:
            pass


def path_is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def _refuse(request: Request, status: int, message: str, page: str = "") -> Response:
    in_page = path_is_api(request) or "x-requested-with" in request.headers
    if page and request.method in ("GET", "HEAD") and not in_page:
        return RedirectResponse(page, status_code=303)
    return JSONResponse({"detail": message}, status_code=status)


def _check(request: Request) -> Optional[Response]:
    """Return the refusal, or nothing when the request may go on."""
    state, path = request.state, request.url.path
    if request.method not in _SAFE_METHODS:
        # Another website must not be able to use someone's browser to change things.
        # Scripts send neither header, so they are not affected.
        site = request.headers.get("sec-fetch-site")
        from_browser = site is not None or "origin" in request.headers
        if site in ("cross-site", "same-site"):
            return _refuse(request, 403, "This request came from another website.")
        if (from_browser or state.session) and not accounts.valid_request_token(
            state.session, request.headers.get("x-csrf-token", "")
        ):
            return _refuse(request, 403, "This page is out of date. Reload it and try again.")
    if path in _PUBLIC_PATHS:
        return None
    if state.setup_required:
        return _refuse(request, 403, "Open this app in a browser and create the admin account first.", "/setup")
    if state.accounts and not state.user:
        target = "/sign-in" if path == "/" else f"/sign-in?next={quote(path)}"
        return _refuse(request, 401, "Sign in first.", target)
    return None


async def access_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    path = request.url.path
    refusal = None
    if not path.startswith(_PUBLIC_PREFIXES):
        await run_in_threadpool(_identify, request)
        refusal = await run_in_threadpool(_check, request)
    response = refusal or await call_next(request)
    for name, value in _HEADERS.items():
        # The API reference page loads its viewer from elsewhere
        if name != "Content-Security-Policy" or path not in ("/docs", "/redoc"):
            response.headers.setdefault(name, value)
    if not path.startswith(_PUBLIC_PREFIXES):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


def is_admin(request: Request) -> bool:
    """Without accounts, everyone who can open the app looks after it."""
    return not request.state.accounts or bool(request.state.user and request.state.user.is_admin)


def require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(403, "Only an instance admin can do that.")


def require_admin_account(request: Request) -> None:
    """For Admin, which does not exist until there are accounts."""
    if not request.state.user or not request.state.user.is_admin:
        raise HTTPException(403, "Only an instance admin can do that.")


class BodyLimit:
    """Stop reading a request once it is larger than any file this app accepts."""

    def __init__(self, app: ASGIApp, limit: int = MAX_UPLOAD_SIZE + 5 * 1024 * 1024) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        refusal = JSONResponse(
            {"detail": f"That file is too large. The limit is {MAX_UPLOAD_SIZE // 1024 // 1024} MB."}, status_code=413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > self.limit:
            await refusal(scope, receive, send)
            return
        size, refused = 0, False

        async def limited_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > self.limit:
                raise HTTPException(413)
            return message

        async def explained_send(message: Message) -> None:
            nonlocal refused
            if size <= self.limit:
                await send(message)
            elif not refused:
                refused = True
                await refusal(scope, receive, send)

        await self.app(scope, limited_receive, explained_send)
