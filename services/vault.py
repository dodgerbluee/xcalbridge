"""Encrypts what must be kept but never shown, with a key file beside the database.

A copy of the database alone does not give the secrets away. If the key is lost,
they have to be entered again, and nothing else is affected.
"""

from __future__ import annotations

import base64
import os
import secrets
import threading
from pathlib import Path
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import DATA_DIR
from services.errors import UserError

_PREFIX = "enc:v1:"
_making = threading.Lock()


class KeyDamaged(UserError):
    pass


def _path() -> Path:
    return DATA_DIR / "secret.key"


def _read_key() -> bytes:
    """The key, or nothing when there is none. An empty file is what a crash leaves, never a key."""
    try:
        key = _path().read_bytes()
    except FileNotFoundError:
        return b""
    if len(key) not in (0, 32):
        raise KeyDamaged("secret.key in the data folder is damaged. Restore it, or delete it and enter the secret again.")
    return key


def _sync(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    except OSError:  # not every network share can do this for a folder
        pass
    finally:
        os.close(handle)


def _make_key() -> bytes:
    """Write a new key in full beside its place, then move it there in one step."""
    with _making:
        found = _read_key()
        if found:
            return found
        key = AESGCM.generate_key(256)
        partial = _path().with_name(f"secret.key.{secrets.token_hex(4)}.tmp")
        try:
            with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
            os.replace(partial, _path())
        finally:
            partial.unlink(missing_ok=True)
        _sync(DATA_DIR)
        return key


def seal(text: str, purpose: str) -> str:
    nonce = secrets.token_bytes(12)
    return _PREFIX + base64.urlsafe_b64encode(
        nonce + AESGCM(_read_key() or _make_key()).encrypt(nonce, text.encode(), purpose.encode())).decode()


def unseal(sealed: str, purpose: str) -> Optional[str]:
    """The text, or nothing if the key is gone or it was sealed for another purpose or changed."""
    try:
        key = _read_key()
        if not key:
            return None
        data = base64.urlsafe_b64decode(sealed.removeprefix(_PREFIX).encode())
        return AESGCM(key).decrypt(data[:12], data[12:], purpose.encode()).decode()
    except (ValueError, InvalidTag):
        return None
