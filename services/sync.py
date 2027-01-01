"""Sync engine — orchestrates download → parse → ICS generation."""

from __future__ import annotations

import logging
import re
import threading
import unicodedata
from datetime import datetime, timezone
from typing import List

from config import FEEDS_DIR, UPLOADS_DIR
from models import Source
from services.errors import UserError
from services.logs import shown
from services.reader import TOO_SLOW

logger = logging.getLogger(__name__)

# One calendar at a time, whether a person or the schedule started it.
_busy = threading.Lock()
_stopping = threading.Event()
# Docker gives the app 10 seconds before it stops it by force
_FINISH_SECONDS = 8


def allow_syncs() -> None:
    _stopping.clear()


def finish_syncs() -> None:
    """Let the calendar that is being synced finish, and begin no other. Those are synced after the next start."""
    _stopping.set()
    if _busy.acquire(timeout=_FINISH_SECONDS):
        _busy.release()
    else:
        logger.warning("Stopped in the middle of a sync. That calendar keeps the feed it had.")


def publish_events(source: Source, events: list) -> None:
    """Write an ICS feed from events a person edited, and keep those edits."""
    from database import update_source_events, update_source_status
    from services.enrich import events_to_json
    from services.ics_generator import generate_ics

    if not events:
        raise UserError("There are no events to save.")

    generate_ics(
        events,
        source.id,
        source.name,
        source.slug,
        duration_minutes=source.default_duration_minutes,
    )
    update_source_events(source.id, events_to_json(events), edited=True)
    now = datetime.now(timezone.utc).isoformat()
    update_source_status(source.id, "synced", last_sync=now)


def slugify(name: str) -> str:
    """Convert a source name into a URL-safe slug."""
    # Normalize unicode
    s = unicodedata.normalize("NFKD", name)
    s = s.encode("ascii", "ignore").decode("ascii")
    # Lowercase, replace non-alphanum with underscores
    s = re.sub(r"[^\w\s-]", "", s).strip().lower()
    s = re.sub(r"[\s-]+", "_", s)
    return s or "calendar"


def start_sync(source: Source) -> None:
    """Sync in the background."""
    from database import update_source_status

    update_source_status(source.id, "syncing")
    threading.Thread(target=sync_source, args=(source,), daemon=True).start()


def sync_source(source: Source) -> None:
    """Read the schedule, build its events and write the feed."""
    from database import get_source

    with _busy:
        # It may have been changed or deleted while this waited its turn.
        current = get_source(source.id)
        if current and not _stopping.is_set():
            _sync(current)


def _read_schedule(source: Source):
    from services.parser import read_remote_source, read_spreadsheet

    if source.source_type.endswith("_url"):
        if not source.source_url:
            raise UserError("This calendar has no link. Edit it and add one.")
        return read_remote_source(source.source_url, source.source_type, wait=True)
    if not source.upload_filename:
        raise UserError("This calendar has no file. Edit it and choose one.")
    file_path = UPLOADS_DIR / source.upload_filename
    if not file_path.exists():
        raise UserError("The uploaded file is missing. Edit this calendar and choose it again.")
    return read_spreadsheet(file_path, source.source_type, wait=True)


def _sync(source: Source) -> None:
    from database import (
        get_source,
        update_column_mapping,
        update_source_events,
        update_source_status,
    )
    from services.enrich import enrich_events, events_to_json
    from services.ics_generator import generate_ics
    from services.parser import auto_detect_columns, dataframe_to_events

    update_source_status(source.id, "syncing")
    try:
        df = _read_schedule(source)
        if df.empty:
            raise UserError("The schedule is empty or could not be read.")

        # Fall back to auto-detection if the stored mapping is empty/missing
        mapping = source.column_mapping or {}
        if not mapping.get("date"):
            mapping = auto_detect_columns(list(df.columns))
            # Persist the detected mapping so future syncs use it
            update_column_mapping(source.id, mapping)

        events = dataframe_to_events(df, mapping)
        if not events:
            raise UserError("No events were found. Check the column mapping.")

        events = enrich_events(
            events,
            kid_name=source.kid_name,
            sport=source.sport,
            duration_minutes=source.default_duration_minutes or 90,
        )
        if not get_source(source.id):
            return  # deleted meanwhile, so do not bring its feed back
        generate_ics(
            events,
            source.id,
            source.name,
            source.slug,
            duration_minutes=source.default_duration_minutes,
        )
        update_source_events(source.id, events_to_json(events))
        update_source_status(source.id, "synced", last_sync=datetime.now(timezone.utc).isoformat())
        logger.info("Synced calendar %d", source.id)

    except UserError as exc:
        logger.warning("Could not sync calendar %d: %s", source.id, exc, extra=shown(f"Could not sync calendar {source.id}"))
        update_source_status(source.id, "error", error_message=str(exc))
    except Exception:
        logger.exception("Could not sync calendar %d", source.id)
        update_source_status(source.id, "error",
                             error_message="Something went wrong. The details are in the server log.")


def keeps_edits(source: Source) -> bool:
    """An uploaded file never changes, so events edited by hand stay as they are."""
    return source.events_edited and source.source_type.endswith("_upload")


def rewrite_feeds() -> None:
    """Write every feed again from its saved events, e.g. after a time zone change."""
    from database import list_sources
    from services.enrich import events_from_json
    from services.ics_generator import generate_ics

    with _busy:
        for source in list_sources():
            try:
                events = events_from_json(source.events_json or "[]")
                if events:
                    generate_ics(events, source.id, source.name, source.slug,
                                 duration_minutes=source.default_duration_minutes)
            except Exception:
                logger.exception("Could not rewrite the feed of calendar %d", source.id)


def sync_all_sources() -> None:
    """Sync every calendar. Called by the scheduler."""
    from database import list_sources

    sources: List[Source] = []
    slow: List[Source] = []
    for source in list_sources():
        if not keeps_edits(source):
            (slow if source.error_message == TOO_SLOW else sources).append(source)
    # A file that took too long goes last, and only one of them each time. An uploaded one never changes.
    slow = [source for source in slow if source.source_type.endswith("_url")]
    sources += sorted(slow, key=lambda source: source.updated_at)[:1]
    logger.info("Starting scheduled sync")
    for source in sources:
        if _stopping.is_set():
            return
        sync_source(source)
    logger.info("Scheduled sync complete")


def delete_source_files(source: Source) -> None:
    """Remove feed and upload files for a deleted source."""
    from services.sources import delete_upload

    (FEEDS_DIR / f"{source.slug}.ics").unlink(missing_ok=True)
    delete_upload(source)
