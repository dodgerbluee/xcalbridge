"""UI routes — server-rendered HTML with HTMX."""

from __future__ import annotations

import logging
from datetime import datetime
from threading import Thread
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from config import UPLOADS_DIR
from database import (
    create_source,
    delete_source,
    get_source,
    list_sources,
    update_source,
)
from models import (
    EVENT_DURATION_OPTIONS,
    SEASON_OPTIONS,
    SourceCreate,
    SourceUpdate,
    _normalize_year,
    build_calendar_name,
)
from services.enrich import enrich_events, events_from_json
from services.parser import (
    auto_detect_columns,
    dataframe_to_events,
    download_remote_source,
    read_spreadsheet,
    read_spreadsheet_from_bytes,
)
from services.sync import delete_source_files, publish_events, slugify, sync_source

logger = logging.getLogger(__name__)

router = APIRouter()
templates = Jinja2Templates(directory="templates")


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


def _form_context(request: Request, source=None, columns=None, mapping=None, edit: bool = False):
    saved_events = []
    if source and source.events_json:
        try:
            saved_events = [e.model_dump() for e in events_from_json(source.events_json)]
        except Exception:
            saved_events = []
    return {
        "request": request,
        "source": source,
        "columns": columns or [],
        "mapping": mapping or (source.column_mapping if source else {}),
        "edit": edit,
        "duration_options": EVENT_DURATION_OPTIONS,
        "season_options": SEASON_OPTIONS,
        "current_year": datetime.now().year,
        "saved_events": saved_events,
    }


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    sources = list_sources()
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "sources": sources,
    })


# ---------------------------------------------------------------------------
# Add source form
# ---------------------------------------------------------------------------

@router.get("/sources/new", response_class=HTMLResponse)
def new_source_form(request: Request) -> HTMLResponse:
    return templates.TemplateResponse("source_form.html", _form_context(request, edit=False))


# ---------------------------------------------------------------------------
# Edit source form
# ---------------------------------------------------------------------------

@router.get("/sources/{source_id}/edit", response_class=HTMLResponse)
def edit_source_form(request: Request, source_id: int) -> HTMLResponse:
    source = get_source(source_id)
    if not source:
        raise HTTPException(404, "Source not found")

    # Try to get columns from existing file
    columns: List[str] = []
    try:
        if source.upload_filename:
            file_path = UPLOADS_DIR / source.upload_filename
            if file_path.exists():
                df = read_spreadsheet(file_path, source.source_type)
                columns = list(df.columns)
    except Exception:
        pass

    return templates.TemplateResponse(
        "source_form.html",
        _form_context(request, source=source, columns=columns, mapping=source.column_mapping, edit=True),
    )


# ---------------------------------------------------------------------------
# Create source (form POST)
# ---------------------------------------------------------------------------

@router.post("/sources/create", response_class=HTMLResponse)
async def create_source_form(
    request: Request,
    source_type: str = Form(...),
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
) -> RedirectResponse:
    name = _composed_calendar_name(kid_name, sport, season, year)
    slug = slugify(name)

    mapping = _mapping_from_form(
        col_event_name, col_date, col_start_time, col_end_time,
        col_location, col_description, col_home_team, col_away_team,
    )

    # Handle file upload
    upload_filename: Optional[str] = None
    file_bytes: Optional[bytes] = None
    if source_type in ("excel_upload", "csv_upload"):
        if not file or not file.filename:
            raise HTTPException(400, "File is required for upload source types")
        ext = ".xlsx" if source_type == "excel_upload" else ".csv"
        upload_filename = f"{slug}{ext}"
        dest = UPLOADS_DIR / upload_filename
        UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        file_bytes = await file.read()
        with open(dest, "wb") as f:
            f.write(file_bytes)

    # Auto-detect columns if the user didn't map them (skipped preview)
    if not mapping.get("date"):
        try:
            if file_bytes:
                df = read_spreadsheet_from_bytes(file_bytes, source_type)
            elif source_type in ("excel_url", "csv_url") and source_url:
                tmp = download_remote_source(source_url, source_type, slug)
                df = read_spreadsheet(tmp, source_type)
            else:
                df = None
            if df is not None:
                mapping = auto_detect_columns(list(df.columns))
                logger.info("Auto-detected columns for '%s': %s", name, mapping)
        except Exception:
            logger.warning("Auto-detect failed for '%s', saving empty mapping", name)

    edited_events = []
    if events_json and events_json.strip():
        try:
            edited_events = events_from_json(events_json)
        except Exception:
            logger.warning("Could not parse edited preview events", exc_info=True)

    data = SourceCreate(
        name=name,
        source_type=source_type,
        source_url=source_url if source_url else None,
        column_mapping=mapping,
        kid_name=_blank(kid_name),
        sport=_blank(sport),
        season=_blank(season),
        year=_resolve_year(year),
        default_duration_minutes=default_duration_minutes or 90,
        events_json=events_json if edited_events else None,
    )
    source = create_source(data, slug, upload_filename)

    if source and edited_events:
        try:
            publish_events(source, edited_events)
        except Exception:
            logger.exception("Failed to publish edited events for '%s'", name)
            Thread(target=sync_source, args=(source,), daemon=True).start()
    elif source:
        Thread(target=sync_source, args=(source,), daemon=True).start()

    return RedirectResponse(url="/", status_code=303)


# ---------------------------------------------------------------------------
# Update source (form POST)
# ---------------------------------------------------------------------------

@router.post("/sources/{source_id}/update", response_class=HTMLResponse)
async def update_source_form(
    request: Request,
    source_id: int,
    source_type: str = Form(...),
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
) -> RedirectResponse:
    existing = get_source(source_id)
    if not existing:
        raise HTTPException(404, "Source not found")

    name = _composed_calendar_name(kid_name, sport, season, year)

    mapping = _mapping_from_form(
        col_event_name, col_date, col_start_time, col_end_time,
        col_location, col_description, col_home_team, col_away_team,
    )

    upload_filename: Optional[str] = None
    if file and file.filename:
        slug = slugify(name)
        ext = ".xlsx" if source_type in ("excel_upload", "excel_url") else ".csv"
        upload_filename = f"{slug}{ext}"
        dest = UPLOADS_DIR / upload_filename
        with open(dest, "wb") as f:
            content = await file.read()
            f.write(content)

    edited_events = []
    if events_json and events_json.strip():
        try:
            edited_events = events_from_json(events_json)
        except Exception:
            logger.warning("Could not parse edited preview events", exc_info=True)

    data = SourceUpdate(
        name=name,
        source_type=source_type,
        source_url=source_url if source_url else None,
        column_mapping=mapping,
        kid_name=_blank(kid_name) or "",
        sport=_blank(sport) or "",
        season=_blank(season) or "",
        year=_resolve_year(year),
        default_duration_minutes=default_duration_minutes or 90,
        events_json=events_json if edited_events else existing.events_json,
    )
    source = update_source(source_id, data, upload_filename)

    if source and edited_events:
        try:
            publish_events(source, edited_events)
        except Exception:
            logger.exception("Failed to publish edited events for '%s'", name)
            Thread(target=sync_source, args=(source,), daemon=True).start()
    elif source:
        Thread(target=sync_source, args=(source,), daemon=True).start()

    return RedirectResponse(url="/", status_code=303)


# ---------------------------------------------------------------------------
# Delete source (HTMX)
# ---------------------------------------------------------------------------

@router.delete("/sources/{source_id}", response_class=HTMLResponse)
def delete_source_ui(request: Request, source_id: int) -> HTMLResponse:
    source = get_source(source_id)
    if source:
        delete_source_files(source)
        delete_source(source_id)
    # Return updated sources table partial
    sources = list_sources()
    return templates.TemplateResponse("partials/sources_table.html", {
        "request": request,
        "sources": sources,
    })


# ---------------------------------------------------------------------------
# Sync now (HTMX)
# ---------------------------------------------------------------------------

@router.post("/sources/{source_id}/sync", response_class=HTMLResponse)
def sync_source_ui(request: Request, source_id: int) -> HTMLResponse:
    source = get_source(source_id)
    if not source:
        raise HTTPException(404, "Source not found")

    Thread(target=sync_source, args=(source,), daemon=True).start()

    # Return updated row (will show "syncing" status)
    from database import update_source_status
    update_source_status(source_id, "syncing")
    sources = list_sources()
    return templates.TemplateResponse("partials/sources_table.html", {
        "request": request,
        "sources": sources,
    })


# ---------------------------------------------------------------------------
# Preview saved calendar events
# ---------------------------------------------------------------------------

@router.get("/sources/{source_id}/events", response_class=HTMLResponse)
def source_events(request: Request, source_id: int) -> HTMLResponse:
    source = get_source(source_id)
    if not source:
        raise HTTPException(404, "Source not found")

    events: List[Dict[str, Any]] = []
    error = None
    if source.events_json:
        try:
            parsed = events_from_json(source.events_json)
            events = [e.model_dump() for e in parsed]
            events.sort(key=lambda e: (e.get("date") or "", e.get("start_time") or ""))
        except Exception:
            logger.exception("Could not read saved events for source %s", source_id)
            error = "Could not read saved events for this calendar."

    context = {
        "request": request,
        "source": source,
        "events": events,
        "error": error,
        "inline": bool(request.headers.get("HX-Request")),
    }
    template = (
        "partials/feed_events.html"
        if request.headers.get("HX-Request")
        else "feed_events.html"
    )
    return templates.TemplateResponse(template, context)


# ---------------------------------------------------------------------------
# Preview (HTMX) — parse uploaded file or URL and show events
# ---------------------------------------------------------------------------

@router.post("/preview", response_class=HTMLResponse)
async def preview_events(
    request: Request,
    source_type: str = Form(...),
    source_url: Optional[str] = Form(None),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    default_duration_minutes: Optional[int] = Form(None),
    col_event_name: Optional[str] = Form(None),
    col_date: Optional[str] = Form(None),
    col_start_time: Optional[str] = Form(None),
    col_end_time: Optional[str] = Form(None),
    col_location: Optional[str] = Form(None),
    col_description: Optional[str] = Form(None),
    col_home_team: Optional[str] = Form(None),
    col_away_team: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> HTMLResponse:
    try:
        columns: List[str] = []
        events: List[Dict[str, Any]] = []
        mapping: Dict[str, Optional[str]] = {}

        if source_type in ("excel_upload", "csv_upload") and file and file.filename:
            data = await file.read()
            df = read_spreadsheet_from_bytes(data, source_type, file.filename)
        elif source_type in ("excel_url", "csv_url") and source_url:
            file_path = download_remote_source(source_url, source_type, "_preview")
            df = read_spreadsheet(file_path, source_type)
            # Clean up preview file
            file_path.unlink(missing_ok=True)
        else:
            return templates.TemplateResponse("partials/preview_table.html", {
                "request": request,
                "events": [],
                "columns": [],
                "mapping": {},
                "error": "Please provide a file or URL",
            })

        columns = list(df.columns)
        mapping = _mapping_from_form(
            col_event_name, col_date, col_start_time, col_end_time,
            col_location, col_description, col_home_team, col_away_team,
        )
        if not mapping.get("date"):
            mapping = auto_detect_columns(columns)

        parsed = dataframe_to_events(df, mapping)
        duration = default_duration_minutes or 90
        parsed = enrich_events(
            parsed,
            kid_name=_blank(kid_name),
            sport=_blank(sport),
            duration_minutes=duration,
        )
        events = [e.model_dump() for e in parsed]

        return templates.TemplateResponse("partials/preview_table.html", {
            "request": request,
            "events": events,
            "columns": columns,
            "mapping": mapping,
            "error": None,
        })

    except Exception as exc:
        logger.exception("Preview failed")
        return templates.TemplateResponse("partials/preview_table.html", {
            "request": request,
            "events": [],
            "columns": [],
            "mapping": {},
            "error": str(exc),
        })
