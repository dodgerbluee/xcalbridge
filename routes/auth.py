"""First-run setup, invites, sign-in and sign-out."""

from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from services import accounts, invites, sso
from services.access import COOKIE, DEVICE_COOKIE, client_address, is_https, set_attempt, set_cookie
from services.errors import UserError
from services.web import done, render

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


def _local_page(target: str) -> str:
    """Only ever send people to a page of this app."""
    if target.startswith("/") and not target.startswith(("//", "/\\")) and target.isprintable():
        return target
    return "/"


def _signed_in(request: Request, user: accounts.User, goto: str) -> Response:
    response = JSONResponse(done(goto=goto))
    if request.state.session:
        accounts.end_session(request.state.session.token_hash)
    set_cookie(request, response, user)
    return response


@router.get("/setup")
def setup_page(request: Request) -> Response:
    if request.state.accounts:
        return RedirectResponse("/", status_code=303)
    return render(request, "setup.html")


@router.post("/setup")
def create_admin(
    request: Request,
    username: str = Form(""),
    name: str = Form(""),
    password: str = Form(""),
    confirm_password: str = Form(""),
    setup_code: str = Form(""),
) -> Response:
    # Before the password is hashed, so a stranger cannot keep the server busy with this
    if request.state.accounts:
        raise accounts.AccountError("This app already has an admin. Sign in instead.")
    accounts.check_setup_code(setup_code)
    if password != confirm_password:
        raise accounts.AccountError("The two passwords don't match.", "confirm_password")
    user = accounts.create_user(name, username, "", password, first=True)
    return _signed_in(request, user, "/")


@router.get("/sign-in")
def sign_in_page(request: Request, next: str = "/") -> Response:
    if not request.state.accounts:
        return RedirectResponse("/setup" if request.state.setup_required else "/", status_code=303)
    if request.state.user:
        return RedirectResponse(_local_page(next), status_code=303)
    return render(request, "sign_in.html", next=_local_page(next), providers=sso.active_providers(),
                  sso_result=request.query_params.get("sso", ""))


@router.post("/sign-in")
def sign_in(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
) -> Response:
    user = accounts.authenticate(username, password, client_address(request), request.cookies.get(DEVICE_COOKIE, ""))
    return _signed_in(request, user, _local_page(next))


@router.post("/sign-out")
def sign_out(request: Request) -> Response:
    if request.state.session:
        accounts.end_session(request.state.session.token_hash)
        logger.info("%s signed out", request.state.user.username)
    response = JSONResponse(done(goto="/sign-in"))
    response.delete_cookie(COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# Single sign-on
# ---------------------------------------------------------------------------

@router.post("/sign-in/sso")
def start_sso(request: Request, provider: str = "", next: str = "/") -> Response:
    chosen = {one.slug: one for one in sso.active_providers()}.get(provider)
    if not chosen:
        raise UserError("That way to sign in is off. Reload the page to see the others.")
    return set_attempt(request, chosen, _local_page(next))


@router.get(sso.CALLBACK)
def finish_sso(request: Request, state: str = "", code: str = "", error: str = "", iss: str = "") -> Response:
    """Where the provider sends people back to."""
    attempt = sso.read_attempt(request.cookies.get(sso.COOKIE, ""))
    linking = bool(attempt.get("link"))
    page = "/settings/account" if linking else "/sign-in"
    user, pending = None, ""
    try:
        provider = sso.started_with(attempt)
        claims = sso.finish(provider, attempt, state, code, error, iss)
        if linking:
            session = request.state.session
            if not session or not hmac.compare_digest(session.token_hash, attempt["link"]):
                raise sso.SsoError("The person who asked to connect is not signed in any more.")
            page += "?sso=connected" if sso.link(provider, claims, request.state.user.id, session.token_hash) else "?sso=used"
        else:
            user = sso.sign_in(provider, claims, _local_page(attempt["next"]))
            page = _local_page(attempt["next"])
    except sso.SsoError as exc:
        logger.warning("Single sign-on failed: %s", exc)
        page += "?sso=failed"
    except sso.NotConnected:
        page += "?sso=unknown"
    except sso.Disabled:
        page += "?sso=disabled"
    except sso.AskAdmin:
        page += "?sso=ask"
    except sso.NameTaken as taken:
        page, pending = sso.CONNECT, taken.token
    response = RedirectResponse(page, status_code=303)
    response.delete_cookie(sso.COOKIE, path=sso.COOKIE_PATH)
    if pending:
        response.set_cookie(sso.CONNECT_COOKIE, pending, max_age=sso.COOKIE_SECONDS, path=sso.COOKIE_PATH,
                            httponly=True, samesite="lax", secure=is_https(request))
    if user:
        if request.state.session:
            accounts.end_session(request.state.session.token_hash)
        set_cookie(request, response, user)
    return response


@router.get(sso.CONNECT)
def connect_page(request: Request) -> Response:
    """For someone new from the provider whose name an account here already has."""
    waiting = sso.pending_link(request.cookies.get(sso.CONNECT_COOKIE, ""))
    if not waiting:
        return RedirectResponse("/sign-in?sso=late", status_code=303)
    return render(request, "connect.html", username=waiting.username)


@router.post(sso.CONNECT)
def connect_account(request: Request, password: str = Form("")) -> Response:
    token = request.cookies.get(sso.CONNECT_COOKIE, "")
    waiting = sso.pending_link(token)
    too_late = UserError("This took too long, or something changed. Cancel, then sign in again.")
    if not waiting:
        raise too_late
    try:
        # The same check and the same limits as signing in
        user = accounts.authenticate(waiting.username, password, client_address(request),
                                     request.cookies.get(DEVICE_COOKIE, ""), rehash=False)
    except accounts.TooManyAttempts:
        raise
    except accounts.AccountError:
        raise accounts.AccountError("That is not the password of this account.", "password") from None
    if user.id != waiting.user_id or not sso.connect_pending(token, user.id):
        raise too_late
    response = _signed_in(request, user, waiting.next_page)
    response.delete_cookie(sso.CONNECT_COOKIE, path=sso.COOKIE_PATH)
    return response


@router.post(sso.CONNECT + "/cancel")
def cancel_connecting(request: Request) -> Response:
    sso.cancel_pending(request.cookies.get(sso.CONNECT_COOKIE, ""))
    response = JSONResponse(done(goto="/sign-in"))
    response.delete_cookie(sso.CONNECT_COOKIE, path=sso.COOKIE_PATH)
    return response


# ---------------------------------------------------------------------------
# Invites
# ---------------------------------------------------------------------------

@router.get("/invite/{token}")
def invite_page(request: Request, token: str) -> Response:
    if request.state.user:
        raise HTTPException(409, f"You are signed in as {request.state.user.username}. "
                                 "Sign out, or open this link in a private window.")
    if not invites.find(token):
        raise HTTPException(404, "This invite was already used or has expired. Ask for a new one.")
    return render(request, "invite.html", token=token)


@router.post("/invite/{token}")
def accept_invite(
    request: Request,
    token: str,
    username: str = Form(""),
    name: str = Form(""),
    password: str = Form(""),
    confirm_password: str = Form(""),
) -> Response:
    if not invites.find(token):
        raise accounts.AccountError("This invite was already used or has expired. Ask for a new one.")
    if password != confirm_password:
        raise accounts.AccountError("The two passwords don't match.", "confirm_password")
    user = accounts.create_user(name, username, "", password, invite=token)
    return _signed_in(request, user, "/")
