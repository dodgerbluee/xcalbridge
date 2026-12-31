"""UI routes — the calendar list, its dialogs and each calendar's page."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from starlette.concurrency import run_in_threadpool

from config import UPLOADS_DIR
from database import (
    create_source,
    delete_source,
    get_setting,
    unique_slug,
    update_source,
)
from models import (
    EVENT_DURATION_OPTIONS,
    SEASON_OPTIONS,
    EventData,
    Source,
    SourceCreate,
    SourceUpdate,
    _normalize_year,
    build_calendar_name,
)
from routes.preferences import with_current
from services import avatars, calendars
from services.enrich import enrich_events, events_from_json
from services.errors import UserError
from services.parser import (
    auto_detect_columns,
    dataframe_to_events,
    is_pdf,
    is_upload,
    is_url,
    read_remote_source,
    read_spreadsheet,
    read_spreadsheet_from_bytes,
)
from services.sources import check_source, read_upload, save_upload
from services.sync import delete_source_files, publish_events, slugify, start_sync
from services.transfer import check_events
from services.web import done, render

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


def _blank(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _resolve_year(year: Optional[int]) -> int:
    normalized = _normalize_year(year)
    return normalized if normalized else datetime.now().year


def _composed_calendar_name(
    kid_name: Optional[str],
    sport: Optional[str],
    season: Optional[str],
    year: Optional[int],
) -> str:
    return build_calendar_name(
        _blank(kid_name),
        _blank(sport),
        _blank(season),
        _resolve_year(year),
    )


def _mapping_from_form(
    col_event_name: Optional[str],
    col_date: Optional[str],
    col_start_time: Optional[str],
    col_end_time: Optional[str],
    col_location: Optional[str],
    col_description: Optional[str],
    col_home_team: Optional[str],
    col_away_team: Optional[str],
) -> Dict[str, Optional[str]]:
    return {
        "event_name": _blank(col_event_name),
        "date": _blank(col_date),
        "start_time": _blank(col_start_time),
        "end_time": _blank(col_end_time),
        "location": _blank(col_location),
        "description": _blank(col_description),
        "home_team": _blank(col_home_team),
        "away_team": _blank(col_away_team),
    }


def _saved_events(source: Source) -> List[Dict[str, Any]]:
    try:
        events = [e.model_dump() for e in events_from_json(source.events_json or "[]")]
    except ValueError:
        logger.warning("Could not read the saved events of calendar %d", source.id, exc_info=True)
        return []
    return sorted(events, key=lambda e: (e["date"], e["start_time"] or ""))


def _edited_events(events_json: Optional[str], duration_minutes: int) -> List[EventData]:
    """Events the person changed by hand in the preview. Empty when they changed none."""
    if not events_json or not events_json.strip():
        return []
    try:
        events = events_from_json(events_json)
        check_events(events, duration_minutes)
    except ValueError:
        raise UserError("One of the events has a date or time that can't be read.") from None
    if not events:
        raise UserError("Keep at least one event.")
    return events


def _columns(source: Source) -> List[str]:
    """Columns to offer in the edit dialog, always including the ones in use."""
    columns: List[str] = []
    # Reading a scanned PDF takes seconds, so those wait for Preview
    if source.upload_filename and not is_pdf(source.source_type):
        try:
            columns = list(read_spreadsheet(UPLOADS_DIR / source.upload_filename, source.source_type).columns)
        except Exception:
            logger.info("Could not read the columns of calendar %d", source.id, exc_info=True)
    return list(dict.fromkeys([*columns, *filter(None, source.column_mapping.values())]))


def _form(request: Request, source: Optional[Source] = None) -> HTMLResponse:
    duration = source.default_duration_minutes if source else int(get_setting("default_event_duration_minutes") or 90)
    return render(
        request, "dialogs/calendar.html",
        source=source,
        columns=_columns(source) if source else [],
        mapping=source.column_mapping if source else {},
        duration=duration,
        duration_options=with_current(EVENT_DURATION_OPTIONS, duration, "minutes"),
        season_options=SEASON_OPTIONS,
        current_year=datetime.now().year,
        events=_saved_events(source) if source else [],
        ai_on=bool(get_setting("ollama_url")),
    )


def _home(request: Request, dialog: str = "") -> HTMLResponse:
    counts = {}
    sources = calendars.visible(request)
    for source in sources:
        counts[source.id] = len(_saved_events(source))
    return render(request, "dashboard.html", sources=sources, counts=counts, dialog=dialog)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@router.get("/")
def dashboard(request: Request) -> Response:
    return _home(request)


@router.get("/sources/new")
def new_source(request: Request) -> Response:
    return _home(request, dialog="/sources/new/form")


@router.get("/sources/new/form")
def new_source_form(request: Request) -> Response:
    return _form(request)


@router.get("/sources/{source_id}/edit")
def edit_source(request: Request, source_id: int) -> Response:
    calendars.find(request, source_id, "edit")
    return _home(request, dialog=f"/sources/{source_id}/form")


@router.get("/sources/{source_id}/form")
def edit_source_form(request: Request, source_id: int) -> Response:
    return _form(request, calendars.find(request, source_id, "edit"))


@router.get("/sources/{source_id}/events")
def source_events(request: Request, source_id: int) -> Response:
    source = calendars.find(request, source_id)
    return render(request, "calendar.html", source=source, events=_saved_events(source))


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------

def _check_required(kid_name: Optional[str], sport: Optional[str], season: Optional[str]) -> None:
    for value, field, message in (
        (kid_name, "kid_name", "Enter a name."),
        (sport, "sport", "Enter a sport."),
        (season, "season", "Choose a season."),
    ):
        if not _blank(value):
            raise UserError(message, field)


@router.post("/sources/create")
def create_source_form(
    request: Request,
    source_type: str = Form(""),
    source_url: Optional[str] = Form(None),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    season: Optional[str] = Form(None),
    year: Optional[int] = Form(None),
    default_duration_minutes: int = Form(90),
    events_json: Optional[str] = Form(None),
    col_event_name: Optional[str] = Form(None),
    col_date: Optional[str] = Form(None),
    col_start_time: Optional[str] = Form(None),
    col_end_time: Optional[str] = Form(None),
    col_location: Optional[str] = Form(None),
    col_description: Optional[str] = Form(None),
    col_home_team: Optional[str] = Form(None),
    col_away_team: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Dict[str, str]:
    _check_required(kid_name, sport, season)
    source_url = check_source(source_type, source_url)
    edited = _edited_events(events_json, default_duration_minutes or 90)
    name = _composed_calendar_name(kid_name, sport, season, year)
    slug = unique_slug(slugify(name), calendars.known_slugs(request))
    mapping = _mapping_from_form(
        col_event_name, col_date, col_start_time, col_end_time,
        col_location, col_description, col_home_team, col_away_team,
    )

    upload_filename: Optional[str] = None
    if is_upload(source_type):
        if not file or not file.filename:
            raise UserError("Choose a file.", "file")
        upload_filename = save_upload(read_upload(file), source_type, slug)

    source = create_source(SourceCreate(
        name=name,
        source_type=source_type,
        source_url=source_url,
        column_mapping=mapping,
        kid_name=_blank(kid_name),
        sport=_blank(sport),
        season=_blank(season),
        year=_resolve_year(year),
        default_duration_minutes=default_duration_minutes or 90,
    ), slug, upload_filename, owner_id=calendars.owner_id(request))

    if edited:
        publish_events(source, edited)
    else:
        start_sync(source)
    return done(f"{name} was added")


@router.post("/sources/{source_id}/update")
def update_source_form(
    request: Request,
    source_id: int,
    source_type: str = Form(""),
    source_url: Optional[str] = Form(None),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    season: Optional[str] = Form(None),
    year: Optional[int] = Form(None),
    default_duration_minutes: int = Form(90),
    events_json: Optional[str] = Form(None),
    col_event_name: Optional[str] = Form(None),
    col_date: Optional[str] = Form(None),
    col_start_time: Optional[str] = Form(None),
    col_end_time: Optional[str] = Form(None),
    col_location: Optional[str] = Form(None),
    col_description: Optional[str] = Form(None),
    col_home_team: Optional[str] = Form(None),
    col_away_team: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Dict[str, str]:
    existing = calendars.find(request, source_id, "edit")
    _check_required(kid_name, sport, season)
    source_url = check_source(source_type, source_url)
    edited = _edited_events(events_json, default_duration_minutes or 90)
    mapping = _mapping_from_form(
        col_event_name, col_date, col_start_time, col_end_time,
        col_location, col_description, col_home_team, col_away_team,
    )

    upload_filename: Optional[str] = None
    if is_upload(source_type):
        if file and file.filename:
            upload_filename = save_upload(read_upload(file), source_type, existing.slug, existing)
        elif source_type != existing.source_type or not existing.upload_filename:
            raise UserError("Choose a file.", "file")

    source = update_source(source_id, SourceUpdate(
        name=_composed_calendar_name(kid_name, sport, season, year),
        source_type=source_type,
        source_url=source_url,
        column_mapping=mapping,
        kid_name=_blank(kid_name) or "",
        sport=_blank(sport) or "",
        season=_blank(season) or "",
        year=_resolve_year(year),
        default_duration_minutes=default_duration_minutes or 90,
    ), upload_filename)
    if not source:
        raise HTTPException(404, "That calendar no longer exists.")

    if edited:
        publish_events(source, edited)
    else:
        start_sync(source)
    return done("Calendar saved")


@router.delete("/sources/{source_id}")
def delete_source_ui(request: Request, source_id: int) -> Dict[str, str]:
    source = calendars.find(request, source_id, "own")
    delete_source_files(source)
    delete_source(source_id)
    return done(f"{source.name} was deleted", goto="/")


@router.post("/sources/{source_id}/sync")
def sync_source_ui(request: Request, source_id: int) -> Dict[str, str]:
    start_sync(calendars.find(request, source_id, "edit"))
    return done()


# ---------------------------------------------------------------------------
# Sharing
# ---------------------------------------------------------------------------

def _to_share(request: Request, source_id: int) -> Source:
    if not request.state.user:
        raise HTTPException(403, "Create an admin account first.")
    return calendars.find(request, source_id, "own")


@router.get("/sources/{source_id}/share")
def share_form(request: Request, source_id: int) -> Response:
    source = _to_share(request, source_id)
    return render(request, "dialogs/share.html", source=source, people=calendars.people(source))


@router.post("/sources/{source_id}/share")
async def share_calendar(request: Request, source_id: int) -> Dict[str, str]:
    form = await request.form()
    changes: Dict[int, str] = {}
    for name, value in form.items():
        kind, _, person = name.partition("-")
        if kind == "person" and person.isdecimal() and len(person) < 16 and value in ("view", "edit", "remove"):
            changes[int(person)] = str(value)

    def save() -> None:
        calendars.share(_to_share(request, source_id), request.state.user, str(form.get("username") or ""),
                        form.get("access") == "edit", changes)

    await run_in_threadpool(save)
    return done("Sharing saved")


@router.delete("/sources/{source_id}/share")
def leave_calendar(request: Request, source_id: int) -> Dict[str, str]:
    """Take a calendar that someone shared off your own list."""
    source = calendars.find(request, source_id)
    if source.access == "own":
        raise UserError("This calendar is yours. You can delete it instead.")
    calendars.leave(source, request.state.user)
    return done(f"{source.name} was removed from your list", goto="/")


# ---------------------------------------------------------------------------
# Preview: read the chosen file or link and show its events
# ---------------------------------------------------------------------------

@router.post("/preview")
def preview_events(
    request: Request,
    source_type: str = Form(""),
    source_url: Optional[str] = Form(None),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    default_duration_minutes: int = Form(90),
    source_id: Optional[int] = Form(None),
    col_event_name: Optional[str] = Form(None),
    col_date: Optional[str] = Form(None),
    col_start_time: Optional[str] = Form(None),
    col_end_time: Optional[str] = Form(None),
    col_location: Optional[str] = Form(None),
    col_description: Optional[str] = Form(None),
    col_home_team: Optional[str] = Form(None),
    col_away_team: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Response:
    error, events, columns, mapping = None, [], [], {}
    try:
        if is_upload(source_type) and file and file.filename:
            df = read_spreadsheet_from_bytes(read_upload(file), source_type)
        elif is_url(source_type) and _blank(source_url):
            df = read_remote_source(source_url or "", source_type)
        elif is_upload(source_type) and source_id:
            saved = calendars.find(request, source_id, "edit")
            if saved.source_type != source_type or not saved.upload_filename:
                raise UserError("Choose a file first.")
            df = read_spreadsheet(UPLOADS_DIR / saved.upload_filename, source_type)
        else:
            raise UserError("Choose a file or enter a link first.")

        columns = list(df.columns)
        mapping = _mapping_from_form(
            col_event_name, col_date, col_start_time, col_end_time,
            col_location, col_description, col_home_team, col_away_team,
        )
        if mapping["date"] not in columns:
            mapping = auto_detect_columns(columns)
        parsed = enrich_events(
            dataframe_to_events(df, mapping),
            kid_name=_blank(kid_name),
            sport=_blank(sport),
            duration_minutes=default_duration_minutes or 90,
        )
        events = [event.model_dump() for event in parsed]
        if not events:
            error = "No events were found. Check which column holds the date."
    except UserError as exc:
        error = str(exc)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Preview failed")
        error = "That schedule could not be read. The details are in the server log."
    return render(request, "partials/preview.html", events=events, columns=columns, mapping=mapping, error=error)


@router.get("/avatar/{user_id}")
def avatar(request: Request, user_id: int) -> Response:
    """Your own picture. Admins see everyone's."""
    me = request.state.user
    picture = avatars.load(user_id) if me and (me.is_admin or me.id == user_id) else None
    if not picture:
        raise HTTPException(404, "There is no picture.")
    return Response(picture, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
