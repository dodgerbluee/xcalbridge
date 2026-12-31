"""The one kind of error whose message is written for the person using the app."""

from __future__ import annotations

from typing import Optional


class UserError(ValueError):
    """Something the person can fix. `field` names the input it belongs to."""

    status = 400

    def __init__(self, message: str, field: Optional[str] = None) -> None:
        super().__init__(message)
        self.field = field
