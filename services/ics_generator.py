"""ICS calendar file generation."""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional
from zoneinfo import ZoneInfo

from ics import Calendar, Event
from ics.grammar.parse import ContentLine

from config import FEEDS_DIR
from models import EventData


def _get_default_duration() -> timedelta:
    """Read default event duration from DB settings."""
    try:
        from database import get_setting
        val = get_setting("default_event_duration_minutes")
        minutes = int(val) if val else 90
    except Exception:
        minutes = 90
    return timedelta(minutes=minutes)


def _get_timezone() -> ZoneInfo:
    """Read timezone from DB settings."""
    try:
        from database import get_setting
        tz_name = get_setting("timezone")
        if tz_name:
            return ZoneInfo(tz_name)
    except Exception:
        pass
    return ZoneInfo("America/Chicago")


def _make_uid(source_id: int, event: EventData) -> str:
    """Generate a deterministic UID for an event.

    Based on source + event content so UIDs stay stable across re-syncs,
    preventing duplicate events in subscribing calendar apps.
    """
    raw = f"{source_id}:{event.event_name}:{event.date}:{event.start_time or ''}"
    h = hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"{h}@xcalbridge"


def _escape(text: str) -> str:
    """Keep a name on one line, so it cannot add lines of its own to the feed."""
    return " ".join(text.split()).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")


def build_ics(
    events: List[EventData],
    source_id: int,
    calendar_name: str,
    duration_minutes: Optional[int] = None,
) -> str:
    """Return the text of a feed. Raises ValueError or OverflowError for a date no calendar can hold."""
    cal = Calendar()
    # X-WR-CALNAME is non-standard but widely supported
    # for setting a display name on the calendar.
    cal.extra.append(ContentLine(name="X-WR-CALNAME", value=_escape(calendar_name)))

    tz = _get_timezone()
    cal.extra.append(ContentLine(name="X-WR-TIMEZONE", value=str(tz)))

    for ev_data in events:
        e = Event()
        e.uid = _make_uid(source_id, ev_data)
        e.name = ev_data.event_name

        if ev_data.all_day or not ev_data.start_time:
            # All-day event
            dt = datetime.strptime(ev_data.date, "%Y-%m-%d")
            e.begin = dt
            e.make_all_day()
        else:
            # Timed event — attach timezone so calendars don't assume UTC
            start_str = f"{ev_data.date} {ev_data.start_time}"
            naive = datetime.strptime(start_str, "%Y-%m-%d %H:%M")
            e.begin = naive.replace(tzinfo=tz)

            if ev_data.end_time:
                end_str = f"{ev_data.date} {ev_data.end_time}"
                naive_end = datetime.strptime(end_str, "%Y-%m-%d %H:%M")
                # Overnight: end clock time is earlier than start
                if naive_end <= naive:
                    naive_end += timedelta(days=1)
                e.end = naive_end.replace(tzinfo=tz)
            else:
                minutes = duration_minutes if duration_minutes else None
                fallback = timedelta(minutes=minutes) if minutes else _get_default_duration()
                e.end = e.begin + fallback

        if ev_data.location:
            e.location = ev_data.location
        if ev_data.description:
            e.description = ev_data.description

        cal.events.add(e)

    return cal.serialize()


def generate_ics(
    events: List[EventData],
    source_id: int,
    calendar_name: str,
    slug: str,
    duration_minutes: Optional[int] = None,
) -> Path:
    """Generate an ICS file from a list of events and write it to disk.

    Returns the path to the written .ics file.
    """
    text = build_ics(events, source_id, calendar_name, duration_minutes)

    # Replace the feed in one step, so nobody downloads half a calendar
    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    feed_path = FEEDS_DIR / f"{slug}.ics"
    handle, partial = tempfile.mkstemp(dir=FEEDS_DIR, suffix=".tmp")
    try:
        with open(handle, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(partial, 0o644)
        os.replace(partial, feed_path)
    except BaseException:
        os.unlink(partial)
        raise

    return feed_path
