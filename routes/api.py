"""REST API routes for source CRUD and sync."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from database import (
    create_source,
    delete_source,
    get_setting,
    unique_slug,
    update_source,
    update_source_events,
)
from models import Source, SourceCreate, SourceUpdate, _normalize_year, build_calendar_name
from services import calendars
from services.access import require_admin
from services.errors import UserError
from services.parser import is_upload, is_url, read_remote_source, read_spreadsheet_from_bytes
from services.sources import check_source, read_upload, save_upload
from services.sync import delete_source_files, slugify, start_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


# ---------------------------------------------------------------------------
# List sources
# ---------------------------------------------------------------------------

def _shown(source: Source) -> Dict[str, Any]:
    answer = source.model_dump(exclude={"owner_id"})
    if source.access == "view":
        # The link may carry a private key, and an error may quote it. Seeing the events needs neither.
        answer.update(source_url=None, upload_filename=None, column_mapping={})
        if source.error_message:
            answer["error_message"] = "The last sync failed."
    return {**answer, "feed_url": source.feed_url, "source_type_display": source.source_type_display}


@router.get("/sources")
def api_list_sources(request: Request) -> List[Dict[str, Any]]:
    """Your own calendars and those shared with you."""
    return [_shown(source) for source in calendars.visible(request)]


# ---------------------------------------------------------------------------
# Create source
# ---------------------------------------------------------------------------

@router.post("/sources")
def api_create_source(
    request: Request,
    name: Optional[str] = Form(None),
    source_type: str = Form(...),
    source_url: Optional[str] = Form(None),
    column_mapping: str = Form("{}"),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    season: Optional[str] = Form(None),
    year: Optional[int] = Form(None),
    default_duration_minutes: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Dict[str, Any]:
    composed = build_calendar_name(kid_name, sport, season, year)
    name = composed if composed != "Calendar" else (name or "Calendar")
    source_url = check_source(source_type, source_url)
    slug = unique_slug(slugify(name), calendars.known_slugs(request))

    # Handle file upload
    upload_filename: Optional[str] = None
    if is_upload(source_type):
        if not file or not file.filename:
            raise HTTPException(400, "File is required for upload source types")
        upload_filename = save_upload(read_upload(file), source_type, slug)

    # Parse column mapping JSON
    try:
        mapping = json.loads(column_mapping) if column_mapping else {}
    except json.JSONDecodeError:
        mapping = {}

    data = SourceCreate(
        name=name,
        source_type=source_type,
        source_url=source_url if source_url else None,
        column_mapping=mapping,
        kid_name=kid_name.strip() if kid_name and kid_name.strip() else None,
        sport=sport.strip() if sport and sport.strip() else None,
        season=season.strip() if season and season.strip() else None,
        year=_normalize_year(year) or None,
        default_duration_minutes=default_duration_minutes or int(get_setting("default_event_duration_minutes") or 90),
    )

    source = create_source(data, slug, upload_filename, owner_id=calendars.owner_id(request))

    # Trigger initial sync in background
    start_sync(source)

    return _shown(calendars.find(request, source.id))


# ---------------------------------------------------------------------------
# Update source
# ---------------------------------------------------------------------------

@router.put("/sources/{source_id}")
def api_update_source(
    request: Request,
    source_id: int,
    name: Optional[str] = Form(None),
    source_type: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    column_mapping: Optional[str] = Form(None),
    kid_name: Optional[str] = Form(None),
    sport: Optional[str] = Form(None),
    season: Optional[str] = Form(None),
    year: Optional[int] = Form(None),
    default_duration_minutes: Optional[int] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Dict[str, Any]:
    existing = calendars.find(request, source_id, "edit")

    # Handle file upload if provided
    upload_filename: Optional[str] = None
    effective_type = source_type or existing.source_type
    if source_type or source_url:
        source_url = check_source(effective_type, source_url or existing.source_url)
    if file and file.filename:
        upload_filename = save_upload(read_upload(file), effective_type, existing.slug, existing)

    # Parse column mapping
    mapping: Optional[Dict[str, Optional[str]]] = None
    if column_mapping:
        try:
            mapping = json.loads(column_mapping)
        except json.JSONDecodeError:
            mapping = None

    composed = build_calendar_name(
        kid_name if kid_name is not None else existing.kid_name,
        sport if sport is not None else existing.sport,
        season if season is not None else existing.season,
        year if year is not None else existing.year,
    )
    if composed != "Calendar":
        name = composed

    data = SourceUpdate(
        name=name,
        source_type=source_type,
        source_url=source_url,
        column_mapping=mapping,
        kid_name=kid_name,
        sport=sport,
        season=season,
        year=_normalize_year(year) if year is not None else None,
        default_duration_minutes=default_duration_minutes,
    )

    source = update_source(source_id, data, upload_filename)
    if upload_filename and existing.events_json:
        # The next sync reads the new file, even if the old events were edited
        update_source_events(source_id, existing.events_json)
    if not source:
        raise HTTPException(500, "Failed to update source")

    return _shown(calendars.find(request, source.id))


# ---------------------------------------------------------------------------
# Delete source
# ---------------------------------------------------------------------------

@router.delete("/sources/{source_id}")
def api_delete_source(request: Request, source_id: int) -> Dict[str, str]:
    source = calendars.find(request, source_id, "own")

    delete_source_files(source)
    delete_source(source_id)
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# Force sync
# ---------------------------------------------------------------------------

@router.post("/sources/{source_id}/sync")
def api_sync_source(request: Request, source_id: int) -> Dict[str, str]:
    source = calendars.find(request, source_id, "edit")

    start_sync(source)
    return {"status": "sync_started"}


# ---------------------------------------------------------------------------
# Test Ollama connection
# ---------------------------------------------------------------------------

@router.post("/test-ollama", dependencies=[Depends(require_admin)])
async def api_test_ollama(body: Dict[str, Any]) -> Dict[str, Any]:
    from services.ai import test_ollama_connection
    url = str(body.get("url") or "")
    return await test_ollama_connection(url)


# ---------------------------------------------------------------------------
# AI column mapping suggestion
# ---------------------------------------------------------------------------

@router.post("/ai-suggest")
async def api_ai_suggest(
    source_type: str = Form(...),
    source_url: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
) -> Dict[str, Any]:
    """Send spreadsheet columns + sample rows to Ollama for mapping suggestion."""
    from services.ai import suggest_column_mapping

    try:
        # Parse the spreadsheet to get columns and sample data
        if is_upload(source_type) and file and file.filename:
            data = await run_in_threadpool(read_upload, file)
            df = await run_in_threadpool(read_spreadsheet_from_bytes, data, source_type)
        elif is_url(source_type) and source_url:
            df = await run_in_threadpool(read_remote_source, source_url, source_type)
        else:
            return {"error": "Choose a file or enter a link first.", "mapping": {}}

        columns = list(df.columns)
        # Get first 3 rows as sample data
        sample_rows = []
        for _, row in df.head(3).iterrows():
            sample_rows.append(
                {col: str(val) if not (isinstance(val, float) and val != val) else ""
                 for col, val in row.items()}
            )

        mapping = await suggest_column_mapping(columns, sample_rows)
        return {"mapping": mapping, "columns": columns, "error": None}

    except UserError as exc:
        return {"error": str(exc), "mapping": {}}
    except Exception:
        logger.exception("AI suggest failed")
        return {"error": "Something went wrong. The details are in the server log.", "mapping": {}}
