"""Pydantic models for API requests/responses and internal data."""

from __future__ import annotations

from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field


# Per-source fallback duration when a spreadsheet has no end time
EVENT_DURATION_OPTIONS: List[Tuple[int, str]] = [
    (30, "30 minutes"),
    (60, "1 hour"),
    (90, "1.5 hours"),
    (120, "2 hours"),
    (150, "2.5 hours"),
    (180, "3 hours"),
    (210, "3.5 hours"),
    (240, "4 hours"),
]

SOURCE_TYPES: Dict[str, str] = {
    "excel_upload": "Excel upload",
    "csv_upload": "CSV upload",
    "pdf_upload": "PDF upload",
    "excel_url": "Excel link",
    "csv_url": "CSV link",
    "pdf_url": "PDF link",
}

SEASON_OPTIONS: List[str] = ["Spring", "Summer", "Fall", "Winter"]


def _normalize_year(year: Optional[int]) -> Optional[int]:
    if year is None:
        return None
    y = int(year)
    if 0 <= y <= 99:
        return 2000 + y
    return y


def build_calendar_name(
    kid_name: Optional[str] = None,
    sport: Optional[str] = None,
    season: Optional[str] = None,
    year: Optional[int] = None,
) -> str:
    """Build 'Billy Football Spring 26' from source fields."""
    parts: List[str] = []
    for value in (kid_name, sport, season):
        text = " ".join((value or "").split())
        if text:
            parts.append(text)
    full_year = _normalize_year(year)
    if full_year:
        parts.append(f"{full_year % 100:02d}")
    return " ".join(parts) or "Calendar"


# ---------------------------------------------------------------------------
# Column mapping
# ---------------------------------------------------------------------------

class ColumnMapping(BaseModel):
    """Maps spreadsheet columns to event fields."""
    event_name: Optional[str] = None
    date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    location: Optional[str] = None
    description: Optional[str] = None
    home_team: Optional[str] = None
    away_team: Optional[str] = None


# ---------------------------------------------------------------------------
# Source CRUD models
# ---------------------------------------------------------------------------

class SourceCreate(BaseModel):
    name: str
    source_type: str  # excel_upload, excel_url, csv_upload, csv_url, pdf_upload, pdf_url
    source_url: Optional[str] = None
    column_mapping: Dict[str, Optional[str]] = Field(default_factory=dict)
    kid_name: Optional[str] = None
    sport: Optional[str] = None
    season: Optional[str] = None
    year: Optional[int] = None
    default_duration_minutes: int = 90
    events_json: Optional[str] = None


class SourceUpdate(BaseModel):
    name: Optional[str] = None
    source_type: Optional[str] = None
    source_url: Optional[str] = None
    column_mapping: Optional[Dict[str, Optional[str]]] = None
    kid_name: Optional[str] = None
    sport: Optional[str] = None
    season: Optional[str] = None
    year: Optional[int] = None
    default_duration_minutes: Optional[int] = None
    events_json: Optional[str] = None


class Source(BaseModel):
    id: int
    name: str
    slug: str
    source_type: str
    source_url: Optional[str] = None
    upload_filename: Optional[str] = None
    column_mapping: Dict[str, Optional[str]] = Field(default_factory=dict)
    kid_name: Optional[str] = None
    sport: Optional[str] = None
    season: Optional[str] = None
    year: Optional[int] = None
    default_duration_minutes: int = 90
    events_json: Optional[str] = None
    events_edited: bool = False
    owner_id: Optional[int] = None
    owner: Optional[str] = None  # username
    access: Literal["own", "edit", "view"] = "own"  # what the person who asked may do
    shared_with: int = 0  # people, told to the owner only
    last_sync: Optional[str] = None
    status: str = "pending"
    error_message: Optional[str] = None
    created_at: str
    updated_at: str

    @property
    def feed_url(self) -> str:
        return f"/feeds/{self.slug}.ics"

    @property
    def source_type_display(self) -> str:
        """Label in API responses. Pages use SOURCE_TYPES."""
        return {
            "excel_upload": "Excel Upload",
            "excel_url": "Excel URL",
            "csv_upload": "CSV Upload",
            "csv_url": "CSV URL",
            "pdf_upload": "PDF Upload",
            "pdf_url": "PDF URL",
        }.get(self.source_type, self.source_type)


# ---------------------------------------------------------------------------
# Event data (internal, used between parser and ICS generator)
# ---------------------------------------------------------------------------

class EventData(BaseModel):
    """A single parsed calendar event."""
    event_name: str
    date: str  # ISO date string YYYY-MM-DD
    start_time: Optional[str] = None  # HH:MM
    end_time: Optional[str] = None  # HH:MM
    location: Optional[str] = None
    description: Optional[str] = None
    all_day: bool = False
