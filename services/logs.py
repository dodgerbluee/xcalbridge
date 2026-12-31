"""Recent log entries, kept in memory for Admin → Logs."""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from itertools import count
from typing import Any, Deque, Dict, List

_LEVELS = {"all": 0, "warnings": logging.WARNING, "errors": logging.ERROR}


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
                "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
                "level": record.levelname.lower(),
                "number": record.levelno,
                "source": record.name,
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
        root.addHandler(_buffer)
    # It logs whole addresses, and a schedule link can carry a private key.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def recent(show: str = "all") -> List[Dict[str, Any]]:
    """Newest first."""
    lowest = _LEVELS.get(show, 0)
    return [entry for entry in reversed(list(_buffer.entries)) if entry["number"] >= lowest]
