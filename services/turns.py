"""Work that needs a lot of memory is done one at a time, with a short queue."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

from services.errors import UserError


class Busy(UserError):
    status = 429


class Turns:
    def __init__(self, waiting: int) -> None:
        self._places = threading.BoundedSemaphore(waiting + 1)
        self._turn = threading.Lock()

    @contextmanager
    def take(self, wait: bool = False) -> Iterator[None]:
        """Wait for a turn. `wait` is for background work, which no person is waiting for."""
        placed = wait or self._places.acquire(blocking=False)
        if not placed:
            raise Busy("The app is busy with other files right now. Try again in a moment.")
        try:
            with self._turn:
                yield
        finally:
            if not wait:
                self._places.release()
