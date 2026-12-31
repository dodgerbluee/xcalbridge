"""Profile pictures. Every upload is drawn again, so nothing else in the file is kept."""

from __future__ import annotations

import io
import secrets
import warnings
from typing import Optional

from PIL import Image, ImageOps

from database import connect
from services.errors import UserError

SIZE = 256
MAX_BYTES = 8 * 1024 * 1024
_MAX_SIDE = 6000


def save(user_id: int, data: bytes) -> None:
    if len(data) > MAX_BYTES:
        raise UserError("Choose a picture under 8 MB.", "picture")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as picture:
                if max(picture.size) > _MAX_SIDE:
                    raise UserError(f"Choose a picture of at most {_MAX_SIDE} by {_MAX_SIDE} pixels.", "picture")
                upright = ImageOps.exif_transpose(picture).convert("RGBA")
    except UserError:
        raise
    except Exception:
        raise UserError("Choose a PNG, JPEG or WebP picture.", "picture") from None
    square = ImageOps.fit(upright, (SIZE, SIZE))
    plain = Image.new("RGB", square.size, "white")
    plain.paste(square, mask=square.getchannel("A"))
    buffer = io.BytesIO()
    plain.save(buffer, "JPEG", quality=88)
    with connect() as conn:
        conn.execute("INSERT OR REPLACE INTO avatars (user_id, image, version) VALUES (?, ?, ?)",
                     (user_id, buffer.getvalue(), secrets.token_hex(4)))


def load(user_id: int) -> Optional[bytes]:
    with connect() as conn:
        row = conn.execute("SELECT image FROM avatars WHERE user_id = ?", (user_id,)).fetchone()
    return row["image"] if row else None


def remove(user_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM avatars WHERE user_id = ?", (user_id,))
