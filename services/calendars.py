"""Which calendars someone may see, and what they may do with them.

A calendar belongs to the account that added it. Nobody else sees any of it, not even an admin,
unless its owner shares it. Without accounts, everything is open to everyone as it always was.
Feeds are separate: a calendar app reads those without signing in.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Literal, Optional, Set

from fastapi import HTTPException, Request

from database import _row_to_source, connect, list_sources
from models import Source
from services import accounts
from services.errors import UserError

logger = logging.getLogger(__name__)

Need = Literal["view", "edit", "own"]
_ALLOWS = {"own": ("view", "edit", "own"), "edit": ("view", "edit"), "view": ("view",)}

_VISIBLE = """
    SELECT sources.*, owners.username AS owner,
        CASE WHEN sources.owner_id = :me THEN 'own' WHEN mine.can_edit THEN 'edit' ELSE 'view' END AS access,
        CASE WHEN sources.owner_id = :me
            THEN (SELECT COUNT(*) FROM shares WHERE shares.source_id = sources.id) ELSE 0 END AS shared_with
    FROM sources
    LEFT JOIN users AS owners ON owners.id = sources.owner_id
    LEFT JOIN shares AS mine ON mine.source_id = sources.id AND mine.user_id = :me
    WHERE (sources.owner_id = :me OR mine.user_id IS NOT NULL)
"""


def owner_id(request: Request) -> Optional[int]:
    """Whose a new calendar is. Nobody's while there are no accounts."""
    if not request.state.accounts:
        return None
    if not request.state.user:
        raise HTTPException(401, "Sign in first.")
    return request.state.user.id


def visible(request: Request) -> List[Source]:
    me = owner_id(request)
    if me is None:
        return list_sources()
    with connect() as conn:
        rows = conn.execute(_VISIBLE + "ORDER BY sources.created_at DESC", {"me": me}).fetchall()
    return [_row_to_source(row) for row in rows]


def owned(request: Request) -> List[Source]:
    return [source for source in visible(request) if source.access == "own"]


def known_slugs(request: Request) -> Optional[Set[str]]:
    """For `unique_slug`: nothing to hide without accounts."""
    return None if owner_id(request) is None else {source.slug for source in visible(request)}


def find(request: Request, source_id: int, need: Need = "view") -> Source:
    """The calendar, if this person may see it. If not, the answer is the same as when it does not exist."""
    source = next((source for source in visible(request) if source.id == source_id), None)
    if not source:
        raise HTTPException(404, "That calendar no longer exists.")
    if need not in _ALLOWS[source.access]:
        raise HTTPException(403, "Only its owner can do that." if need == "own" else "You can only view this calendar.")
    return source


# ---------------------------------------------------------------------------
# Sharing
# ---------------------------------------------------------------------------

def people(source: Source) -> List[Dict[str, object]]:
    """Who has this calendar besides its owner."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT users.id, users.username, shares.can_edit FROM shares JOIN users ON users.id = shares.user_id "
            "WHERE shares.source_id = ? ORDER BY users.username COLLATE NOCASE", (source.id,)).fetchall()
    return [dict(row) for row in rows]


def share(source: Source, owner: accounts.User, username: str, can_edit: bool, changes: Dict[int, str]) -> None:
    """Change what people may do, and add one more person. `changes` maps a user to view, edit or remove."""
    person = accounts.find_by_name(username, owner) if username.strip() else None
    if person and person.id == source.owner_id:
        raise UserError("This calendar is already yours.", "username")
    with connect(immediate=True) as conn:
        # It may have been given to someone else or deleted since the page was opened
        if not conn.execute("SELECT 1 FROM sources WHERE id = ? AND owner_id = ?", (source.id, owner.id)).fetchone():
            raise HTTPException(404, "That calendar no longer exists.")
        for user_id, access in changes.items():
            if access == "remove":
                conn.execute("DELETE FROM shares WHERE source_id = ? AND user_id = ?", (source.id, user_id))
            else:  # someone who left meanwhile stays away
                conn.execute("UPDATE shares SET can_edit = ? WHERE source_id = ? AND user_id = ?",
                             (int(access == "edit"), source.id, user_id))
        if person:
            conn.execute("INSERT OR REPLACE INTO shares (source_id, user_id, can_edit) VALUES (?, ?, ?)",
                         (source.id, person.id, int(can_edit)))
    logger.info("The sharing of calendar %d changed", source.id)


def leave(source: Source, user: accounts.User) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM shares WHERE source_id = ? AND user_id = ?", (source.id, user.id))
    logger.info("The sharing of calendar %d changed", source.id)
