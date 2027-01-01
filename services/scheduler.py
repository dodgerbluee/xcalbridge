"""Background scheduler for periodic source syncing."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from database import get_setting

logger = logging.getLogger(__name__)

_scheduler: Optional[BackgroundScheduler] = None


def _get_sync_interval() -> int:
    """Read sync interval from DB settings, fall back to config default."""
    try:
        val = get_setting("sync_interval_hours")
        return int(val) if val else 3
    except Exception:
        from config import SYNC_INTERVAL_HOURS
        return SYNC_INTERVAL_HOURS


def _first_run(hours: int) -> datetime:
    """When the next sync is due, counting from the last one rather than from this start."""
    from database import list_sources

    now = datetime.now(timezone.utc)
    due = now + timedelta(hours=hours)
    for source in list_sources():
        if source.source_type.endswith("_url") and source.last_sync:
            due = min(due, datetime.fromisoformat(source.last_sync) + timedelta(hours=hours))
    return max(due, now + timedelta(minutes=1))


def start_scheduler() -> None:
    """Start the background sync scheduler."""
    global _scheduler

    from services.sync import allow_syncs, sync_all_sources

    allow_syncs()
    interval = _get_sync_interval()
    _scheduler = BackgroundScheduler(timezone=timezone.utc)
    _scheduler.add_job(
        sync_all_sources,
        trigger=IntervalTrigger(hours=interval),
        id="sync_all",
        name="Sync all calendar sources",
        replace_existing=True,
        next_run_time=_first_run(interval),
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    logger.info("Scheduler started — syncing every %d hour(s)", interval)


def reschedule_sync(hours: int) -> None:
    """Update the sync interval on a running scheduler."""
    global _scheduler
    if not _scheduler or not _scheduler.running:
        logger.warning("Scheduler not running, cannot reschedule")
        return


    _scheduler.reschedule_job(
        "sync_all",
        trigger=IntervalTrigger(hours=hours),
    )
    logger.info("Rescheduled sync job to every %d hour(s)", hours)


def stop_scheduler() -> None:
    """Start no more syncs, and wait for the one that runs."""
    global _scheduler

    from services.sync import finish_syncs

    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")
        _scheduler = None
    finish_syncs()
