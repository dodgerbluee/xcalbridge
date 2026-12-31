"""Saving the files that belong to a calendar."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import HTTPException, UploadFile

from config import MAX_UPLOAD_SIZE, UPLOADS_DIR
from models import SOURCE_TYPES, Source
from services.errors import UserError
from services.fetch import check_link
from services.parser import check_file, file_ext, is_url


def read_upload(file: UploadFile) -> bytes:
    data = file.file.read(MAX_UPLOAD_SIZE + 1)
    if len(data) > MAX_UPLOAD_SIZE:
        raise HTTPException(413, f"That file is too large. The limit is {MAX_UPLOAD_SIZE // 1024 // 1024} MB.")
    return data


def check_source(source_type: str, source_url: Optional[str]) -> Optional[str]:
    """Check what was entered and return the cleaned link."""
    if source_type not in SOURCE_TYPES:
        raise UserError(f"Choose one of these source types: {', '.join(SOURCE_TYPES)}.", "source_type")
    if is_url(source_type):
        return check_link(source_url or "")
    return source_url or None


def save_upload(data: bytes, source_type: str, slug: str, previous: Optional[Source] = None) -> str:
    """Store a checked file under a name this app chooses, never the sender's."""
    check_file(data, source_type)
    name = f"{slug}{file_ext(source_type)}"
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    handle, partial = tempfile.mkstemp(dir=UPLOADS_DIR, suffix=".tmp")
    try:
        with open(handle, "wb") as f:
            f.write(data)
        os.replace(partial, UPLOADS_DIR / name)
    except BaseException:
        Path(partial).unlink(missing_ok=True)
        raise
    if previous and previous.upload_filename and previous.upload_filename != name:
        (UPLOADS_DIR / previous.upload_filename).unlink(missing_ok=True)
    return name
