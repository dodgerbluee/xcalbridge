"""Admin: the people who can sign in, and what the server has been doing."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from services import accounts, logs
from services.access import require_admin_account
from services.web import done, render

router = APIRouter(prefix="/admin", include_in_schema=False, dependencies=[Depends(require_admin_account)])

TABS = [("users", "Users"), ("logs", "Logs")]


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
    return render(request, "dialogs/user.html", person=_person(user_id))


@router.get("/logs/entries")
def log_entries(show: str = "all") -> Dict[str, Any]:
    return {"entries": logs.recent(show)}


@router.get("/{tab}")
def admin_page(request: Request, tab: str) -> Response:
    if tab not in dict(TABS):
        return RedirectResponse("/admin/users", status_code=303)
    people = accounts.list_users() if tab == "users" else []
    return render(request, f"admin/{tab}.html", tabs=TABS, tab=tab, people=people)


@router.post("/users")
def add_user(
    username: str = Form(""),
    name: str = Form(""),
    email: str = Form(""),
    password: str = Form(""),
    is_admin: bool = Form(False),
) -> Dict[str, str]:
    person = accounts.create_user(name, username, email, password, is_admin)
    return done(f"{person.name} can now sign in")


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
) -> Dict[str, str]:
    _person(user_id)
    accounts.update_user(
        user_id, name, username, email, password, is_admin, disabled,
        keep_session=request.state.session.token_hash,
    )
    return done("User saved")


@router.delete("/users/{user_id}")
def delete_user(user_id: int) -> Dict[str, str]:
    person = _person(user_id)
    accounts.delete_user(user_id)
    return done(f"{person.name} was deleted")
