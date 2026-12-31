"""Admin: the people who can sign in, how they do it, and what the server has been doing."""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from services import accounts, invites, logs, sso
from services.access import is_https, require_admin_account
from services.web import done, render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", include_in_schema=False, dependencies=[Depends(require_admin_account)])

TABS = [("users", "Users"), ("sign-in", "Sign-in"), ("logs", "Logs")]


def _person(user_id: int) -> accounts.User:
    person = accounts.get_user(user_id)
    if not person:
        raise HTTPException(404, "That user no longer exists.")
    return person


@router.get("")
def admin_home() -> Response:
    return RedirectResponse("/admin/users", status_code=303)


@router.get("/users/new")
def new_user_dialog(request: Request) -> Response:
    return render(request, "dialogs/user.html", person=None)


@router.get("/users/{user_id}/edit")
def edit_user_dialog(request: Request, user_id: int) -> Response:
    return render(request, "dialogs/user.html", person=_person(user_id), owns=accounts.owns_calendars(user_id))


@router.get("/users/{user_id}/delete")
def delete_user_dialog(request: Request, user_id: int) -> Response:
    """For someone who still has calendars. Says that they do, but not which or how many."""
    others = [person for person in accounts.list_users() if person.id != user_id and not person.disabled]
    return render(request, "dialogs/delete_user.html", person=_person(user_id), others=others)


@router.get("/invites/new")
def new_invite_dialog(request: Request) -> Response:
    return render(request, "dialogs/invite.html", days=invites.DAYS)


@router.get("/sign-in/sso")
def sso_dialog(request: Request) -> Response:
    here = f"{'https' if is_https(request) else 'http'}://{request.headers.get('host', '')}"
    return render(request, "dialogs/provider.html", provider=sso.get_provider(), here=here, callback=sso.CALLBACK)


@router.get("/logs/entries")
def log_entries(show: str = "all") -> Dict[str, Any]:
    return {"entries": logs.recent(show)}


@router.get("/{tab}")
def admin_page(request: Request, tab: str) -> Response:
    if tab not in dict(TABS):
        return RedirectResponse("/admin/users", status_code=303)
    context: Dict[str, Any] = {}
    if tab == "users":
        context = {"people": accounts.list_users(), "invites": invites.list_open()}
    if tab == "sign-in":
        context = {"provider": sso.get_provider(), "days": invites.DAYS,
                   "sso_only": [person for person in accounts.list_users() if not person.has_password]}
    return render(request, f"admin/{tab.replace('-', '_')}.html", tabs=TABS, tab=tab, **context)


@router.post("/users")
def add_user(
    request: Request,
    username: str = Form(""),
    name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    is_admin: bool = Form(False),
    current_password: str = Form(""),
) -> Dict[str, str]:
    if is_admin:
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
    person = accounts.create_user(name, username, email, password, is_admin)
    return done(f"{person.username} can now sign in")


@router.post("/users/{user_id}")
def edit_user(
    request: Request,
    user_id: int,
    username: str = Form(""),
    name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    is_admin: bool = Form(False),
    disabled: bool = Form(False),
    current_password: str = Form(""),
) -> Dict[str, str]:
    person = _person(user_id)
    confirm = bool(password) or (is_admin and not person.is_admin)
    if confirm:
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
    accounts.update_user(
        user_id, name, username, email, password, is_admin, disabled,
        keep_session=request.state.session.token_hash, confirmed=confirm,
    )
    return done("User saved")


@router.delete("/users/{user_id}")
def delete_user(user_id: int) -> Dict[str, str]:
    person = _person(user_id)
    accounts.delete_user(user_id)
    return done(f"{person.username} was deleted")


@router.post("/users/{user_id}/delete")
def delete_user_with_calendars(
    request: Request,
    user_id: int,
    new_owner: int = Form(0),
    current_password: str = Form(""),
) -> Dict[str, str]:
    person = _person(user_id)
    if not new_owner:
        raise accounts.AccountError("Choose who gets the calendars.", "new_owner")
    # It may show the admin calendars that were private, so a stolen session must not be enough
    accounts.confirm_admin(request.state.user, current_password, request.state.session)
    accounts.delete_user(user_id, new_owner)
    return done(f"{person.username} was deleted")


@router.delete("/users/{user_id}/sso")
def disconnect_sso(user_id: int) -> Dict[str, str]:
    person = _person(user_id)
    accounts.disconnect_sso(user_id)
    return done(f"Single sign-on disconnected from {person.username}")


@router.post("/invites")
def add_invite(
    request: Request,
    note: str = Form(""),
    is_admin: bool = Form(False),
    current_password: str = Form(""),
) -> Dict[str, Any]:
    if is_admin:
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
    token = invites.create(note, is_admin, request.state.user.id)
    return {**done(), "link": {"path": f"/invite/{token}", "title": "Invite link",
                               "text": f"Send this to the person you invite. It works once, for {invites.DAYS} days, "
                                       "and is not shown again."}}


@router.delete("/invites/{invite_id}")
def revoke_invite(invite_id: int) -> Dict[str, str]:
    invites.revoke(invite_id)
    return done("Invite revoked")


# ---------------------------------------------------------------------------
# Single sign-on
# ---------------------------------------------------------------------------

def _entered(
    name: str = Form(""),
    app_url: str = Form(""),
    issuer: str = Form(""),
    client_id: str = Form(""),
    client_secret: str = Form(""),
    enabled: bool = Form(False),
    auto_join: bool = Form(False),
) -> sso.Provider:
    return sso.check(name, app_url, issuer, client_id, client_secret, enabled, auto_join)


@router.post("/sign-in/sso")
def save_sso(
    request: Request,
    provider: sso.Provider = Depends(_entered),
    client_secret: str = Form(""),
    current_password: str = Form(""),
) -> Dict[str, str]:
    # Whoever controls the provider can sign in as any connected admin
    if client_secret or sso.gives_access(provider):
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
    sso.save(provider)
    logger.info("Single sign-on settings changed")
    return done("Single sign-on saved")


@router.post("/sign-in/sso/try")
def try_entered_sso(provider: sso.Provider = Depends(_entered)) -> Dict[str, str]:
    sso.test(provider)
    return done(f"{provider.name} answered, and accepted the client ID and secret")


@router.post("/sign-in/sso/test")
def test_saved_sso() -> Dict[str, str]:
    provider = sso.get_provider()
    if not provider:
        raise HTTPException(404, "Single sign-on is not set up.")
    if not provider.client_secret:
        raise sso.SsoError("The saved secret cannot be read any more. Edit the provider and enter it again.")
    sso.test(provider)
    return done(f"{provider.name} answered, and accepted the client ID and secret")


@router.delete("/sign-in/sso")
def remove_sso() -> Dict[str, str]:
    sso.remove()
    logger.info("Single sign-on removed")
    return done("Single sign-on removed")
