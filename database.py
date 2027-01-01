"""SQLite database setup and helpers."""

import json
import logging
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set
from zoneinfo import ZoneInfo

from config import DB_PATH, DEFAULT_TIMEZONE, FEEDS_DIR, SYNC_INTERVAL_HOURS
from models import Source, SourceCreate, SourceUpdate

logger = logging.getLogger(__name__)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL,
    source_url TEXT,
    upload_filename TEXT,
    column_mapping TEXT NOT NULL DEFAULT '{}',
    kid_name TEXT,
    sport TEXT,
    season TEXT,
    year INTEGER,
    default_duration_minutes INTEGER NOT NULL DEFAULT 90,
    events_json TEXT,
    last_sync TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SOURCE_COLUMN_MIGRATIONS = [
    ("kid_name", "TEXT"),
    ("sport", "TEXT"),
    ("season", "TEXT"),
    ("year", "INTEGER"),
    ("default_duration_minutes", "INTEGER NOT NULL DEFAULT 90"),
    ("events_json", "TEXT"),
]

_CREATE_SETTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Default settings — inserted on first run if not present
_DEFAULT_SETTINGS: Dict[str, str] = {
    "ollama_url": "",
    "ollama_model": "llama3.2",
    "address_lookup": "1",
    "allow_private_links": "0",
    "sync_interval_hours": str(SYNC_INTERVAL_HOURS),
    "default_event_duration_minutes": "90",
    "timezone": DEFAULT_TIMEZONE,
    # New installs start by creating an admin. Older ones are asked, never forced.
    "setup_required": "1",
}

# Used instead where the data comes from a version without these settings.
_EXISTING_INSTALL_SETTINGS: Dict[str, str] = {
    "ollama_url": "http://localhost:11434",
    "allow_private_links": "1",
    "setup_required": "0",
}

# Whose the calendars without an owner are. A migration uses it, so it cannot change any more
_FIRST_ADMIN = "(SELECT id FROM users WHERE is_admin = 1 ORDER BY disabled, created_at, id LIMIT 1)"

# Forward only. Never edit an entry once it is released; add another.
_MIGRATIONS = [
    """
    ALTER TABLE sources ADD COLUMN events_edited INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        name TEXT NOT NULL,
        email TEXT,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        last_sign_in TEXT
    );
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at INTEGER NOT NULL,
        last_seen INTEGER NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    """,
    # An account made by single sign-on has an empty password_hash, which no password matches.
    """
    CREATE TABLE sso (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        revision TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        auto_join INTEGER NOT NULL,
        name TEXT NOT NULL,
        app_url TEXT NOT NULL,
        issuer TEXT NOT NULL,
        client_id TEXT NOT NULL,
        client_secret TEXT NOT NULL
    );
    CREATE TABLE identities (
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        PRIMARY KEY (issuer, subject)
    );
    CREATE TABLE blocked_identities (
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        PRIMARY KEY (issuer, subject)
    );
    CREATE TABLE invites (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT NOT NULL UNIQUE,
        note TEXT NOT NULL,
        is_admin INTEGER NOT NULL,
        created_by INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at TEXT NOT NULL
    );
    CREATE TABLE avatars (
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        image BLOB NOT NULL,
        version TEXT NOT NULL
    );
    """,
    # Each calendar belongs to one account. What was here before belongs to the first admin who can sign in,
    # and without accounts to nobody until there is one. Deleting an account never deletes or orphans a calendar.
    f"""
    ALTER TABLE sources ADD COLUMN owner_id INTEGER REFERENCES users(id);
    UPDATE sources SET owner_id = {_FIRST_ADMIN};
    CREATE INDEX sources_owner ON sources(owner_id);
    CREATE TABLE shares (
        source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        can_edit INTEGER NOT NULL,
        PRIMARY KEY (source_id, user_id)
    );
    CREATE INDEX shares_user ON shares(user_id);
    CREATE TABLE pending_links (
        token_hash TEXT PRIMARY KEY,
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        revision TEXT NOT NULL,
        next TEXT NOT NULL,
        ends INTEGER NOT NULL,
        UNIQUE (issuer, subject)
    );
    CREATE TRIGGER pending_links_end_with_the_account
    AFTER UPDATE OF username, password_hash, is_admin, disabled ON users
    WHEN (OLD.username, OLD.password_hash, OLD.is_admin, OLD.disabled)
        IS NOT (NEW.username, NEW.password_hash, NEW.is_admin, NEW.disabled)
    BEGIN
        DELETE FROM pending_links WHERE user_id = NEW.id;
    END;
    CREATE TRIGGER pending_links_end_with_the_provider AFTER INSERT ON sso
    BEGIN
        DELETE FROM pending_links;
    END;
    CREATE TRIGGER pending_links_end_without_a_provider AFTER DELETE ON sso
    BEGIN
        DELETE FROM pending_links;
    END;
    """,
    # Any number of providers, and of connections for each person. The one provider there was keeps its secret, which
    # services/vault.py can still open, and the scopes it always asked for. Its connections move along. Those of
    # other addresses let nobody in, so they go. The address of the app is the same for every provider, so it
    # becomes a setting. blocked_identities stays apart from providers: whoever it keeps out must not get back in
    # because a provider was removed and added again.
    # device_epoch is part of the marks of known browsers once it is not 0, so raising it makes them all unknown.
    """
    CREATE TABLE providers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        slug TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        revision TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        auto_join INTEGER NOT NULL,
        issuer TEXT NOT NULL,
        client_id TEXT NOT NULL,
        client_secret TEXT NOT NULL,
        scopes TEXT NOT NULL
    );
    INSERT INTO providers (slug, name, revision, enabled, auto_join, issuer, client_id, client_secret, scopes)
        SELECT 'sso', name, revision, enabled, auto_join, issuer, client_id, client_secret, 'openid,profile' FROM sso;
    INSERT OR REPLACE INTO settings (key, value) SELECT 'app_url', app_url FROM sso;
    CREATE TABLE connections (
        provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        connected_at TEXT,
        last_used TEXT,
        PRIMARY KEY (provider_id, user_id),
        UNIQUE (provider_id, issuer, subject)
    );
    CREATE INDEX connections_user ON connections(user_id);
    INSERT INTO connections (provider_id, user_id, issuer, subject, connected_at)
        SELECT providers.id, identities.user_id, identities.issuer, identities.subject, NULLIF(identities.created_at, '')
        FROM identities JOIN providers ON providers.issuer = identities.issuer;
    DROP TABLE identities;
    DROP TABLE sso;
    DROP TABLE pending_links;
    CREATE TABLE pending_links (
        token_hash TEXT PRIMARY KEY,
        provider_id INTEGER NOT NULL REFERENCES providers(id) ON DELETE CASCADE,
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        revision TEXT NOT NULL,
        next TEXT NOT NULL,
        ends INTEGER NOT NULL,
        UNIQUE (provider_id, issuer, subject)
    );
    CREATE TRIGGER pending_links_end_with_the_provider AFTER UPDATE OF revision ON providers
    BEGIN
        DELETE FROM pending_links WHERE provider_id = NEW.id;
    END;
    ALTER TABLE users ADD COLUMN device_epoch INTEGER NOT NULL DEFAULT 0;
    """,
]


@contextmanager
def connect(immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the database for one transaction, then commit and close it."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        with conn:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


_get_conn = connect


def _migrate_sources(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the original schema."""
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(sources)").fetchall()
    }
    for name, typedef in _SOURCE_COLUMN_MIGRATIONS:
        if name not in existing:
            conn.execute(f"ALTER TABLE sources ADD COLUMN {name} {typedef}")


def _back_up(target: int) -> None:
    """Copy the database aside before an upgrade changes it.

    If the upgrade fails and is tried again, the first copy stays: it is the one from before.
    """
    copy = DB_PATH.with_name(f"{DB_PATH.name}.before-v{target}")
    if copy.exists():
        return
    partial = copy.with_name(copy.name + ".tmp")
    partial.unlink(missing_ok=True)
    with connect() as conn:
        conn.commit()
        conn.execute("VACUUM INTO ?", (str(partial),))
    os.chmod(partial, 0o600)
    # Only a complete copy that is safely on the disk gets the real name
    with open(partial, "rb+") as f:
        os.fsync(f.fileno())
    _check_copy(partial)
    os.replace(partial, copy)
    logger.info("Saved a copy of the database as %s", copy.name)


def _check_copy(path: Path) -> None:
    """Going back to the copy must work, so the upgrade does not start with one that is damaged."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        found = conn.execute("PRAGMA integrity_check(1)").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        found = str(exc)
    finally:
        conn.close()
    if found != "ok":
        path.unlink()
        raise RuntimeError(f"The copy of the database from before the upgrade is damaged ({found}), so nothing was "
                           "upgraded. Check the disk of the data folder, then start the app again.")


def _check_default_timezone(existing: bool) -> None:
    try:
        ZoneInfo(DEFAULT_TIMEZONE)
    except Exception:
        message = f"TIMEZONE is not a known time zone: {DEFAULT_TIMEZONE!r}. Use a name such as America/Chicago."
        if not existing:
            raise SystemExit(message) from None
        logger.warning(message)


def init_db() -> None:
    """Create the database, or bring an older one up to date."""
    with connect() as conn:
        existing = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
        ).fetchone())
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    _check_default_timezone(existing)
    if existing and version < len(_MIGRATIONS):
        _back_up(len(_MIGRATIONS))

    with connect() as conn:
        conn.execute(_CREATE_TABLE)
        conn.execute(_CREATE_SETTINGS_TABLE)
        _migrate_sources(conn)
    for number, script in enumerate(_MIGRATIONS[version:], start=version + 1):
        with connect() as conn:
            conn.executescript(f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
        logger.info("Database upgraded to version %d", number)

    defaults = dict(_DEFAULT_SETTINGS)
    if existing:
        defaults.update(_EXISTING_INSTALL_SETTINGS)
    with connect() as conn:
        for key, value in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        # A sync cut off by a restart would otherwise look busy for ever.
        conn.execute(
            "UPDATE sources SET status = CASE WHEN last_sync IS NULL THEN 'pending' ELSE 'synced' END "
            "WHERE status = 'syncing'"
        )


def _row_to_source(row: sqlite3.Row) -> Source:
    d = dict(row)
    d["column_mapping"] = json.loads(d["column_mapping"]) if d["column_mapping"] else {}
    if d.get("default_duration_minutes") is None:
        d["default_duration_minutes"] = 90
    return Source(**d)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def list_sources() -> List[Source]:
    """Everyone's calendars, for work in the background. Pages and the API use services/calendars.py."""
    with _get_conn() as conn:
        rows = conn.execute("SELECT * FROM sources ORDER BY created_at DESC").fetchall()
    return [_row_to_source(r) for r in rows]


def get_source(source_id: int) -> Optional[Source]:
    """Any calendar, whoever it belongs to. Pages and the API use services/calendars.py."""
    with _get_conn() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id = ?", (source_id,)).fetchone()
    return _row_to_source(row) if row else None


def get_source_by_slug(slug: str) -> Optional[Source]:
    with _get_conn() as conn:
        row = conn.execute("SELECT * FROM sources WHERE slug = ?", (slug,)).fetchone()
    return _row_to_source(row) if row else None


def unique_slug(slug: str, known: Optional[Set[str]] = None) -> str:
    """Return the slug, or slug_2 and so on when that feed address is in use.

    `known` holds the addresses this person can see. Counting on from someone else's calendar
    would tell how many there are, so then the address ends in random letters instead.

    A feed file without a source is the old address of a calendar that an
    earlier version renamed. Someone may still subscribe to it.
    """
    candidate, number = slug, 1
    while get_source_by_slug(candidate) or (FEEDS_DIR / f"{candidate}.ics").exists():
        number += 1
        candidate = f"{slug}_{number}" if known is None or candidate in known else f"{slug}_{secrets.token_hex(4)}"
    return candidate


def create_source(data: SourceCreate, slug: str, upload_filename: Optional[str] = None,
                  owner_id: Optional[int] = None) -> Source:
    """Without accounts there is no owner. If the first admin was created just now, it is theirs."""
    now = datetime.now(timezone.utc).isoformat()
    mapping_json = json.dumps(data.column_mapping) if data.column_mapping else "{}"
    duration = data.default_duration_minutes or 90
    with _get_conn() as conn:
        cur = conn.execute(
            f"""INSERT INTO sources (name, slug, source_type, source_url, upload_filename,
               column_mapping, kid_name, sport, season, year, default_duration_minutes,
               events_json, owner_id, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, {_FIRST_ADMIN}), 'pending', ?, ?)""",
            (data.name, slug, data.source_type, data.source_url, upload_filename,
             mapping_json, data.kid_name or None, data.sport or None,
             data.season or None, data.year, duration,
             data.events_json, owner_id, now, now),
        )
        source_id = cur.lastrowid
    created = get_source(source_id or 0)
    assert created is not None
    logger.info("Calendar %d was added", created.id)
    return created


def update_source(source_id: int, data: SourceUpdate, upload_filename: Optional[str] = None) -> Optional[Source]:
    existing = get_source(source_id)
    if not existing:
        return None

    now = datetime.now(timezone.utc).isoformat()
    name = data.name if data.name is not None else existing.name
    source_type = data.source_type if data.source_type is not None else existing.source_type
    source_url = data.source_url if data.source_url is not None else existing.source_url
    uf = upload_filename if upload_filename is not None else existing.upload_filename
    kid_name = data.kid_name if data.kid_name is not None else existing.kid_name
    sport = data.sport if data.sport is not None else existing.sport
    season = data.season if data.season is not None else existing.season
    year = data.year if data.year is not None else existing.year
    duration = (
        data.default_duration_minutes
        if data.default_duration_minutes is not None
        else existing.default_duration_minutes
    )
    events_json = data.events_json if data.events_json is not None else existing.events_json

    if data.column_mapping is not None:
        mapping_json = json.dumps(data.column_mapping)
    else:
        mapping_json = json.dumps(existing.column_mapping)

    # The slug never changes: calendar apps are subscribed to the feed address.
    with _get_conn() as conn:
        conn.execute(
            """UPDATE sources SET name=?, source_type=?, source_url=?,
               upload_filename=?, column_mapping=?, kid_name=?, sport=?, season=?,
               year=?, default_duration_minutes=?, events_json=?, updated_at=?
               WHERE id=?""",
            (name, source_type, source_url, uf, mapping_json, kid_name, sport,
             season, year, duration, events_json, now, source_id),
        )
    logger.info("Calendar %d was changed", source_id)
    return get_source(source_id)


def delete_source(source_id: int) -> bool:
    with _get_conn() as conn:
        cur = conn.execute("DELETE FROM sources WHERE id = ?", (source_id,))
    logger.info("Calendar %d was deleted", source_id)
    return cur.rowcount > 0


def update_source_status(
    source_id: int,
    status: str,
    error_message: Optional[str] = None,
    last_sync: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with _get_conn() as conn:
        conn.execute(
            """UPDATE sources SET status=?, error_message=?, last_sync=COALESCE(?, last_sync),
               updated_at=? WHERE id=?""",
            (status, error_message, last_sync, now, source_id),
        )


def update_column_mapping(source_id: int, mapping: dict) -> None:
    """Persist a column mapping (e.g. from auto-detection) back to the DB."""
    now = datetime.now(timezone.utc).isoformat()
    mapping_json = json.dumps(mapping)
    with _get_conn() as conn:
        conn.execute(
            "UPDATE sources SET column_mapping=?, updated_at=? WHERE id=?",
            (mapping_json, now, source_id),
        )


def update_source_events(source_id: int, events_json: str, edited: bool = False) -> None:
    """Persist the last generated/edited event list."""
    now = datetime.now(timezone.utc).isoformat()
    with _get_conn() as conn:
        conn.execute(
            "UPDATE sources SET events_json=?, events_edited=?, updated_at=? WHERE id=?",
            (events_json, int(edited), now, source_id),
        )


# ---------------------------------------------------------------------------
# Settings CRUD
# ---------------------------------------------------------------------------

def get_all_settings() -> Dict[str, str]:
    """Return all settings as a dict."""
    with _get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


def get_setting(key: str) -> Optional[str]:
    """Return a single setting value, or None if not found."""
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row else _DEFAULT_SETTINGS.get(key)


def update_settings(settings: Dict[str, str]) -> None:
    """Upsert multiple settings at once."""
    with _get_conn() as conn:
        for key, value in settings.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
