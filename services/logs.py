"""The log: one line of JSON each on stdout, and the recent ones in memory for Admin > Logs."""

from __future__ import annotations

import json
import logging
import sys
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from itertools import count
from typing import Any, Deque, Dict, List

_LEVELS = {"all": 0, "warnings": logging.WARNING, "errors": logging.ERROR}

# Who the request that is being answered comes from. Empty for a stranger and for work in the background.
acting_user: ContextVar[str] = ContextVar("acting_user", default="")


def _time(record: logging.LogRecord) -> str:
    return datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds")


class _Json(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {"time": _time(record), "level": record.levelname.lower(), "source": record.name,
                 "message": record.getMessage()}
        if acting_user.get():
            entry["user"] = acting_user.get()
        if record.exc_info:
            entry["error"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


class _Buffer(logging.Handler):
    def __init__(self, size: int) -> None:
        super().__init__()
        self.entries: Deque[Dict[str, Any]] = deque(maxlen=size)
        self._ids = count(1)

    def emit(self, record: logging.LogRecord) -> None:
        """Calendars are private, also from admins, so what a schedule may be quoted in stays out.

        A message with `extra=shown(...)` appears here as that text. The server's own log has everything.
        """
        try:
            message = getattr(record, "shown", None) or record.getMessage()
            if record.exc_info and record.exc_info[1]:
                message += f" ({type(record.exc_info[1]).__name__})"
            self.entries.append({
                "id": next(self._ids),
                "time": _time(record),
                "level": record.levelname.lower(),
                "number": record.levelno,
                "source": record.name,
                "user": acting_user.get(),
                "message": message[:2000],
            })
        except Exception:
            self.handleError(record)


_buffer = _Buffer(500)


def shown(text: str) -> Dict[str, str]:
    """For `extra`, when the message itself is not for Admin > Logs."""
    return {"shown": text}


def install() -> None:
    root = logging.getLogger()
    if _buffer not in root.handlers:
        stdout = logging.StreamHandler(sys.stdout)
        stdout.setFormatter(_Json())
        root.setLevel(logging.INFO)
        root.addHandler(stdout)
        root.addHandler(_buffer)
        # Uvicorn lists every request, and an address can hold an invite, so that stays out of Admin > Logs
        server = logging.getLogger("uvicorn")
        for logger in (server, logging.getLogger("uvicorn.access")):
            logger.handlers = [stdout]
            logger.propagate = False
    # It logs whole addresses, and a schedule link can carry a private key.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def recent(show: str = "all") -> List[Dict[str, Any]]:
    """Newest first."""
    lowest = _LEVELS.get(show, 0)
    return [entry for entry in reversed(list(_buffer.entries)) if entry["number"] >= lowest]
