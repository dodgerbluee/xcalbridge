"""Reads a PDF or Excel file in a process of its own, which can be stopped. A thread cannot."""

from __future__ import annotations

import logging
import os
import pickle
import signal
import subprocess
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from config import MAX_READ_SECONDS
from services.errors import UserError
from services.logs import shown

if TYPE_CHECKING:
    import pandas as pd

TOO_SLOW = "Reading this file took too long, so it was stopped. Try a shorter file, or save it as CSV or Excel."

logger = logging.getLogger(__name__)


def read_apart(data: bytes, source_type: str) -> pd.DataFrame:
    # A session of its own, so that Tesseract is stopped along with it
    process = subprocess.Popen(
        [sys.executable, "-m", "services.reader", source_type], cwd=Path(__file__).parent.parent,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
    try:
        answer, _ = process.communicate(data, timeout=MAX_READ_SECONDS)
    except subprocess.TimeoutExpired:
        raise UserError(TOO_SLOW) from None
    finally:
        if process.returncode != 0:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # already gone
            if process.returncode is None:
                process.communicate()
    if process.returncode != 0:
        raise UserError("This file could not be read. It may need more memory than the app has.")
    kind, result, details = pickle.loads(answer)
    if kind == "mistake":
        raise UserError(result)
    if kind == "error":
        logger.error("Could not read a file:\n%s", details, extra=shown("Could not read a file"))
        raise RuntimeError(result)
    return result


def _main() -> None:
    signal.alarm(MAX_READ_SECONDS + 10)  # in case the app itself is gone by then
    # Only the answer goes to the app. Anything a library prints goes to the log.
    answer = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    from services.parser import _read

    try:
        result = ("table", _read(sys.stdin.buffer.read(), sys.argv[1]), "")
    except UserError as exc:
        result = ("mistake", str(exc), "")
    except Exception as exc:
        result = ("error", str(exc), traceback.format_exc())
    with answer:
        pickle.dump(result, answer)


if __name__ == "__main__":
    _main()
