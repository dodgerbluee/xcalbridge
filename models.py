"""Pydantic models for API requests/responses and internal data."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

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
        text = (value or "").strip()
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
        return {
            "excel_upload": "Excel Upload",
            "excel_url": "Excel URL",
            "csv_upload": "CSV Upload",
            "csv_url": "CSV URL",
            "pdf_upload": "PDF Upload",
            "pdf_url": "PDF URL",
        }.get(self.source_type, self.source_type)

    @property
    def status_badge(self) -> str:
        return {
            "pending": "secondary",
            "syncing": "warning",
            "synced": "success",
            "error": "danger",
        }.get(self.status, "secondary")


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


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class AppSettings(BaseModel):
    """Application settings (persisted as key-value pairs in DB)."""
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"
    sync_interval_hours: int = 3
    default_event_duration_minutes: int = 90
    timezone: str = "America/Chicago"
