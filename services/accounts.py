"""People, passwords and sessions.

Accounts are optional on installs that predate them: until the first admin is
created, the app stays open as it always was. Calendar feeds never need one.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from database import connect
from services.errors import UserError

MIN_PASSWORD = 10
MAX_PASSWORD = 1024
IDLE_SECONDS = 12 * 3600
MAX_SECONDS = 7 * 24 * 3600

_hasher = PasswordHasher()
_USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")


class AccountError(UserError):
    pass


@dataclass(frozen=True)
class User:
    id: int
    username: str
    name: str
    email: Optional[str]
    is_admin: bool
    disabled: bool
    created_at: str
    last_sign_in: Optional[str]

    @property
    def initial(self) -> str:
        return self.name[:1].upper()


@dataclass(frozen=True)
class Session:
    token_hash: str
    created_at: int
    last_seen: int

    @property
    def ends_at(self) -> str:
        """When it ends if nothing else is opened."""
        end = min(self.last_seen + IDLE_SECONDS, self.created_at + MAX_SECONDS)
        return datetime.fromtimestamp(end, timezone.utc).isoformat()


def _user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"], username=row["username"], name=row["name"], email=row["email"],
        is_admin=bool(row["is_admin"]), disabled=bool(row["disabled"]),
        created_at=row["created_at"], last_sign_in=row["last_sign_in"],
    )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def check_password(password: str, field: str = "password") -> str:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"Use at least {MIN_PASSWORD} characters.", field)
    if len(password) > MAX_PASSWORD:
        raise AccountError(f"Use at most {MAX_PASSWORD} characters.", field)
    return password


def _check_profile(name: str, username: str, email: str) -> Tuple[str, str, Optional[str]]:
    name, username, email = " ".join(name.split()), username.strip(), email.strip()
    if not _USERNAME.match(username):
        raise AccountError("Use letters, numbers, dots, dashes and underscores only.", "username")
    if len(name) > 100:
        raise AccountError("Use at most 100 characters.", "name")
    if email and (len(email) > 254 or not _EMAIL.match(email)):
        raise AccountError("Enter a full email address, or leave it blank.", "email")
    return name or username, username, email or None


# ---------------------------------------------------------------------------
# People
# ---------------------------------------------------------------------------

def any_users() -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def list_users() -> List[User]:
    with connect() as conn:
        return [_user(row) for row in conn.execute("SELECT * FROM users ORDER BY username COLLATE NOCASE")]


def get_user(user_id: int) -> Optional[User]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user(row) if row else None


def create_user(name: str, username: str, email: str, password: str,
                is_admin: bool = False, first: bool = False) -> User:
    """Add a person. `first` creates the admin, and only while nobody exists."""
    name, username, clean_email = _check_profile(name, username, email)
    hashed = _hasher.hash(check_password(password))
    now = datetime.now(timezone.utc).isoformat()
    try:
        with connect(immediate=True) as conn:
            if first and conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise AccountError("This app already has an admin. Sign in instead.")
            user_id = conn.execute(
                "INSERT INTO users (username, name, email, password_hash, is_admin, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (username, name, clean_email, hashed, int(is_admin or first), now),
            ).lastrowid
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None
    user = get_user(user_id or 0)
    assert user is not None
    return user


def _keep_an_admin(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM users WHERE is_admin = 1 AND disabled = 0 LIMIT 1").fetchone():
        raise AccountError("This is the only instance admin. Make someone else an instance admin first.")


def update_user(user_id: int, name: str, username: str, email: str, password: str,
                is_admin: bool, disabled: bool, keep_session: str = "") -> None:
    """An admin changes someone. What affects their access also signs them out."""
    name, username, clean_email = _check_profile(name, username, email)
    hashed = _hasher.hash(check_password(password)) if password else None
    try:
        with connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AccountError("That user no longer exists.")
            conn.execute(
                "UPDATE users SET name=?, username=?, email=?, is_admin=?, disabled=?, "
                "password_hash=COALESCE(?, password_hash) WHERE id=?",
                (name, username, clean_email, int(is_admin), int(disabled), hashed, user_id),
            )
            _keep_an_admin(conn)
            if hashed or bool(row["is_admin"]) != is_admin or bool(row["disabled"]) != disabled:
                conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, keep_session))
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None


def delete_user(user_id: int) -> None:
    with connect(immediate=True) as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        _keep_an_admin(conn)


def _confirm_password(conn: sqlite3.Connection, user_id: int, password: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or not _matches(row["password_hash"], password):
        raise AccountError("That is not your current password.", "current_password")
    return row


def update_profile(user_id: int, name: str, username: str, email: str,
                   current_password: str, keep_session: str) -> None:
    name, username, clean_email = _check_profile(name, username, email)
    try:
        with connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row and (row["username"], row["email"]) != (username, clean_email):
                _confirm_password(conn, user_id, current_password)
                conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, keep_session))
            conn.execute("UPDATE users SET name=?, username=?, email=? WHERE id=?",
                         (name, username, clean_email, user_id))
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None


def change_password(user_id: int, current_password: str, password: str, keep_session: str) -> None:
    hashed = _hasher.hash(check_password(password, "new_password"))
    with connect(immediate=True) as conn:
        _confirm_password(conn, user_id, current_password)
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, user_id))
        conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, keep_session))


def delete_own_account(user_id: int, current_password: str) -> None:
    with connect(immediate=True) as conn:
        _confirm_password(conn, user_id, current_password)
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        _keep_an_admin(conn)


def reset_password(username: str, password: str) -> None:
    """For the command line: set a password and let the person in again."""
    hashed = _hasher.hash(check_password(password))
    with connect(immediate=True) as conn:
        changed = conn.execute(
            "UPDATE users SET password_hash=?, disabled=0 WHERE username=?", (hashed, username)
        ).rowcount
        if not changed:
            raise AccountError(f"There is no user called {username}.")
        conn.execute("DELETE FROM sessions WHERE user_id=(SELECT id FROM users WHERE username=?)", (username,))


# ---------------------------------------------------------------------------
# Signing in
# ---------------------------------------------------------------------------

_WINDOW = 15 * 60
_LIMITS = {"account": 10, "address": 100}
_failures: Dict[Tuple[str, str], List[float]] = {}
_failures_lock = threading.Lock()


def _keys(username: str, address: str) -> List[Tuple[str, str]]:
    return [("account", f"{username.strip().lower()[:64]}|{address}"), ("address", address)]


def _limited(username: str, address: str) -> bool:
    since = time.monotonic() - _WINDOW
    with _failures_lock:
        for key in [key for key, times in _failures.items() if times[-1] < since]:
            del _failures[key]
        return any(
            sum(when > since for when in _failures.get(key, [])) >= _LIMITS[key[0]]
            for key in _keys(username, address)
        )


def _record_failure(username: str, address: str) -> None:
    with _failures_lock:
        for key in _keys(username, address):
            _failures[key] = [*_failures.get(key, []), time.monotonic()][-_LIMITS[key[0]]:]


def _matches(hashed: str, password: str) -> bool:
    if len(password) > MAX_PASSWORD:
        return False
    try:
        return _hasher.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


# Checked when the username is unknown, so the answer takes as long either way
_NOBODY = _hasher.hash(secrets.token_hex())


def authenticate(username: str, password: str, address: str) -> User:
    if _limited(username, address):
        raise AccountError("Too many attempts. Wait 15 minutes and try again.")
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
    correct = _matches(row["password_hash"] if row else _NOBODY, password)
    if not row or not correct or row["disabled"]:
        _record_failure(username, address)
        raise AccountError("That username and password don't match.")
    with _failures_lock:
        _failures.pop(_keys(username, address)[0], None)
    if _hasher.check_needs_rehash(row["password_hash"]):
        with connect() as conn:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (_hasher.hash(password), row["id"]))
    return _user(row)


def start_session(user: User) -> str:
    """Return the token for the cookie. Only its hash is stored."""
    token, now = secrets.token_urlsafe(32), int(time.time())
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE last_seen < ? OR created_at < ?",
                     (now - IDLE_SECONDS, now - MAX_SECONDS))
        conn.execute("INSERT INTO sessions (token_hash, user_id, created_at, last_seen) VALUES (?, ?, ?, ?)",
                     (_hash_token(token), user.id, now, now))
        conn.execute("UPDATE users SET last_sign_in=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), user.id))
    return token


def find_session(token: str) -> Optional[Tuple[User, Session]]:
    now = int(time.time())
    with connect() as conn:
        row = conn.execute(
            "SELECT users.*, sessions.token_hash, sessions.created_at AS started, sessions.last_seen "
            "FROM sessions JOIN users ON users.id = sessions.user_id WHERE token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
        if (not row or row["disabled"] or row["last_seen"] < now - IDLE_SECONDS
                or row["started"] < now - MAX_SECONDS):
            return None
        if row["last_seen"] < now - 60:
            conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, row["token_hash"]))
    return _user(row), Session(row["token_hash"], row["started"], now)


def end_session(token_hash: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))


# ---------------------------------------------------------------------------
# Request tokens
# ---------------------------------------------------------------------------

_secret = b""


def _request_secret() -> bytes:
    global _secret
    if not _secret:
        with connect() as conn:
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('request_secret', ?)",
                         (secrets.token_hex(32),))
            _secret = conn.execute("SELECT value FROM settings WHERE key='request_secret'").fetchone()[0].encode()
    return _secret


def request_token(session: Optional[Session]) -> str:
    """Proves that a change was sent by one of this app's own pages."""
    owner = session.token_hash if session else "nobody"
    return hmac.new(_request_secret(), owner.encode(), hashlib.sha256).hexdigest()


def valid_request_token(session: Optional[Session], token: str) -> bool:
    return hmac.compare_digest(request_token(session).encode(), token.encode())
