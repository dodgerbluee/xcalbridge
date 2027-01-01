"""Profile pictures. Every upload is drawn again, so nothing else in the file is kept."""

from __future__ import annotations

import io
import logging
import secrets
from typing import BinaryIO, Optional

from PIL import Image, ImageOps

from database import connect
from services.errors import UserError
from services.turns import Turns

logger = logging.getLogger(__name__)

SIZE = 256
# The page crops the picture and sends 256 by 256 pixels. This leaves room for scripts.
MAX_BYTES = 2 * 1024 * 1024
_MAX_SIDE = 1024
_turns = Turns(waiting=10)


def _redraw(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as picture:
        # Known from the first bytes. A small file can hold a picture that takes 100 MB to draw.
        if max(picture.size) > _MAX_SIDE:
            raise UserError(f"Choose a picture of at most {_MAX_SIDE} by {_MAX_SIDE} pixels.", "picture")
        picture.thumbnail((2 * SIZE, 2 * SIZE))
        upright = ImageOps.exif_transpose(picture).convert("RGBA")
    square = ImageOps.fit(upright, (SIZE, SIZE))
    plain = Image.new("RGB", square.size, "white")
    plain.paste(square, mask=square.getchannel("A"))
    buffer = io.BytesIO()
    plain.save(buffer, "JPEG", quality=88)
    return buffer.getvalue()


def save(user_id: int, file: BinaryIO) -> None:
    with _turns.take():
        data = file.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise UserError(f"Choose a picture under {MAX_BYTES // 1024 // 1024} MB.", "picture")
        try:
            image = _redraw(data)
        except UserError:
            raise
        except Exception:
            raise UserError("Choose a PNG, JPEG or WebP picture.", "picture") from None
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO avatars (user_id, image, version) VALUES (?, ?, ?)",
                     (user_id, image, secrets.token_hex(4)))
    logger.info("A profile picture was changed")


def load(user_id: int) -> Optional[bytes]:
    with connect() as conn:
        row = conn.execute("SELECT image FROM avatars WHERE user_id = ?", (user_id,)).fetchone()
    return row["image"] if row else None


def remove(user_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM avatars WHERE user_id = ?", (user_id,))
    logger.info("A profile picture was removed")
