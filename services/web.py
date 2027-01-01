"""Rendering pages and dialogs."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from config import SOURCE_URL, VERSION
from database import get_setting
from models import SOURCE_TYPES
from services import accounts
from services.access import is_admin


def _static_version() -> str:
    """Changes with any file, so browsers never mix an old script with a new page."""
    digest = hashlib.sha256()
    for path in sorted(Path("static").rglob("*")):
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def _when(value: Optional[str]) -> str:
    """A stored UTC time, in the time zone from Settings."""
    if not value:
        return "never"
    try:
        zone = ZoneInfo(get_setting("timezone") or "UTC")
    except Exception:
        zone = ZoneInfo("UTC")
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(zone)
    return f"{moment.day} {moment:%b %Y, %H:%M}"


STATIC_VERSION = _static_version()
templates = Jinja2Templates(directory="templates")
templates.env.globals.update(
    version=VERSION,
    source_url=SOURCE_URL,
    static_version=STATIC_VERSION,
    source_types=SOURCE_TYPES,
    min_password=accounts.MIN_PASSWORD,
)
templates.env.filters["when"] = _when


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    state = request.state
    return templates.TemplateResponse(request, name, {
        "user": state.user,
        "accounts_on": state.accounts,
        "setup_required": state.setup_required,
        "admin": is_admin(request),
        "request_token": accounts.request_token(state.session),
        **context,
    }, status_code=status_code)


def done(toast: str = "", goto: str = "") -> Dict[str, str]:
    """Tell the page that a change was saved: what to say, and where to go next."""
    return {"toast": toast, "goto": goto}
