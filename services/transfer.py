"""Export someone's own calendars to one file, and read such a file back.

The file does not say who had a calendar or who it was shared with. Whoever imports it becomes the owner.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field, ValidationError, field_validator

from config import MAX_ROWS
from database import create_source, delete_source, list_sources, unique_slug
from models import SOURCE_TYPES, ColumnMapping, EventData, Source, SourceCreate
from services.enrich import events_to_json
from services.errors import UserError
from services.ics_generator import build_ics
from services.parser import is_url
from services.sources import check_source
from services.sync import delete_source_files, publish_events, start_sync

_FIELDS = {"name", "slug", "source_type", "source_url", "kid_name", "sport", "season", "year",
           "default_duration_minutes", "column_mapping", "last_sync"}
_MAX_CALENDARS = 500


def export(sources: List[Source]) -> Dict[str, Any]:
    calendars: List[Dict[str, Any]] = []
    for source in sources:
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


def check_events(events: List[EventData], duration_minutes: Optional[int] = None) -> None:
    """Raise ValueError unless these events can be published."""
    check_event_times(events)
    try:
        build_ics(events, 0, "", duration_minutes)
    except OverflowError as exc:  # such as the day after 9999-12-31
        raise ValueError(str(exc)) from exc


def import_calendars(data: bytes, owner_id: Optional[int], known: Optional[Set[str]]) -> Tuple[int, int, int]:
    """Add the calendars that this person does not have yet, as theirs. Returns how many were added, skipped and given a new address."""
    calendars = _read(data)
    for calendar in calendars:
        calendar.source_url = check_source(calendar.source_type, calendar.source_url)
        try:
            check_events(calendar.events, calendar.default_duration_minutes)
        except ValueError:
            raise UserError(f"Calendar {calendar.name} in that file has an event with a date that can't be used. "
                            "Nothing was imported.", "file") from None
    created: List[Source] = []
    try:
        moved = _add(calendars, created, owner_id, known)
    except BaseException:
        # Such as a full disk. Half an import would be hard to tell from a whole one.
        for source in created:
            delete_source_files(source)
            delete_source(source.id)
        raise
    for source in created:
        if is_url(source.source_type):
            start_sync(source)
    return len(created), len(calendars) - len(created), moved


def _add(calendars: List[_Calendar], created: List[Source], owner_id: Optional[int], known: Optional[Set[str]]) -> int:
    moved = 0
    here = {source.slug for source in list_sources()} if known is None else set(known)
    for calendar in calendars:
        # The feed address says which calendar it is. What is here already is never changed.
        # If it is one this person cannot see, theirs gets another address.
        if calendar.slug in here:
            continue
        slug = unique_slug(calendar.slug, known)
        here.add(calendar.slug)
        source = create_source(SourceCreate(
            name=calendar.name, source_type=calendar.source_type, source_url=calendar.source_url,
            column_mapping=calendar.column_mapping.model_dump(exclude_unset=True), kid_name=calendar.kid_name, sport=calendar.sport,
            season=calendar.season, year=calendar.year, default_duration_minutes=calendar.default_duration_minutes,
            events_json=events_to_json(calendar.events),
        ), slug, owner_id=owner_id)
        created.append(source)
        if calendar.events:
            publish_events(source, calendar.events)
        moved += slug != calendar.slug
    return moved
