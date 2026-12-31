"""Turn parsed spreadsheet rows into calendar-ready events.

Adds kid/sport prefixes, Field XX in the title, street addresses, and a
fallback end time when the sheet has none.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import List, Optional

from models import EventData
from services.venues import resolve_locations

logger = logging.getLogger(__name__)

_FIELD_LABEL = re.compile(
    r"\b(?:fields?|flds?)\s*#?\s*([A-Z]?\d+[A-Z]?)\b",
    re.IGNORECASE,
)
_DIMENSION = re.compile(r"^\d+\s*[x×]\s*\d+$", re.IGNORECASE)
_PHASE = re.compile(
    r"^phase\s*(?:one|two|three|1|2|3|i{1,3})$",
    re.IGNORECASE,
)
# Short pitch/field codes like 5A, 12, A3 — not full venue names
_FIELD_CODE = re.compile(r"^[A-Z]\d{1,3}[A-Z]?$|^\d{1,3}[A-Z]$|^\d{1,2}$", re.IGNORECASE)

# What a location says about the field rather than the place
FIELD_PART = re.compile(f"(?:{_DIMENSION.pattern}|{_FIELD_CODE.pattern})", re.IGNORECASE)


def extract_field(location: Optional[str]) -> Optional[str]:
    """Pull a field/pitch identifier out of a location string, if present."""
    if not location:
        return None

    labeled = _FIELD_LABEL.search(location)
    if labeled:
        return labeled.group(1).upper()

    parts = [p.strip() for p in re.split(r"\s*[-–—|/]\s*", location) if p.strip()]
    for part in reversed(parts):
        if _DIMENSION.match(part) or _PHASE.match(part):
            continue
        if _FIELD_CODE.match(part):
            if part.isdigit() and not (1 <= int(part) <= 40):
                continue
            return part.upper()
    return None


def format_event_title(
    kid_name: Optional[str],
    sport: Optional[str],
    field: Optional[str],
    event_name: str,
) -> str:
    """Build 'KidName Sport Field XX vs Opponent'."""
    parts: List[str] = []
    kid = (kid_name or "").strip()
    sp = (sport or "").strip()
    if kid:
        parts.append(kid)
    if sp:
        parts.append(sp)
    fld = (field or "").strip()
    if fld:
        if not re.match(r"^field\b", fld, re.IGNORECASE):
            fld = f"Field {fld}"
        parts.append(fld)
    base = (event_name or "").strip()
    if base:
        parts.append(base)
    return " ".join(parts) if parts else "Event"


def apply_default_end(start_time: str, duration_minutes: int) -> str:
    """Return HH:MM end time; wraps past midnight."""
    hours, minutes = (int(p) for p in start_time.split(":")[:2])
    start = datetime(2000, 1, 1, hours, minutes)
    end = start + timedelta(minutes=max(1, duration_minutes))
    return end.strftime("%H:%M")


def enrich_events(
    events: List[EventData],
    kid_name: Optional[str] = None,
    sport: Optional[str] = None,
    duration_minutes: Optional[int] = None,
) -> List[EventData]:
    """Prefix titles, extract Field XX, resolve addresses, fill missing end times."""
    unique_locs = [e.location for e in events if e.location]
    resolved_map = resolve_locations(unique_locs) if unique_locs else {}

    enriched: List[EventData] = []
    for ev in events:
        field = extract_field(ev.location)
        title = format_event_title(kid_name, sport, field, ev.event_name)

        location = ev.location
        description = ev.description
        if location:
            resolved = resolved_map.get(location, location)
            if resolved != location:
                extra = location
                description = f"{description}\n{extra}".strip() if description else extra
                location = resolved

        end_time = ev.end_time
        if not end_time and ev.start_time and duration_minutes:
            end_time = apply_default_end(ev.start_time, duration_minutes)

        enriched.append(EventData(
            event_name=title,
            date=ev.date,
            start_time=ev.start_time,
            end_time=end_time,
            location=location,
            description=description,
            all_day=ev.start_time is None,
        ))
    return enriched


def events_from_json(raw: str) -> List[EventData]:
    """Deserialize edited preview rows into EventData."""
    data = json.loads(raw)
    events: List[EventData] = []
    if not isinstance(data, list):
        return events
    for item in data:
        if not isinstance(item, dict):
            continue
        date = str(item.get("date") or "").strip()
        if not date:
            continue
        start = str(item.get("start_time") or "").strip() or None
        end = str(item.get("end_time") or "").strip() or None
        loc = str(item.get("location") or "").strip() or None
        desc = str(item.get("description") or "").strip() or None
        name = str(item.get("event_name") or "").strip() or "Event"
        events.append(EventData(
            event_name=name,
            date=date,
            start_time=start,
            end_time=end,
            location=loc,
            description=desc,
            all_day=start is None,
        ))
    return events


def events_to_json(events: List[EventData]) -> str:
    return json.dumps([e.model_dump() for e in events])
