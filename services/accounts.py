"""People, passwords and sessions.

Accounts are optional on installs that predate them: until the first admin is
created, the app stays open as it always was. Calendar feeds never need one.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Tuple

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from database import connect
from services.errors import UserError

logger = logging.getLogger(__name__)

MAX_USERNAME = 64
MIN_PASSWORD = 10
MAX_PASSWORD = 1024
IDLE_SECONDS = 12 * 3600
MAX_SECONDS = 7 * 24 * 3600
DEVICE_SECONDS = 90 * 24 * 3600

_hasher = PasswordHasher()

# Each hash takes 64 MB for a moment, so a burst of sign-ins could use up the server's memory.
# A few run at once, a short queue waits, and the rest are refused.
_HASHES_AT_ONCE = 3
_QUEUE = 20
_slots = threading.BoundedSemaphore(_HASHES_AT_ONCE)
_attempts = threading.Condition()
_present = 0  # everyone hashing or waiting to
_USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")


class AccountError(UserError):
    pass


class TooManyAttempts(AccountError):
    status = 429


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
    has_password: bool
    connected: bool  # to single sign-on
    avatar: Optional[str]  # changes with the picture

    @property
    def initial(self) -> str:
        return self.username[:1].upper()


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


_PEOPLE = (
    "SELECT users.*, avatars.version AS avatar, identities.subject IS NOT NULL AS connected FROM users "
    "LEFT JOIN avatars ON avatars.user_id = users.id LEFT JOIN identities ON identities.user_id = users.id "
)


def _user(row: sqlite3.Row) -> User:
    return User(
        id=row["id"], username=row["username"], name=row["name"], email=row["email"],
        is_admin=bool(row["is_admin"]), disabled=bool(row["disabled"]),
        created_at=row["created_at"], last_sign_in=row["last_sign_in"],
        has_password=bool(row["password_hash"]), connected=bool(row["connected"]), avatar=row["avatar"],
    )


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

@contextmanager
def _place_in_queue() -> Iterator[None]:
    global _present
    with _attempts:
        if _present >= _HASHES_AT_ONCE + _QUEUE:
            raise TooManyAttempts("Too many people are signing in right now. Try again in a moment.")
        _present += 1
    try:
        yield
    finally:
        with _attempts:
            _present -= 1


def _hash(password: str) -> str:
    with _place_in_queue(), _slots:
        return _hasher.hash(password)


def _matches(hashed: str, password: str) -> bool:
    """Needs a place in the queue already."""
    if len(password) > MAX_PASSWORD:
        return False
    try:
        with _slots:
            return _hasher.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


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
        return [_user(row) for row in conn.execute(_PEOPLE + "ORDER BY users.username COLLATE NOCASE")]


def get_user(user_id: int) -> Optional[User]:
    with connect() as conn:
        row = conn.execute(_PEOPLE + "WHERE users.id = ?", (user_id,)).fetchone()
    return _user(row) if row else None


_setup_code = ""


def announce_setup_code() -> None:
    """Print a code that proves someone runs the server, until there is an admin.

    It is not logged, because the app keeps its log for Admin.
    """
    global _setup_code
    _setup_code = ""
    if any_users():
        return
    _setup_code = "-".join("".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(4)) for _ in range(3))
    print(f"\nNo admin account exists yet. To create one, open the app and enter this setup code: {_setup_code}\n",
          file=sys.stderr, flush=True)


def check_setup_code(code: str) -> None:
    given = re.sub(r"[\s-]", "", code).upper()
    if not _setup_code or not hmac.compare_digest(given.encode(), _setup_code.replace("-", "").encode()):
        raise AccountError("That is not the setup code. The latest one is in the app's log.", "setup_code")


def create_user(name: str, username: str, email: str, password: str,
                is_admin: bool = False, first: bool = False, invite: str = "") -> User:
    """Add a person. `first` creates the admin, and only while nobody exists. `invite` is spent by this."""
    from services import invites

    name, username, clean_email = _check_profile(name, username, email)
    check_password(password)
    with connect() as conn:  # refuse what cannot work before hashing
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            raise AccountError("That username is taken.", "username")
    if invite:
        _count_try(("invite", _hash_token(invite)))
    hashed = _hash(password)
    now = datetime.now(timezone.utc).isoformat()
    try:
        with connect(immediate=True) as conn:
            if first and conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise AccountError("This app already has an admin. Sign in instead.")
            if invite:
                is_admin = invites.use(conn, invite)
            user_id = conn.execute(
                "INSERT INTO users (username, name, email, password_hash, is_admin, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (username, name, clean_email, hashed, int(is_admin or first), now),
            ).lastrowid
            if first:  # what was added before there were accounts
                conn.execute("UPDATE sources SET owner_id = ? WHERE owner_id IS NULL", (user_id,))
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None
    user = get_user(user_id or 0)
    assert user is not None
    logger.info("User %s was added%s%s", username, " with an invite" if invite else "",
                ", as an instance admin" if user.is_admin else "")
    return user


def _keep_an_admin(conn: sqlite3.Connection) -> None:
    # Single sign-on may break or be turned off, so an admin without a password does not count
    if not conn.execute(
        "SELECT 1 FROM users WHERE is_admin = 1 AND disabled = 0 AND password_hash <> '' LIMIT 1"
    ).fetchone():
        raise AccountError("This is the only instance admin with a password. "
                           "Make someone else with a password an instance admin first.")


def _block_identity(conn: sqlite3.Connection, user_id: int) -> None:
    """Keep single sign-on from bringing a deleted account back."""
    conn.execute("INSERT OR IGNORE INTO blocked_identities SELECT issuer, subject FROM identities WHERE user_id = ?",
                 (user_id,))


def update_user(user_id: int, name: str, username: str, email: str, password: str,
                is_admin: bool, disabled: bool, keep_session: str = "", confirmed: bool = False) -> None:
    """An admin changes someone. What affects their access also signs them out.

    `confirmed` says that the admin gave their own password, which a new password or a new admin needs.
    """
    if password and not confirmed:
        raise AccountError("Enter your current password.", "current_password")
    name, username, clean_email = _check_profile(name, username, email)
    hashed = _hash(check_password(password)) if password else None
    try:
        with connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise AccountError("That user no longer exists.")
            if is_admin and not row["is_admin"] and not confirmed:
                raise AccountError("Enter your current password.", "current_password")
            conn.execute(
                "UPDATE users SET name=?, username=?, email=?, is_admin=?, disabled=?, "
                "password_hash=COALESCE(?, password_hash) WHERE id=?",
                (name, username, clean_email, int(is_admin), int(disabled), hashed, user_id),
            )
            _keep_an_admin(conn)
            if disabled or not is_admin:
                # For good, so they do not come back with the role
                conn.execute("DELETE FROM invites WHERE created_by = ?", (user_id,))
            if hashed or bool(row["is_admin"]) != is_admin or bool(row["disabled"]) != disabled:
                conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, keep_session))
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None
    changes = [words for changed, words in (
        (row["username"] != username, f"the username is now {username}"),
        ((row["name"], row["email"]) != (name, clean_email), "new name or email"),
        (bool(hashed), "new password"),
        (bool(row["is_admin"]) != is_admin, "now an instance admin" if is_admin else "no longer an instance admin"),
        (bool(row["disabled"]) != disabled, "disabled" if disabled else "enabled"),
    ) if changed]
    logger.info("User %s was changed: %s", row["username"], ", ".join(changes) or "nothing new")


def owns_calendars(user_id: int) -> bool:
    with connect() as conn:
        return conn.execute("SELECT 1 FROM sources WHERE owner_id = ? LIMIT 1", (user_id,)).fetchone() is not None


def _delete(conn: sqlite3.Connection, user_id: int, problem: str) -> str:
    """Never with their calendars, which people subscribe to. Returns the username."""
    if conn.execute("SELECT 1 FROM sources WHERE owner_id = ? LIMIT 1", (user_id,)).fetchone():
        raise AccountError(problem, "new_owner")
    _block_identity(conn, user_id)
    row = conn.execute("DELETE FROM users WHERE id = ? RETURNING username", (user_id,)).fetchone()
    _keep_an_admin(conn)
    return row["username"] if row else "?"


def delete_user(user_id: int, new_owner: int = 0) -> None:
    """Delete someone. Calendars they still have go to `new_owner`, and stay shared with the same people.

    The caller asks for the admin's password before giving someone's calendars away.
    """
    with connect(immediate=True) as conn:
        if new_owner:
            if new_owner == user_id or not conn.execute(
                    "SELECT 1 FROM users WHERE id = ? AND disabled = 0", (new_owner,)).fetchone():
                raise AccountError("Choose someone else who can sign in.", "new_owner")
            conn.execute("DELETE FROM shares WHERE user_id = ? AND source_id IN "
                         "(SELECT id FROM sources WHERE owner_id = ?)", (new_owner, user_id))
            conn.execute("UPDATE sources SET owner_id = ? WHERE owner_id = ?", (new_owner, user_id))
        username = _delete(conn, user_id, "This person still has calendars. Choose who gets them first.")
    logger.info("User %s was deleted%s", username, ", and someone else got the calendars" if new_owner else "")


def disconnect_sso(user_id: int) -> None:
    with connect(immediate=True) as conn:
        row = conn.execute("SELECT username, password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row or not row["password_hash"]:
            raise AccountError("Single sign-on is the only way into this account. Set a password first.")
        conn.execute("DELETE FROM identities WHERE user_id = ?", (user_id,))
    logger.info("Single sign-on was disconnected from %s", row["username"])


NO_PASSWORD = "Your account has no password to confirm this with. Ask an admin to set one."


def confirm_password(user: User, password: str, session: Session) -> None:
    """Ask whoever is signed in for their password again. Call this outside a transaction, because it may wait.

    Wrong ones count for this session only, so a stolen one cannot use up what its owner has elsewhere.
    An account without a password is refused, never waved through.
    """
    if not user.has_password:
        raise AccountError(NO_PASSWORD, "current_password")
    if not password:
        raise AccountError("Enter your current password.", "current_password")
    with _attempt([("account", f"session|{session.token_hash}")]):
        with connect() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user.id,)).fetchone()
        if not row or not _matches(row["password_hash"], password):
            logger.warning("%s entered a wrong current password", user.username)
            raise AccountError("That is not your current password.", "current_password")


def confirm_admin(user: User, password: str, session: Session) -> None:
    """Before an admin hands out access: a stolen session alone must not be enough to make a lasting admin."""
    if not user.has_password:
        raise AccountError("Your account has no password to confirm this with. Ask another instance admin to set one, "
                           "or run the reset-password command on the server.", "current_password")
    confirm_password(user, password, session)


def update_profile(user: User, name: str, username: str, email: str,
                   current_password: str, session: Session) -> None:
    name, username, clean_email = _check_profile(name, username, email)
    changed = (user.username, user.email) != (username, clean_email)
    if changed:
        confirm_password(user, current_password, session)
    try:
        with connect(immediate=True) as conn:
            if changed:
                conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user.id, session.token_hash))
            conn.execute("UPDATE users SET name=?, username=?, email=? WHERE id=?",
                         (name, username, clean_email, user.id))
    except sqlite3.IntegrityError:
        raise AccountError("That username is taken.", "username") from None
    logger.info("The profile of %s was changed%s", user.username,
                f": the username is now {username}" if username != user.username else "")


def change_password(user: User, current_password: str, password: str, session: Session) -> None:
    check_password(password, "new_password")
    confirm_password(user, current_password, session)
    hashed = _hash(password)
    with connect(immediate=True) as conn:
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, user.id))
        conn.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user.id, session.token_hash))
    logger.info("%s has a new password", user.username)


def delete_own_account(user: User, current_password: str, session: Session) -> None:
    confirm_password(user, current_password, session)
    with connect(immediate=True) as conn:
        username = _delete(conn, user.id, "You still have calendars. Delete them first, or ask an admin to delete your account "
                                          "and give them to someone else.")
    logger.info("%s deleted their own account", username)


def reset_password(username: str, password: str) -> None:
    """For the command line: set a password and let the person in again."""
    hashed = _hash(check_password(password))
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
_LIMITS = {"account": 10, "address": 100, "known": 30, "invite": 5, "lookup": 20}
_Key = Tuple[str, str]
# Only what took a hash is kept, such as a wrong password, so junk cannot fill this up.
# Nothing but time removes one: a correct sign-in must not hand out new guesses.
_failures: Dict[_Key, List[float]] = {}
_checking: Dict[_Key, int] = {}
_tidied = 0.0


def _keys(username: str, address: str) -> List[_Key]:
    try:
        # One home or phone gets a whole /64 of these
        network = ipaddress.IPv6Network((address, 64), strict=False)
        address = str(network)
    except ValueError:
        pass
    return [("account", f"{username.strip().lower()[:MAX_USERNAME]}|{address}"), ("address", address)]


@contextmanager
def _attempt(keys: List[_Key]) -> Iterator[None]:
    """Count a password check before it runs, so guesses sent together cannot slip past the limit.

    Leaving normally means the password was right. An AccountError means it was wrong.
    """
    with _attempts:
        _refuse_if_limited(keys)  # before taking a place in the queue
    with _place_in_queue():
        with _attempts:
            # A script may sign in several times at once, so wait for those answers before refusing
            while any(_refuse_if_limited(keys)[key] + _checking.get(key, 0) >= _LIMITS[key[0]] for key in keys):
                _attempts.wait()
            for key in keys:
                _checking[key] = _checking.get(key, 0) + 1
        wrong = False
        try:
            yield
        except AccountError:
            wrong = True
            raise
        finally:
            with _attempts:
                for key in keys:
                    _checking[key] -= 1
                    if not _checking[key]:
                        del _checking[key]
                    if wrong:
                        _failures[key] = [*_failures.get(key, []), time.monotonic()][-_LIMITS[key[0]]:]
                _attempts.notify_all()


def _count_try(key: _Key) -> None:
    """Count work that anyone with a link can ask for, whether it succeeds or not."""
    with _attempts:
        _refuse_if_limited([key])
        _failures[key] = [*_failures.get(key, []), time.monotonic()]


def _refuse_if_limited(keys: List[_Key]) -> Dict[_Key, int]:
    """Return how many recent failures there are. The caller holds _attempts."""
    global _tidied
    since = time.monotonic() - _WINDOW
    if _tidied < time.monotonic() - 60:
        _tidied = time.monotonic()
        for key in [key for key, times in _failures.items() if times[-1] < since]:
            del _failures[key]
    failed = {key: sum(when > since for when in _failures.get(key, [])) for key in keys}
    if any(failed[key] >= _LIMITS[key[0]] for key in keys):
        raise TooManyAttempts("Too many attempts. Wait 15 minutes and try again.")
    return failed


def find_by_name(username: str, asked_by: User) -> User:
    """Who to share with. Nobody gets a list of the people here, so wrong names are limited like passwords."""
    key = ("lookup", str(asked_by.id))
    with _attempts:
        _refuse_if_limited([key])
        with connect() as conn:
            row = conn.execute(_PEOPLE + "WHERE users.username = ? AND users.disabled = 0",
                               (username.strip()[:MAX_USERNAME + 1],)).fetchone()
        if not row:
            _failures[key] = [*_failures.get(key, []), time.monotonic()]
            raise AccountError("Nobody here has that username. Ask them how it is spelled.", "username")
    return _user(row)


# Checked when the username is unknown, so the answer takes as long either way
_NOBODY = _hasher.hash(secrets.token_hex())


def _device_mark(device: str, issued: str, user_id: int, password_hash: str) -> str:
    """Changes with the password, so a new password makes every browser unknown again."""
    signed = json.dumps(["device", device, issued, user_id, password_hash])
    return hmac.new(_request_secret(), signed.encode(), hashlib.sha256).hexdigest()


def device_cookie(user_id: int) -> str:
    """Shows that this browser signed in to this account before. It lets nobody in by itself."""
    with connect() as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    device, issued = secrets.token_hex(16), str(int(time.time()))
    return f"{device}.{issued}.{_device_mark(device, issued, user_id, row['password_hash'] if row else '')}"


def _known_device(cookie: str, row: sqlite3.Row) -> str:
    """Which browser this is, or nothing if it is not known, or not any more."""
    device, issued, mark = (cookie.split(".") + ["", "", ""])[:3]
    expected = _device_mark(device, issued, row["id"], row["password_hash"])
    if not hmac.compare_digest(mark.encode(), expected.encode()):
        return ""
    return device if int(issued) > time.time() - DEVICE_SECONDS else ""


def authenticate(username: str, password: str, address: str, device_cookie: str = "", rehash: bool = True) -> User:
    username = username.strip()
    with connect() as conn:
        row = conn.execute(_PEOPLE + "WHERE users.username = ?", (username[:MAX_USERNAME + 1],)).fetchone()
    # Someone else at the same address, such as behind the same proxy, can use up its guesses.
    # A browser that signed in to this account before has its own, so they cannot keep its owner out.
    # All such browsers of one account share a limit too, so collecting their marks does not help.
    device = _known_device(device_cookie, row) if row else ""
    keys = [("account", f"device|{device}"), ("known", str(row["id"]))] if device else _keys(username, address)
    with _attempt(keys):
        correct = _matches((row and row["password_hash"]) or _NOBODY, password)
        if not row or not correct or row["disabled"]:
            # What was typed stays out when nobody has that name: people enter their password there by mistake
            logger.warning("Sign-in refused from %s: %s", address, "unknown username" if not row else
                           f"wrong password for {row['username']}" if not correct else f"{row['username']} is disabled")
            raise AccountError("That username and password don't match.")
        if rehash and _hasher.check_needs_rehash(row["password_hash"]):
            with _slots:
                hashed = _hasher.hash(password)
            with connect() as conn:
                conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, row["id"]))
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
    logger.info("%s signed in", user.username)
    return token


def find_session(token: str) -> Optional[Tuple[User, Session]]:
    now = int(time.time())
    with connect() as conn:
        row = conn.execute(
            "SELECT user_id, token_hash, created_at AS started, last_seen FROM sessions WHERE token_hash = ?",
            (_hash_token(token),),
        ).fetchone()
        person = row and conn.execute(_PEOPLE + "WHERE users.id = ?", (row["user_id"],)).fetchone()
        if (not row or not person or person["disabled"] or row["last_seen"] < now - IDLE_SECONDS
                or row["started"] < now - MAX_SECONDS):
            return None
        if row["last_seen"] < now - 60:
            conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, row["token_hash"]))
    return _user(person), Session(row["token_hash"], row["started"], now)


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
