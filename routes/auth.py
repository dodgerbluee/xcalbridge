"""First-run setup, sign-in and sign-out."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from services import accounts
from services.access import COOKIE, client_address, set_cookie
from services.web import done, render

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
    set_cookie(request, response, accounts.start_session(user))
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
) -> Response:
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
    return render(request, "sign_in.html", next=_local_page(next))


@router.post("/sign-in")
def sign_in(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
) -> Response:
    user = accounts.authenticate(username, password, client_address(request))
    return _signed_in(request, user, _local_page(next))


@router.post("/sign-out")
def sign_out(request: Request) -> Response:
    if request.state.session:
        accounts.end_session(request.state.session.token_hash)
    response = JSONResponse(done(goto="/sign-in"))
    response.delete_cookie(COOKIE, path="/")
    return response
