"""Encrypts what must be kept but never shown, with a key file beside the database.

A copy of the database alone does not give the secrets away. If the key is lost,
they have to be entered again, and nothing else is affected.
"""

from __future__ import annotations

import base64
import os
import secrets
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import DATA_DIR

_PREFIX = "enc:v1:"


def _key() -> bytes:
    path = DATA_DIR / "secret.key"
    try:
        key = path.read_bytes()
    except FileNotFoundError:
        key = AESGCM.generate_key(256)
        partial = path.with_name(f"secret.key.{secrets.token_hex(4)}.tmp")
        with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(key)
        try:
            os.link(partial, path)  # fails if another request was first
        except FileExistsError:
            pass
        except OSError:  # some network shares have no hard links
            os.replace(partial, path)
        partial.unlink(missing_ok=True)
        key = path.read_bytes()
    if len(key) != 32:
        raise RuntimeError("secret.key in the data folder is damaged. Restore it, or delete it and enter secrets again.")
    return key


def seal(text: str, purpose: str) -> str:
    nonce = secrets.token_bytes(12)
    return _PREFIX + base64.urlsafe_b64encode(
        nonce + AESGCM(_key()).encrypt(nonce, text.encode(), purpose.encode())).decode()


def unseal(sealed: str, purpose: str) -> Optional[str]:
    """The text, or nothing if it was sealed with another key, for another purpose, or changed."""
    try:
        data = base64.urlsafe_b64decode(sealed.removeprefix(_PREFIX).encode())
        return AESGCM(_key()).decrypt(data[:12], data[12:], purpose.encode()).decode()
    except (ValueError, InvalidTag):
        return None
