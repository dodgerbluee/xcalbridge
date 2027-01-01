"""Admin: the people who can sign in, how they do it, and what the server has been doing."""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from services import accounts, invites, logs, sso
from services.access import is_https, require_admin_account
from services.errors import UserError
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
    return render(request, "dialogs/user.html", person=_person(user_id), owns=accounts.owns_calendars(user_id),
                  connections=sso.connections(user_id) if user_id != request.state.user.id else [])


@router.get("/users/{user_id}/delete")
def delete_user_dialog(request: Request, user_id: int) -> Response:
    """For someone who still has calendars. Says that they do, but not which or how many."""
    others = [person for person in accounts.list_users() if person.id != user_id and not person.disabled]
    return render(request, "dialogs/delete_user.html", person=_person(user_id), others=others)


@router.get("/invites/new")
def new_invite_dialog(request: Request) -> Response:
    return render(request, "dialogs/invite.html", days=invites.DAYS)


def _app_url(request: Request) -> str:
    """Where people open this app. Until that is saved with the first provider, where the admin opened it."""
    return sso.app_url() or f"{'https' if is_https(request) else 'http'}://{request.headers.get('host', '')}"


def _provider(provider_id: int) -> sso.Provider:
    provider = sso.get_provider(provider_id)
    if not provider:
        raise HTTPException(404, "That provider was removed. Reload the page.")
    return provider


@router.get("/sign-in/address")
def app_url_dialog(request: Request) -> Response:
    return render(request, "dialogs/app_url.html", app_url=_app_url(request))


@router.get("/sign-in/providers/new")
def new_provider_dialog(request: Request) -> Response:
    return render(request, "dialogs/provider.html", provider=None, app_url=_app_url(request), callback=sso.CALLBACK,
                  scopes=sso.NEW_SCOPES)


@router.get("/sign-in/providers/{provider_id}/edit")
def edit_provider_dialog(request: Request, provider_id: int) -> Response:
    provider = _provider(provider_id)
    return render(request, "dialogs/provider.html", provider=provider, app_url=provider.app_url, callback=sso.CALLBACK,
                  scopes=provider.scopes)


@router.get("/sign-in/providers/{provider_id}/remove")
def remove_provider_dialog(request: Request, provider_id: int) -> Response:
    provider = _provider(provider_id)
    connected, stranded = sso.removal(provider_id)
    return render(request, "dialogs/remove_provider.html", provider=provider, connected=connected, stranded=stranded)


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
        context = {"providers": sso.list_providers(), "days": invites.DAYS, "app_url": _app_url(request),
                   "callback": sso.CALLBACK, "unreadable": sso.UNREADABLE}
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


@router.delete("/users/{user_id}/sso/{provider_id}")
def disconnect_sso(request: Request, user_id: int, provider_id: int) -> Dict[str, str]:
    """Like disabling someone, this takes access away, so it needs no password."""
    person, provider = _person(user_id), _provider(provider_id)
    if user_id == request.state.user.id:
        raise UserError("Disconnect your own under Settings, Account. That asks for your password.")
    sso.disconnect(user_id, provider_id, by_admin=True)
    logger.info("%s was disconnected from %s, who is signed out", provider.name, person.username)
    return done(f"{provider.name} is disconnected for {person.username}")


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

@router.post("/sign-in/address")
def save_app_url(request: Request, app_url: str = Form(""), current_password: str = Form("")) -> Dict[str, str]:
    url = sso.check_app_url(app_url)
    if url != sso.app_url():
        # Providers send people there with what signs them in
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
        sso.save_app_url(url)
        logger.info("The address of this app for single sign-on is now %s", url)
    return done("Address saved")


@router.post("/sign-in/providers")
@router.post("/sign-in/providers/{provider_id:int}")
def save_provider(
    request: Request,
    provider_id: int = 0,
    name: str = Form(""),
    app_url: str = Form(""),
    issuer: str = Form(""),
    client_id: str = Form(""),
    client_secret: str = Form(""),
    scopes: str = Form(""),
    enabled: bool = Form(False),
    auto_join: bool = Form(False),
    current_password: str = Form(""),
) -> Dict[str, str]:
    saved = _provider(provider_id) if provider_id else None
    # The dialog shows the address that is saved with the first provider. After that it is a setting of its own
    provider = sso.check(saved, sso.app_url() or app_url or _app_url(request), name, issuer, client_id, client_secret,
                         scopes, enabled, auto_join)
    # Whoever controls a provider can sign in as any admin connected to it
    if client_secret or sso.gives_access(saved, provider):
        accounts.confirm_admin(request.state.user, current_password, request.state.session)
    sso.save(provider, request.state.user)
    logger.info("The single sign-on provider %s was %s", provider.name, "changed" if saved else "added")
    return done("Provider saved")


def _result(found: sso.Tested) -> Dict[str, Any]:
    return {"works": found.works, "reason": found.reason}


@router.post("/sign-in/providers/try")
def try_provider(
    request: Request,
    provider_id: int = Form(0),
    app_url: str = Form(""),
    issuer: str = Form(""),
    client_id: str = Form(""),
    client_secret: str = Form(""),
) -> Dict[str, Any]:
    """Test what was entered, without saving it."""
    saved = _provider(provider_id) if provider_id else None
    try:
        return _result(sso.test(sso.check_trial(
            saved, sso.app_url() or app_url or _app_url(request), issuer, client_id, client_secret)))
    except sso.SsoError as exc:
        return _result(sso.Tested(False, str(exc)))


@router.post("/sign-in/providers/{provider_id}/test")
def test_provider(provider_id: int) -> Dict[str, Any]:
    provider = _provider(provider_id)
    return _result(sso.test(provider) if provider.client_secret else sso.Tested(False, sso.UNREADABLE))


@router.post("/sign-in/providers/{provider_id}/remove")
def remove_provider(request: Request, provider_id: int) -> Dict[str, str]:
    provider = _provider(provider_id)
    connected = sso.remove(provider_id, request.state.user)
    logger.info("The single sign-on provider %s was removed, and %d connection%s with it",
                provider.name, connected, "" if connected == 1 else "s")
    return done(f"{provider.name} was removed")
