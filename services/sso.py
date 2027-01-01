"""Single sign-on with any OpenID Connect provider.

Authorization code flow with PKCE, state and nonce. A person is recognised by the
provider's address and the subject it gives them, never by a matching name. When the name
of someone new matches an account, the password of that account connects the two.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode, urlsplit

import httpx
import jwt

from database import connect
from services import accounts, vault
from services.errors import UserError
from services.fetch import CheckedTransport, FetchError

logger = logging.getLogger(__name__)

CALLBACK = "/sign-in/sso/callback"
COOKIE = "xcalbridge_sso"
COOKIE_PATH = "/sign-in/sso"
COOKIE_SECONDS = 600
CONNECT = "/sign-in/sso/connect"
CONNECT_COOKIE = "xcalbridge_connect"

# Only signatures made with the provider's own private key
_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
_MAX_ANSWER = 1024 * 1024
_CLOCK_DRIFT = 60


class SsoError(UserError):
    """Why single sign-on did not work. For admins and the log, not for whoever is signing in."""

    def __init__(self, message: str, field: Optional[str] = None) -> None:
        # It may quote the provider or the visitor, who must not be able to write log lines of their own
        super().__init__("".join(letter if letter.isprintable() else " " for letter in message), field)


class NotConnected(Exception):
    pass


class Disabled(Exception):
    pass


class AskAdmin(Exception):
    """An account has this person's name, and no password could connect it."""


class NameTaken(Exception):
    """An account has this person's name. Its password connects it, with this token to continue."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self.token = token


@dataclass(frozen=True)
class Provider:
    name: str
    app_url: str
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    enabled: bool = True
    auto_join: bool = False
    revision: str = ""

    @property
    def callback(self) -> str:
        return self.app_url + CALLBACK


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def get_provider() -> Optional[Provider]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM sso WHERE id = 1").fetchone()
    if not row:
        return None
    return Provider(
        name=row["name"], app_url=row["app_url"], issuer=row["issuer"], client_id=row["client_id"],
        client_secret=vault.unseal(row["client_secret"], "sso") or "",
        enabled=bool(row["enabled"]), auto_join=bool(row["auto_join"]), revision=row["revision"])


def active_provider() -> Optional[Provider]:
    provider = get_provider()
    return provider if provider and provider.enabled and provider.client_secret else None


def _is_safe(url: str) -> bool:
    """HTTPS, or this same machine."""
    try:
        parts = urlsplit(url)
        return bool(parts.hostname) and (
            parts.scheme == "https"
            or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")))
    except ValueError:
        return False


def check(name: str, app_url: str, issuer: str, client_id: str, client_secret: str,
          enabled: bool, auto_join: bool) -> Provider:
    """What was entered, with the saved secret filled in where it was left blank."""
    name, issuer, client_id = " ".join(name.split()), issuer.strip(), client_id.strip()
    app_url = app_url.strip().rstrip("/")
    if not name or len(name) > 40:
        raise SsoError("Enter a name of at most 40 characters.", "name")
    if not _is_safe(issuer) or "?" in issuer or "#" in issuer:
        raise SsoError("Enter an address that starts with https://.", "issuer")
    if not client_id:
        raise SsoError("Fill this in.", "client_id")
    try:
        parts = urlsplit(app_url)
        whole = parts.scheme in ("http", "https") and parts.hostname and not (parts.path or parts.query or parts.fragment)
    except ValueError:
        whole = False
    if not whole:
        raise SsoError("Enter the address you open this app with, such as https://calendars.example.com.", "app_url")
    if not client_secret:
        saved = get_provider()
        if not saved or not saved.client_secret:
            raise SsoError("Fill this in.", "client_secret")
        if (saved.issuer, saved.client_id) != (issuer, client_id):
            raise SsoError("Enter the secret again, because the issuer or client ID changed.", "client_secret")
        client_secret = saved.client_secret
    return Provider(name, app_url, issuer, client_id, client_secret, enabled, auto_join)


def gives_access(provider: Provider) -> bool:
    """Whether saving this changes who can sign in. A new name, or turning it off, does not."""
    saved = get_provider()
    if not saved or (provider.enabled and not saved.enabled):
        return True
    return ((saved.app_url, saved.issuer, saved.client_id, saved.client_secret)
            != (provider.app_url, provider.issuer, provider.client_id, provider.client_secret))


def save(provider: Provider) -> None:
    if provider.enabled:
        test(provider)
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO sso (id, revision, enabled, auto_join, name, app_url, issuer, client_id, client_secret) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (secrets.token_hex(8), int(provider.enabled), int(provider.auto_join), provider.name, provider.app_url,
             provider.issuer, provider.client_id, vault.seal(provider.client_secret, "sso")))


def remove() -> None:
    with connect() as conn:
        conn.execute("DELETE FROM sso")


# ---------------------------------------------------------------------------
# Talking to the provider
# ---------------------------------------------------------------------------

def _ask(method: str, url: str, **kwargs: Any) -> Tuple[int, Dict[str, Any]]:
    """Send a request and return the status and the JSON object in the answer."""
    host = urlsplit(url).hostname
    data = bytearray()
    try:
        with httpx.Client(transport=CheckedTransport(allow_private=True), timeout=10.0) as client, \
                client.stream(method, url, headers={"Accept": "application/json"}, **kwargs) as response:
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > _MAX_ANSWER:
                    raise SsoError(f"{host} sent an answer that is far too long.")
            status = response.status_code
    except FetchError as exc:
        raise SsoError(str(exc)) from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise SsoError(f"{host} could not be reached: {exc or type(exc).__name__}") from None
    try:
        answer = json.loads(bytes(data))
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise SsoError(f"{host} did not answer as a sign-in provider (status {status}). Check the issuer address.")
    return status, answer


_found: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_found_lock = threading.Lock()


def _discover(issuer: str, fresh: bool = False) -> Dict[str, Any]:
    with _found_lock:
        kept = _found.get(issuer)
    if kept and not fresh and kept[0] > time.monotonic():
        return kept[1]
    status, about = _ask("GET", issuer.rstrip("/") + "/.well-known/openid-configuration")
    if status != 200:
        raise SsoError(f"The provider answered with error {status}. Check the issuer address.")
    if about.get("issuer") != issuer:
        raise SsoError(f"The provider calls itself {str(about.get('issuer'))[:200]}. Enter exactly that as the issuer.", "issuer")
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(about.get(name), str) or not _is_safe(about[name]):
            raise SsoError(f"The provider's {name} is missing or does not start with https://.")
    with _found_lock:
        _found.clear()
        _found[issuer] = (time.monotonic() + 300, about)
    return about


def _keys(about: Dict[str, Any]) -> List[jwt.PyJWK]:
    status, answer = _ask("GET", about["jwks_uri"])
    try:
        keys = jwt.PyJWKSet.from_dict(answer).keys
    except jwt.PyJWTError:
        keys = []
    usable = [key for key in keys if key.algorithm_name in _ALGORITHMS and key.public_key_use in (None, "sig")]
    if status != 200 or not usable:
        raise SsoError("The provider has no usable signing key. In Authentik, choose a signing key for this provider.")
    return usable


def _exchange(provider: Provider, about: Dict[str, Any], code: str, verifier: str) -> Tuple[int, Dict[str, Any]]:
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": provider.callback, "code_verifier": verifier}
    headers: Dict[str, Any] = {}
    if "client_secret_basic" in (about.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]):
        headers["auth"] = httpx.BasicAuth(quote(provider.client_id, safe=""), quote(provider.client_secret, safe=""))
    else:
        form.update(client_id=provider.client_id, client_secret=provider.client_secret)
    return _ask("POST", about["token_endpoint"], data=form, **headers)


def test(provider: Provider) -> None:
    """Say what is wrong with these settings, as far as that shows without a person signing in."""
    about = _discover(provider.issuer, fresh=True)
    _keys(about)
    # A made-up code is always refused. The reason tells whether the client ID and secret were right.
    status, answer = _exchange(provider, about, "test", secrets.token_urlsafe(48))
    if status == 401 or answer.get("error") in ("invalid_client", "unauthorized_client"):
        raise SsoError("The provider did not accept the client ID and secret.", "client_secret")


# ---------------------------------------------------------------------------
# One sign-in
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Claims:
    subject: str
    username: str
    name: str


def begin(provider: Provider, next_page: str = "/", link_session: str = "") -> Tuple[str, str]:
    """Return the provider's page to send the person to, and the cookie that remembers this attempt."""
    about = _discover(provider.issuer)
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = {
        "response_type": "code", "client_id": provider.client_id, "redirect_uri": provider.callback,
        "scope": "openid profile", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if link_session:
        query["prompt"] = "login"
    cookie = vault.seal(json.dumps({
        "state": state, "nonce": nonce, "verifier": verifier, "revision": provider.revision,
        "next": next_page, "link": link_session, "ends": int(time.time()) + COOKIE_SECONDS,
    }), "sso-attempt")
    page = about["authorization_endpoint"]
    return page + ("&" if "?" in page else "?") + urlencode(query), cookie


def read_attempt(cookie: str) -> Dict[str, Any]:
    """What `begin` put in the cookie, or nothing if it is missing, changed or too old."""
    try:
        attempt = json.loads(vault.unseal(cookie, "sso-attempt") or "{}")
    except ValueError:
        return {}
    return attempt if attempt.get("ends", 0) > time.time() else {}


def _verify(provider: Provider, about: Dict[str, Any], token: str, nonce: str) -> Dict[str, Any]:
    keys = _keys(about)
    try:
        key_id = jwt.get_unverified_header(token).get("kid")
        matching = [key for key in keys if key.key_id == key_id] if key_id else keys
        if len(matching) != 1:
            raise SsoError("The provider signed with a key it does not publish.")
        claims = jwt.decode(
            token, matching[0], algorithms=[matching[0].algorithm_name], audience=provider.client_id,
            issuer=provider.issuer, leeway=_CLOCK_DRIFT, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except jwt.PyJWTError as exc:
        raise SsoError(f"The provider's answer was refused: {exc}") from None
    audience = claims["aud"]
    if claims.get("azp", provider.client_id) != provider.client_id or (
            isinstance(audience, list) and len(audience) > 1 and "azp" not in claims):
        raise SsoError("The provider's answer was refused: it was made for another app.")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        raise SsoError("The provider's answer was refused: it belongs to another sign-in.")
    if not claims["sub"].strip():
        raise SsoError("The provider's answer was refused: it does not say who signed in.")
    return claims


def finish(provider: Provider, attempt: Dict[str, Any], state: str, code: str, error: str) -> Claims:
    """Check what the provider sent back, and return who signed in."""
    if not attempt or not hmac.compare_digest(str(attempt["state"]).encode(), state.encode()):
        raise SsoError("The answer does not belong to a sign-in that this browser started.")
    if attempt["revision"] != provider.revision:
        raise SsoError("The settings changed while someone was signing in.")
    if error or not code:
        raise SsoError(f"The provider answered: {error[:100] or 'no code'}")
    about = _discover(provider.issuer)
    status, answer = _exchange(provider, about, code, attempt["verifier"])
    token = answer.get("id_token")
    if status != 200 or not isinstance(token, str):
        raise SsoError(f"The provider refused the code: {str(answer.get('error', status))[:100]}")
    claims = _verify(provider, about, token, attempt["nonce"])
    return Claims(claims["sub"], str(claims.get("preferred_username") or ""), str(claims.get("name") or ""))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sign_in(provider: Provider, claims: Claims, next_page: str = "/") -> accounts.User:
    """The account connected to this person, or a new one if the provider may add people.

    An account that already has their name is never connected by itself, and nobody gets a second one beside it.
    """
    wanted = _username(claims)
    token = ""
    who = (provider.issuer, claims.subject)
    with connect(immediate=True) as conn:
        row = conn.execute("SELECT user_id FROM identities WHERE issuer = ? AND subject = ?", who).fetchone()
        blocked = conn.execute("SELECT 1 FROM blocked_identities WHERE issuer = ? AND subject = ?", who).fetchone()
        same_name = None if row else conn.execute(
            "SELECT users.*, identities.subject FROM users LEFT JOIN identities ON identities.user_id = users.id "
            "WHERE users.username = ?", (wanted,)).fetchone()
        if row:
            user_id = row["user_id"]
        elif same_name:
            if same_name["disabled"] or not same_name["password_hash"] or same_name["subject"] is not None:
                raise AskAdmin
            token = _wait_for_password(conn, provider, claims, same_name["id"], next_page)
        elif provider.auto_join and not blocked:
            user_id = _add_person(conn, claims, wanted)
            conn.execute("INSERT INTO identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
                         (*who, user_id, _now()))
        else:
            raise NotConnected
    if token:  # after the transaction, or it would be undone
        raise NameTaken(token)
    user = accounts.get_user(user_id)
    if not user:
        raise NotConnected
    if user.disabled:
        raise Disabled
    return user


def _username(claims: Claims) -> str:
    """The username this person has or would get here. Empty if the provider gave no name that can be one."""
    return re.sub(r"[^A-Za-z0-9._@-]", "", claims.username or claims.name).lstrip("._@-")[:accounts.MAX_USERNAME]


def _add_person(conn: sqlite3.Connection, claims: Claims, username: str) -> int:
    username = username or f"user-{secrets.token_hex(4)}"
    name = " ".join(claims.name.split())[:100] or username
    added = conn.execute("INSERT INTO users (username, name, password_hash, created_at) VALUES (?, ?, '', ?)",
                         (username, name, _now())).lastrowid
    logger.info("Single sign-on added the user %s", username)
    return added or 0


def link(provider: Provider, claims: Claims, user_id: int) -> bool:
    """Connect the person to an account they are signed in to. False if another account has it."""
    who = (provider.issuer, claims.subject)
    with connect(immediate=True) as conn:
        row = conn.execute("SELECT user_id FROM identities WHERE issuer = ? AND subject = ?", who).fetchone()
        if row:
            return row["user_id"] == user_id
        conn.execute("INSERT OR REPLACE INTO identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)",
                     (*who, user_id, _now()))
        conn.execute("DELETE FROM blocked_identities WHERE issuer = ? AND subject = ?", who)
    logger.info("Single sign-on was connected")
    return True


# ---------------------------------------------------------------------------
# Connecting an account that has the same name
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PendingLink:
    user_id: int
    username: str
    next_page: str


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _wait_for_password(conn: sqlite3.Connection, provider: Provider, claims: Claims, user_id: int, next_page: str) -> str:
    """Remember who the provider let in, and return the token for this browser's cookie. Only its hash is stored.

    The database drops these when the account's name, password, role or enabled state changes,
    and when the provider does. See the triggers in database.py.
    """
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM pending_links WHERE ends <= ? OR (issuer = ? AND subject = ?)",
                 (int(time.time()), provider.issuer, claims.subject))
    conn.execute(
        "INSERT INTO pending_links (token_hash, issuer, subject, user_id, revision, next, ends) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_hash(token), provider.issuer, claims.subject, user_id, provider.revision, next_page, int(time.time()) + COOKIE_SECONDS))
    return token


_OPEN_LINK = (
    "FROM pending_links JOIN users ON users.id = pending_links.user_id "
    "JOIN sso ON sso.enabled = 1 AND sso.issuer = pending_links.issuer AND sso.revision = pending_links.revision "
    "WHERE pending_links.token_hash = ? AND pending_links.ends > ? AND users.disabled = 0"
)


def pending_link(token: str) -> Optional[PendingLink]:
    with connect() as conn:
        row = conn.execute(f"SELECT pending_links.*, users.username {_OPEN_LINK}", (_hash(token), int(time.time()))).fetchone()
    return PendingLink(row["user_id"], row["username"], row["next"]) if row else None


def connect_pending(token: str, user_id: int) -> bool:
    """Connect the two, after the account's password was given. Works once. False if it is too late.

    This also lets in someone whose earlier account an admin deleted: the password shows whose account this is.
    """
    with connect(immediate=True) as conn:
        row = conn.execute(f"SELECT pending_links.* {_OPEN_LINK}", (_hash(token), int(time.time()))).fetchone()
        if not row or row["user_id"] != user_id:
            return False
        conn.execute("DELETE FROM pending_links WHERE token_hash = ?", (row["token_hash"],))
        who = (row["issuer"], row["subject"])
        if conn.execute("SELECT 1 FROM identities WHERE (issuer = ? AND subject = ?) OR user_id = ?", (*who, user_id)).fetchone():
            return False
        conn.execute("INSERT INTO identities (issuer, subject, user_id, created_at) VALUES (?, ?, ?, ?)", (*who, user_id, _now()))
        conn.execute("DELETE FROM blocked_identities WHERE issuer = ? AND subject = ?", who)
    logger.info("Single sign-on was connected with the password of the account")
    return True


def cancel_pending(token: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM pending_links WHERE token_hash = ?", (_hash(token),))
