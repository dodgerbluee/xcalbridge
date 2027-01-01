"""Settings: calendars, integrations, appearance and your account."""

from __future__ import annotations

import logging
from datetime import date
from typing import Dict, List, Tuple
from zoneinfo import available_timezones

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from database import get_all_settings, update_settings
from models import EVENT_DURATION_OPTIONS
from services import accounts, ai, avatars, calendars, sso, transfer, venues
from services.errors import UserError
from services.access import COOKIE, require_admin, set_attempt, set_device_cookie
from services.scheduler import reschedule_sync
from services.sources import read_upload
from services.sync import rewrite_feeds
from services.web import done, render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", include_in_schema=False)

_INTERVALS = [(1, "Every hour"), (3, "Every 3 hours"), (6, "Every 6 hours"),
              (12, "Every 12 hours"), (24, "Every day"), (168, "Every week")]
_COMMON_ZONES = [
    "America/New_York", "America/Chicago", "America/Denver", "America/Phoenix",
    "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu", "America/Toronto",
    "Europe/London", "Europe/Berlin", "Asia/Tokyo", "Australia/Sydney", "UTC",
]


def with_current(options: List[Tuple[int, str]], current: int, unit: str) -> List[Tuple[int, str]]:
    """Keep a saved value on the list, even one this app no longer suggests."""
    if current in dict(options):
        return options
    return sorted([*options, (current, f"{current} {unit}")])


def _tabs(request: Request) -> List[Tuple[str, str]]:
    tabs = [("calendars", "Calendars")]
    if not request.state.accounts or request.state.user.is_admin:
        tabs.append(("integrations", "Integrations"))
    return tabs + [("appearance", "Appearance"), ("account", "Account"), ("data", "Your data")]


@router.get("")
def settings_home() -> Response:
    return RedirectResponse("/settings/calendars", status_code=303)


@router.get("/export")
def export_calendars(request: Request) -> Response:
    return JSONResponse(transfer.export(calendars.owned(request)), headers={
        "Content-Disposition": f'attachment; filename="xcalbridge-{date.today().isoformat()}.json"',
    })


@router.get("/import")
def import_dialog(request: Request) -> Response:
    return render(request, "dialogs/import.html")


@router.post("/import")
def import_calendars(request: Request, file: UploadFile = File(...)) -> Dict[str, str]:
    added, skipped, moved = transfer.import_calendars(
        read_upload(file), calendars.owner_id(request), calendars.known_slugs(request))
    parts = [f"{added} calendar{'' if added == 1 else 's'} added"]
    if skipped:
        parts.append(f"{skipped} already here")
    if moved:
        parts.append(f"{moved} got a new feed address, because the old one is in use")
    return done(". ".join(parts))


@router.get("/{tab}")
def settings_page(request: Request, tab: str) -> Response:
    tabs = _tabs(request)
    if tab not in dict(tabs):
        return RedirectResponse("/settings/calendars", status_code=303)
    settings = get_all_settings()
    return render(
        request, f"settings/{tab}.html", tabs=tabs, tab=tab, settings=settings,
        intervals=with_current(_INTERVALS, int(settings["sync_interval_hours"]), "hours"),
        durations=with_current(
            EVENT_DURATION_OPTIONS, int(settings["default_event_duration_minutes"]), "minutes"),
        common_zones=_COMMON_ZONES, zones=sorted(available_timezones()),
        ollama_error=ai.last_error, places=venues.known_places(), session=request.state.session, provider=sso.get_provider(),
        sso_result=request.query_params.get("sso", ""),
    )


# ---------------------------------------------------------------------------
# Calendars and integrations
# ---------------------------------------------------------------------------

def _number(value: str, low: int, high: int) -> str:
    if not value.isdigit() or not low <= int(value) <= high:
        raise HTTPException(400, f"Enter a number from {low} to {high}.")
    return str(int(value))


def _zone(value: str) -> str:
    if value not in available_timezones():
        raise HTTPException(400, "Choose a time zone from the list.")
    return value


_ANYONE = {
    "timezone": _zone,
    "sync_interval_hours": lambda value: _number(value, 1, 8760),
    "default_event_duration_minutes": lambda value: _number(value, 15, 1440),
}
_ADMINS = {
    "allow_private_links": lambda value: _number(value, 0, 1),
    "address_lookup": lambda value: _number(value, 0, 1),
}


@router.post("/option/{key}")
def save_option(request: Request, tasks: BackgroundTasks, key: str, value: str = Form("")) -> Dict[str, str]:
    if key in _ADMINS:
        require_admin(request)
    check = _ADMINS.get(key) or _ANYONE.get(key)
    if not check:
        raise HTTPException(404, "There is no such setting.")
    update_settings({key: check(value)})
    logger.info("Setting changed: %s=%s", key, value)
    if key == "timezone":
        tasks.add_task(rewrite_feeds)
    if key == "sync_interval_hours":
        reschedule_sync(int(value))
    return done("Saved")


@router.get("/places/edit", dependencies=[Depends(require_admin)])
def places_dialog(request: Request) -> Response:
    return render(request, "dialogs/places.html", places=venues.known_places())


@router.post("/places", dependencies=[Depends(require_admin)])
def save_places(places: str = Form("")) -> Dict[str, str]:
    count = venues.save_places(places)
    logger.info("Known places changed: %d", count)
    return done("Known places saved. Calendars use them from their next sync")


@router.get("/ollama/edit", dependencies=[Depends(require_admin)])
def ollama_dialog(request: Request) -> Response:
    return render(request, "dialogs/ollama.html", settings=get_all_settings())


@router.post("/ollama", dependencies=[Depends(require_admin)])
def save_ollama(ollama_url: str = Form(""), ollama_model: str = Form("")) -> Dict[str, str]:
    url, model = ollama_url.strip().rstrip("/"), ollama_model.strip()
    if not url.startswith(("http://", "https://")):
        raise UserError("Enter an address that starts with http:// or https://.", "ollama_url")
    if not model:
        raise UserError("Enter the name of a model.", "ollama_model")
    update_settings({"ollama_url": url, "ollama_model": model})
    ai.last_error = ""
    logger.info("Ollama settings changed")
    return done("Ollama saved")


@router.delete("/ollama", dependencies=[Depends(require_admin)])
def remove_ollama() -> Dict[str, str]:
    update_settings({"ollama_url": ""})
    ai.last_error = ""
    logger.info("Ollama removed")
    return done("Ollama removed")


# ---------------------------------------------------------------------------
# Your account
# ---------------------------------------------------------------------------

def _me(request: Request) -> accounts.User:
    if not request.state.user:
        raise HTTPException(403, "Create an admin account first.")
    return request.state.user


@router.get("/account/{form}")
def account_dialog(request: Request, form: str) -> Response:
    me = _me(request)
    if form not in ("profile", "password", "avatar", "sso", "delete"):
        raise HTTPException(404, "There is no such page.")
    if form in ("password", "sso", "delete") and not me.has_password:
        raise UserError(accounts.NO_PASSWORD)
    return render(request, f"dialogs/{form}.html", provider=sso.get_provider())


@router.post("/account/profile")
def save_profile(
    request: Request,
    name: str = Form(""),
    username: str = Form(""),
    email: str = Form(""),
    current_password: str = Form(""),
) -> Dict[str, str]:
    accounts.update_profile(_me(request), name, username, email, current_password,
                            request.state.session)
    return done("Profile saved")


@router.post("/account/password")
def save_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> Response:
    if new_password != confirm_password:
        raise accounts.AccountError("The two passwords don't match.", "confirm_password")
    accounts.change_password(_me(request), current_password, new_password, request.state.session)
    response = JSONResponse(done("Password changed. Your other devices are signed out"))
    set_device_cookie(request, response, _me(request))
    return response


@router.post("/account/delete")
def delete_account(request: Request, current_password: str = Form("")) -> Response:
    accounts.delete_own_account(_me(request), current_password, request.state.session)
    response = JSONResponse(done(goto="/sign-in"))
    response.delete_cookie(COOKIE, path="/")
    return response


@router.post("/account/avatar")
def save_avatar(request: Request, picture: UploadFile = File(...)) -> Dict[str, str]:
    avatars.save(_me(request).id, picture.file)
    return done("Picture saved")


@router.delete("/account/avatar")
def remove_avatar(request: Request) -> Dict[str, str]:
    avatars.remove(_me(request).id)
    return done("Picture removed")


@router.post("/account/sso")
def connect_sso(request: Request, current_password: str = Form("")) -> Response:
    """Send the person to the provider. The account is connected when they come back."""
    me, provider = _me(request), sso.active_provider()
    if not provider:
        raise UserError("Single sign-on is off.")
    if me.connected:
        raise UserError("This account is already connected.")
    accounts.confirm_password(me, current_password, request.state.session)
    return set_attempt(request, provider, link_session=request.state.session.token_hash)


@router.delete("/account/sso")
def disconnect_sso(request: Request) -> Dict[str, str]:
    accounts.disconnect_sso(_me(request).id)
    return done("Single sign-on disconnected")
