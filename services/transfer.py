"""Export every calendar to one file, and read such a file back."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field, ValidationError, field_validator

from config import MAX_ROWS
from database import create_source, get_source_by_slug, list_sources, unique_slug
from models import SOURCE_TYPES, ColumnMapping, EventData, Source, SourceCreate
from services.enrich import events_to_json
from services.errors import UserError
from services.parser import is_url
from services.sources import check_source
from services.sync import publish_events, start_sync

_FIELDS = {"name", "slug", "source_type", "source_url", "kid_name", "sport", "season", "year",
           "default_duration_minutes", "column_mapping", "last_sync"}
_MAX_CALENDARS = 500


def export() -> Dict[str, Any]:
    calendars: List[Dict[str, Any]] = []
    for source in list_sources():
        calendars.append({
            **source.model_dump(include=_FIELDS),
            "feed_url": source.feed_url,
            "events": json.loads(source.events_json or "[]"),
        })
    return {"calendars": calendars}


def check_event_times(events: List[EventData]) -> None:
    for event in events:
        datetime.strptime(event.date, "%Y-%m-%d")
        for time in filter(None, (event.start_time, event.end_time)):
            datetime.strptime(time, "%H:%M")


class _Calendar(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    slug: str = Field(pattern=r"^[a-z0-9_]{1,200}$")
    source_type: str
    source_url: Optional[str] = Field(None, max_length=4000)
    kid_name: Optional[str] = Field(None, max_length=200)
    sport: Optional[str] = Field(None, max_length=200)
    season: Optional[str] = Field(None, max_length=200)
    year: Optional[int] = Field(None, ge=0, le=9999)
    default_duration_minutes: int = Field(90, ge=1, le=1440)
    column_mapping: ColumnMapping = Field(default_factory=ColumnMapping)
    events: List[EventData] = Field(default_factory=list, max_length=MAX_ROWS)

    @field_validator("name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        return re.sub(r"\s+", " ", value).strip()

    @field_validator("source_type")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in SOURCE_TYPES:
            raise ValueError("unknown source type")
        return value

    @field_validator("events")
    @classmethod
    def _dates(cls, value: List[EventData]) -> List[EventData]:
        check_event_times(value)
        return value


class _Export(BaseModel):
    calendars: List[_Calendar] = Field(max_length=_MAX_CALENDARS)


def _read(data: bytes) -> List[_Calendar]:
    try:
        return _Export.model_validate_json(data).calendars
    except ValidationError as exc:
        where = exc.errors()[0]["loc"]
        if len(where) > 1 and where[0] == "calendars" and isinstance(where[1], int):
            part = ".".join(str(step) for step in where[2:]) or "entry"
            raise UserError(f"Calendar {where[1] + 1} in that file has a problem with its {part}. "
                            "Nothing was imported.", "file") from None
        raise UserError("That is not a file exported from this app. Nothing was imported.", "file") from None


def import_calendars(data: bytes) -> Tuple[int, int, int]:
    """Add the calendars that are not here yet. Returns how many were added, skipped and given a new address."""
    calendars = _read(data)
    for calendar in calendars:
        calendar.source_url = check_source(calendar.source_type, calendar.source_url)
    added = moved = 0
    for calendar in calendars:
        # The feed address says which calendar it is. What is here already is never changed.
        if get_source_by_slug(calendar.slug):
            continue
        slug = unique_slug(calendar.slug)
        source = create_source(SourceCreate(
            name=calendar.name, source_type=calendar.source_type, source_url=calendar.source_url,
            column_mapping=calendar.column_mapping.model_dump(exclude_unset=True), kid_name=calendar.kid_name, sport=calendar.sport,
            season=calendar.season, year=calendar.year, default_duration_minutes=calendar.default_duration_minutes,
            events_json=events_to_json(calendar.events),
        ), slug)
        _publish(source, calendar.events)
        added += 1
        moved += slug != calendar.slug
    return added, len(calendars) - added, moved


def _publish(source: Source, events: List[EventData]) -> None:
    if events:
        publish_events(source, events)
    if is_url(source.source_type):
        start_sync(source)
