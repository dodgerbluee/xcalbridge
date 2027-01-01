"""Links that let one person create one account."""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from database import connect
from services.accounts import AccountError

logger = logging.getLogger(__name__)

DAYS = 7
# An invite counts for nothing once the admin who made it is not an admin any more
_OPEN = (
    "FROM invites JOIN users ON users.id = invites.created_by "
    "WHERE users.is_admin = 1 AND users.disabled = 0 AND invites.expires_at > ?"
)


@dataclass(frozen=True)
class Invite:
    id: int
    note: str
    is_admin: bool
    expires_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _invite(row: sqlite3.Row) -> Invite:
    return Invite(row["id"], row["note"], bool(row["is_admin"]), row["expires_at"])


def create(note: str, is_admin: bool, created_by: int) -> str:
    """Return the token for the link. Only its hash is stored, so it is shown once."""
    note = " ".join(note.split())
    if len(note) > 100:
        raise AccountError("Use at most 100 characters.", "note")
    token = secrets.token_urlsafe(32)
    with connect() as conn:
        conn.execute("DELETE FROM invites WHERE expires_at <= ?", (_now(),))
        conn.execute(
            "INSERT INTO invites (token_hash, note, is_admin, created_by, expires_at) VALUES (?, ?, ?, ?, ?)",
            (_hash(token), note, int(is_admin), created_by,
             (datetime.now(timezone.utc) + timedelta(days=DAYS)).isoformat()))
    logger.info("An invite was made%s", " for an instance admin" if is_admin else "")
    return token


def list_open() -> List[Invite]:
    with connect() as conn:
        rows = conn.execute(f"SELECT invites.* {_OPEN} ORDER BY invites.expires_at", (_now(),)).fetchall()
    return [_invite(row) for row in rows]


def find(token: str) -> Optional[Invite]:
    with connect() as conn:
        row = conn.execute(f"SELECT invites.* {_OPEN} AND token_hash = ?", (_now(), _hash(token))).fetchone()
    return _invite(row) if row else None


def use(conn: sqlite3.Connection, token: str) -> bool:
    """Spend the invite in the transaction that adds the person. Returns whether they become an admin."""
    row = conn.execute(f"SELECT invites.* {_OPEN} AND token_hash = ?", (_now(), _hash(token))).fetchone()
    if not row:
        raise AccountError("This invite was already used or has expired. Ask for a new one.")
    conn.execute("DELETE FROM invites WHERE id = ?", (row["id"],))
    return bool(row["is_admin"])


def revoke(invite_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM invites WHERE id = ?", (invite_id,))
    logger.info("An invite was revoked")
