"""Decides who may make a request, before any route runs."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import logging
import time
from typing import Awaitable, Callable, Optional, Set, Tuple
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import config
from config import MAX_UPLOAD_SIZE
from database import get_setting
from services import accounts, logs, sso
from services.errors import UserError

logger = logging.getLogger(__name__)

COOKIE = "xcalbridge_session"
DEVICE_COOKIE = "xcalbridge_device"

# Calendar apps fetch feeds without signing in. That must never change.
_PUBLIC_PREFIXES = ("/feeds/", "/static/")
_PUBLIC_PATHS = {"/healthz", "/favicon.ico", "/sign-in", "/setup", "/sign-in/sso", sso.CALLBACK, sso.CONNECT,
                 sso.CONNECT + "/cancel"}
_INVITES = "/invite/"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'self'"
    ),
}


_told_about: Set[str] = set()


def _trusted(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return any(address in network for network in config.TRUSTED_PROXIES)


def client_address(request: Request) -> str:
    """Where a request comes from. Anyone can send X-Forwarded-For, so only a trusted proxy is believed."""
    address = request.client.host if request.client else "unknown"
    hops = [hop.strip() for hop in ",".join(request.headers.getlist("x-forwarded-for")).split(",") if hop.strip()]
    if hops and not _trusted(address) and not _told_about:
        _told_about.add(address)
        logger.warning("A proxy at %s passes requests on, so everyone behind it shares one limit on wrong "
                       "passwords. If the proxy is yours, set TRUSTED_PROXIES to its address.", address)
    # Each proxy adds the address it saw at the end, so what a visitor made up stays at the front.
    while hops and _trusted(address):
        try:
            address = str(ipaddress.ip_address(hops.pop()))
        except ValueError:
            break
    return address


def is_https(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return (forwarded or request.url.scheme) == "https"


def set_cookie(request: Request, response: Response, user: accounts.User) -> None:
    """Sign the browser in, and remember that it belongs to this person."""
    response.set_cookie(COOKIE, accounts.start_session(user), max_age=accounts.MAX_SECONDS, path="/",
                        httponly=True, samesite="lax", secure=is_https(request))
    set_device_cookie(request, response, user)


def set_device_cookie(request: Request, response: Response, user: accounts.User) -> None:
    response.set_cookie(DEVICE_COOKIE, accounts.device_cookie(user.id), max_age=accounts.DEVICE_SECONDS, path="/sign-in",
                        httponly=True, samesite="lax", secure=is_https(request))


def set_attempt(request: Request, provider: sso.Provider, next_page: str = "/", link_session: str = "") -> Response:
    """Answer with the provider's page to go to, and remember this attempt in the browser."""
    here = request.headers.get("origin", "")
    if here and here.lower() != provider.app_url.lower():
        # The cookie would stay behind at this address, and the provider answers at the other one
        raise UserError(f"Open this app at {provider.app_url} to use {provider.name}.")
    try:
        page, cookie = sso.begin(provider, next_page, link_session)
    except sso.SsoError as exc:
        logger.warning("Single sign-on failed: %s", exc)
        raise UserError(f"{provider.name} does not answer. Use your password, or try again later.") from None
    response = JSONResponse({"toast": "", "goto": page})
    response.set_cookie(sso.COOKIE, cookie, max_age=sso.COOKIE_SECONDS, path=sso.COOKIE_PATH,
                        httponly=True, samesite="lax", secure=is_https(request))
    return response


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
    state.too_many = ""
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
        except accounts.TooManyAttempts as exc:
            state.too_many = str(exc)
        except accounts.AccountError:
            pass


def path_is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def _refuse(request: Request, status: int, message: str, page: str = "") -> Response:
    in_page = path_is_api(request) or "x-requested-with" in request.headers
    if page and request.method in ("GET", "HEAD") and not in_page:
        return RedirectResponse(page, status_code=303)
    return JSONResponse({"detail": message}, status_code=status)


def _bare(address: str) -> str:
    """Host and port, without the port that http or https implies."""
    scheme, _, host = address.strip().lower().rpartition("://")
    return host.removesuffix({"http": ":80", "https": ":443"}.get(scheme, ":"))


def _opened_elsewhere(request: Request) -> bool:
    """Whether the browser names another address for the page than the one this request went to.

    Browsers leave Sec-Fetch-Site out without HTTPS. With it, they already did this comparison themselves,
    also when a proxy changed the Host header.
    """
    origin = request.headers.get("origin")
    if origin is None or request.headers.get("sec-fetch-site") == "same-origin":
        return False
    scheme = origin.partition("://")[0]
    hosts = [request.headers.get("host", ""), request.headers.get("x-forwarded-host", "").split(",")[0]]
    return _bare(origin) not in [_bare(f"{scheme}://{host}") for host in hosts if host.strip()]


def _check(request: Request) -> Optional[Response]:
    """Return the refusal, or nothing when the request may go on."""
    state, path = request.state, request.url.path
    if state.too_many:
        return _refuse(request, 429, state.too_many)
    if request.method not in _SAFE_METHODS:
        # Another website must not be able to use someone's browser to change things.
        # Scripts send neither header, so they are not affected.
        site = request.headers.get("sec-fetch-site")
        from_browser = site is not None or "origin" in request.headers
        if site in ("cross-site", "same-site"):
            return _refuse(request, 403, "This request came from another website.")
        if _opened_elsewhere(request):
            return _refuse(request, 403, "This page was opened at another address than the app received. If a proxy "
                                         "is in between, let it pass on the Host header.")
        if (from_browser or state.session) and not accounts.valid_request_token(
            state.session, request.headers.get("x-csrf-token", "")
        ):
            return _refuse(request, 403, "This page is out of date. Reload it and try again.")
    if path in _PUBLIC_PATHS or path.startswith(_INVITES):
        return None
    if state.setup_required:
        return _refuse(request, 403, "Open this app in a browser and create the admin account first.", "/setup")
    if state.accounts and not state.user:
        target = "/sign-in" if path == "/" else f"/sign-in?next={quote(path)}"
        return _refuse(request, 401, "Sign in first.", target)
    return None


_refusals: Set[Tuple[str, ...]] = set()
_refusals_since = 0.0
_MOST_REFUSALS = 30


def _log_refusal(request: Request, status: int) -> None:
    """Once a minute for the same request, and a few in all, so nobody can push the rest out of Admin > Logs."""
    global _refusals_since
    if _refusals_since < time.monotonic() - 60:
        _refusals_since = time.monotonic()
        _refusals.clear()
    path = quote(request.url.path)[:200]
    if path.startswith(_INVITES):
        path = _INVITES + "…"  # the rest lets someone in
    refusal = (logs.acting_user.get(), client_address(request), request.method, path, str(status))
    if refusal in _refusals or len(_refusals) >= _MOST_REFUSALS:
        return
    _refusals.add(refusal)
    logger.warning("Refused %s %s from %s with %d", request.method, path, client_address(request), status)
    if len(_refusals) == _MOST_REFUSALS:
        logger.warning("Many requests are refused. The next ones are left out for a minute.")


async def access_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    path = request.url.path
    refusal = None
    if not path.startswith(_PUBLIC_PREFIXES):
        await run_in_threadpool(_identify, request)
        logs.acting_user.set(request.state.user.username if request.state.user else "")
        refusal = await run_in_threadpool(_check, request)
    response = refusal or await call_next(request)
    if response.status_code in (401, 403, 429) and not path.startswith(_PUBLIC_PREFIXES):
        _log_refusal(request, response.status_code)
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


# What anyone may send without signing in is a short form
_SMALL_FORMS = ("/sign-in", "/sign-out", "/setup", _INVITES)
_SMALL = 64 * 1024


class BodyLimit:
    """Stop reading a request once it is larger than any file or form this app accepts there."""

    def __init__(self, app: ASGIApp, limit: int = MAX_UPLOAD_SIZE + 5 * 1024 * 1024) -> None:
        self.app, self.limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        small = scope["path"].startswith(_SMALL_FORMS)
        limit = _SMALL if small else self.limit
        refusal = JSONResponse({"detail": "That is too long." if small else (
            f"That file is too large. The limit is {MAX_UPLOAD_SIZE // 1024 // 1024} MB.")}, status_code=413)
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await refusal(scope, receive, send)
            return
        size, refused = 0, False

        async def limited_receive() -> Message:
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > limit:
                raise HTTPException(413)
            return message

        async def explained_send(message: Message) -> None:
            nonlocal refused
            if size <= limit:
                await send(message)
            elif not refused:
                refused = True
                await refusal(scope, receive, send)

        await self.app(scope, limited_receive, explained_send)
