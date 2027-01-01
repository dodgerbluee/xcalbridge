"""Single sign-on with any number of OpenID Connect providers.

Authorization code flow with PKCE, state and nonce. A person is recognised by the provider,
its address and the subject it gives them, never by a matching name. When the name of
someone new matches an account, the password of that account connects the two.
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
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from urllib.parse import quote, urlencode, urlsplit

import httpx
import jwt

from database import connect, get_setting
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

NEW_SCOPES = "openid,profile,email"
_SCOPE = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")
UNREADABLE = "Its client secret can't be read any more. Press Edit and enter it again."
# A provider only vouches for the people who were connected at its current address
_CONNECTED = "connections JOIN providers ON providers.id = connections.provider_id AND providers.issuer = connections.issuer"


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
    scopes: str = NEW_SCOPES
    enabled: bool = True
    auto_join: bool = False
    # Changes whenever the provider does, which ends what was started before
    revision: str = ""
    id: int = 0  # 0 until it is saved
    slug: str = ""

    @property
    def callback(self) -> str:
        return self.app_url + CALLBACK


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _provider(row: sqlite3.Row, app_url: str) -> Provider:
    return Provider(
        name=row["name"], app_url=app_url, issuer=row["issuer"], client_id=row["client_id"],
        client_secret=vault.unseal(row["client_secret"], "sso") or "", scopes=row["scopes"],
        enabled=bool(row["enabled"]), auto_join=bool(row["auto_join"]), revision=row["revision"],
        id=row["id"], slug=row["slug"])


def app_url() -> str:
    """Where people open this app, which is the same for every provider. Nothing until there was one."""
    return get_setting("app_url") or ""


def list_providers() -> List[Provider]:
    """In the order they were added."""
    here = app_url()
    with connect() as conn:
        rows = conn.execute("SELECT * FROM providers ORDER BY id").fetchall()
    return [_provider(row, here) for row in rows]


def active_providers() -> List[Provider]:
    return [provider for provider in list_providers() if provider.enabled and provider.client_secret]


def get_provider(provider_id: int) -> Optional[Provider]:
    return next((provider for provider in list_providers() if provider.id == provider_id), None)


def _is_safe(url: str) -> bool:
    """HTTPS, or this same machine."""
    try:
        parts = urlsplit(url)
        return bool(parts.hostname) and (
            parts.scheme == "https"
            or (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")))
    except ValueError:
        return False


def _check_issuer(issuer: str) -> str:
    issuer = issuer.strip()
    if not _is_safe(issuer) or "?" in issuer or "#" in issuer:
        raise SsoError("Enter an address that starts with https://.", "issuer")
    return issuer


def check_app_url(url: str) -> str:
    url = url.strip().rstrip("/")
    try:
        parts = urlsplit(url)
        whole = parts.scheme in ("http", "https") and parts.hostname and not (parts.path or parts.query or parts.fragment)
    except ValueError:
        whole = False
    if not whole:
        raise SsoError("Enter the address you open this app with, such as https://calendars.example.com.", "app_url")
    return url


def _check_scopes(scopes: str) -> str:
    wanted = [scope for scope in re.split(r"[\s,]+", scopes) if scope]
    if len(scopes) > 500 or not all(_SCOPE.fullmatch(scope) for scope in wanted):
        raise SsoError("Enter scopes such as openid,profile,email.", "scopes")
    return ",".join(dict.fromkeys(wanted if "openid" in wanted else ["openid", *wanted]))


def _kept_secret(saved: Optional[Provider], issuer: str, client_id: str) -> str:
    """The saved secret, unless it would go to another address or for another client."""
    return saved.client_secret if saved and (saved.issuer, saved.client_id) == (issuer, client_id) else ""


def check(saved: Optional[Provider], app_url: str, name: str, issuer: str, client_id: str, client_secret: str,
          scopes: str, enabled: bool, auto_join: bool) -> Provider:
    """What was entered to add a provider or change a saved one, with its secret filled in where that was left blank."""
    name, client_id = " ".join(name.split()), client_id.strip()
    if not name or len(name) > 40 or not name.isprintable():
        raise SsoError("Enter a name of at most 40 characters.", "name")
    issuer = _check_issuer(issuer)
    if not client_id:
        raise SsoError("Fill this in.", "client_id")
    if not client_secret:
        client_secret = _kept_secret(saved, issuer, client_id)
        if not client_secret and saved and saved.client_secret:
            raise SsoError("Enter the secret again, because the address or client ID changed.", "client_secret")
        if not client_secret:
            raise SsoError("Fill this in.", "client_secret")
    return Provider(name, check_app_url(app_url), issuer, client_id, client_secret, _check_scopes(scopes),
                    enabled, auto_join, saved.revision if saved else "", saved.id if saved else 0)


def check_trial(saved: Optional[Provider], app_url: str, issuer: str, client_id: str, client_secret: str) -> Provider:
    """What was entered so far, to test it. Nothing but the address is needed."""
    issuer, client_id = _check_issuer(issuer), client_id.strip()
    return Provider("", check_app_url(app_url), issuer, client_id,
                    client_secret or _kept_secret(saved, issuer, client_id))


def gives_access(saved: Optional[Provider], provider: Provider) -> bool:
    """Whether saving this changes who can sign in. A new name, or turning it off, does not."""
    if not saved or (provider.enabled and not saved.enabled):
        return True
    return ((saved.issuer, saved.client_id, saved.client_secret)
            != (provider.issuer, provider.client_id, provider.client_secret))


def _new_slug(conn: sqlite3.Connection, name: str) -> str:
    """What tells it apart in links, made from its first name. It never changes."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "sso"
    slug, number = base, 1
    while conn.execute("SELECT 1 FROM providers WHERE slug = ?", (slug,)).fetchone():
        number += 1
        slug = f"{base}-{number}"
    return slug


def save(provider: Provider, admin: accounts.User) -> None:
    """Add it, or change the saved one if that is still the one this was based on."""
    if provider.enabled:
        found = test(provider)
        if found.works is False:
            raise SsoError(found.reason, found.field)
    columns = {"name": provider.name, "revision": secrets.token_hex(8), "enabled": int(provider.enabled),
               "auto_join": int(provider.auto_join), "issuer": provider.issuer, "client_id": provider.client_id,
               "client_secret": vault.seal(provider.client_secret, "sso"), "scopes": provider.scopes}
    try:
        with connect(immediate=True) as conn:
            if not provider.id:
                conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('app_url', ?)", (provider.app_url,))
                columns["slug"] = _new_slug(conn, provider.name)
                conn.execute(f"INSERT INTO providers ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
                             list(columns.values()))
                return
            with _keeping_own_way_in(conn, admin):
                changed = conn.execute(
                    f"UPDATE providers SET {', '.join(f'{name} = ?' for name in columns)} WHERE id = ? AND revision = ?",
                    [*columns.values(), provider.id, provider.revision]).rowcount
            if not changed:
                raise SsoError("This provider was changed or removed meanwhile. Close this, and look again.")
    except sqlite3.IntegrityError:
        raise SsoError("Another provider has that name.", "name") from None


def save_app_url(url: str) -> None:
    """Every provider sends people back to the new address, so whatever was started at the old one ends."""
    url = check_app_url(url)
    with connect(immediate=True) as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('app_url', ?)", (url,))
        for row in conn.execute("SELECT id FROM providers").fetchall():
            conn.execute("UPDATE providers SET revision = ? WHERE id = ?", (secrets.token_hex(8), row["id"]))


# ---------------------------------------------------------------------------
# Who is connected
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Connection:
    provider_id: int
    name: str
    enabled: bool
    connected_at: Optional[str]  # unknown for some from earlier versions
    last_used: Optional[str]


def connections(user_id: int) -> List[Connection]:
    with connect() as conn:
        rows = conn.execute(f"SELECT connections.*, providers.name, providers.enabled FROM {_CONNECTED} "
                            "WHERE connections.user_id = ? ORDER BY providers.id", (user_id,)).fetchall()
    return [Connection(row["provider_id"], row["name"], bool(row["enabled"]), row["connected_at"], row["last_used"])
            for row in rows]


def _without_a_way_in(conn: sqlite3.Connection, without: int = 0) -> Set[int]:
    """Accounts that have neither a password nor a provider that works, not counting the one that goes."""
    usable = {row["id"] for row in conn.execute("SELECT id, client_secret FROM providers WHERE enabled = 1")
              if vault.unseal(row["client_secret"], "sso")} - {without}
    reached = {row["user_id"] for row in conn.execute(f"SELECT user_id, provider_id FROM {_CONNECTED}")
               if row["provider_id"] in usable}
    return {row["id"] for row in conn.execute("SELECT id FROM users WHERE password_hash = ''")} - reached


@contextmanager
def _keeping_own_way_in(conn: sqlite3.Connection, admin: accounts.User) -> Iterator[None]:
    """Refuse a change that takes away the only way in of the admin who makes it."""
    before = _without_a_way_in(conn)
    yield
    if admin.id in _without_a_way_in(conn) - before:
        raise SsoError("You have no password, so this is your only way to sign in. "
                       "Ask another instance admin to set a password for you first.")


def removal(provider_id: int) -> Tuple[int, int]:
    """How many people are connected to it, and how many of them have no other way to sign in."""
    with connect() as conn:
        connected = {row["user_id"] for row in conn.execute(
            f"SELECT connections.user_id FROM {_CONNECTED} WHERE providers.id = ?", (provider_id,))}
        return len(connected), len(connected & _without_a_way_in(conn, without=provider_id))


def remove(provider_id: int, admin: accounts.User) -> int:
    """Remove it with everyone's connection to it, and whatever is half-finished. Returns how many were connected.

    The database deletes what belongs to it. An answer still on its way finds no provider with its number,
    which is never used again. Whoever an admin deleted stays blocked, should the provider come back.
    """
    with connect(immediate=True) as conn:
        connected = conn.execute("SELECT COUNT(*) FROM connections WHERE provider_id = ?", (provider_id,)).fetchone()[0]
        with _keeping_own_way_in(conn, admin):
            if not conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,)).rowcount:
                raise SsoError("That provider was already removed.")
    return connected


def disconnect(user_id: int, provider_id: int, by_admin: bool = False) -> None:
    """Disconnect someone from one provider. Their password must be able to let them in afterwards.

    When an admin does it, they are signed out everywhere, and no browser counts as known to them any more.
    """
    with connect(immediate=True) as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row or not row["password_hash"]:
            raise UserError("Single sign-on is the only way into this account. Set a password first.")
        if not conn.execute("DELETE FROM connections WHERE user_id = ? AND provider_id = ?", (user_id, provider_id)).rowcount:
            raise UserError("It is not connected any more.")
        conn.execute("DELETE FROM pending_links WHERE user_id = ?", (user_id,))
        if by_admin:
            conn.execute("UPDATE users SET device_epoch = device_epoch + 1 WHERE id = ?", (user_id,))
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def _check_unchanged(conn: sqlite3.Connection, provider: Provider) -> None:
    """In the transaction that lets someone in: the provider may have gone while it was answering."""
    if not conn.execute("SELECT 1 FROM providers WHERE id = ? AND revision = ? AND enabled = 1",
                        (provider.id, provider.revision)).fetchone():
        raise SsoError("The settings changed while someone was signing in.")


def _connect(conn: sqlite3.Connection, provider_id: int, issuer: str, subject: str, user_id: int, used: bool) -> None:
    """Replaces what this account had at the provider. The caller checked that nobody else has this subject."""
    conn.execute("INSERT OR REPLACE INTO connections (provider_id, user_id, issuer, subject, connected_at, last_used) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (provider_id, user_id, issuer, subject, _now(), _now() if used else None))
    conn.execute("DELETE FROM blocked_identities WHERE issuer = ? AND subject = ?", (issuer, subject))


# ---------------------------------------------------------------------------
# Talking to the provider
# ---------------------------------------------------------------------------

def _ask(method: str, url: str, any_answer: bool = False, **kwargs: Any) -> Tuple[int, Dict[str, Any]]:
    """Send a request and return the status and the JSON object in the answer. Redirects are never followed.

    With `any_answer`, one that is not a JSON object counts as an empty one.
    """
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
        if any_answer:
            return status, {}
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
        for address in [address for address, (ends, _) in _found.items() if ends <= time.monotonic()]:
            del _found[address]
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
    return _ask("POST", about["token_endpoint"], any_answer=True, data=form, **headers)


@dataclass(frozen=True)
class Tested:
    works: Optional[bool]  # nothing when it could not be told
    reason: str = ""
    field: Optional[str] = None


def test(provider: Provider) -> Tested:
    """Say what is wrong with these settings, as far as that shows without a person signing in."""
    try:
        about = _discover(provider.issuer, fresh=True)
        _keys(about)
        if not provider.client_id or not provider.client_secret:
            return Tested(None, "The address works. Enter the client ID and secret to check those too.")
        # A made-up code is always refused. The reason tells whether the client ID and secret were right.
        status, answer = _exchange(provider, about, "test", secrets.token_urlsafe(48))
    except SsoError as exc:
        return Tested(False, str(exc), exc.field)
    error = str(answer.get("error") or "")
    if error == "invalid_grant":
        return Tested(True)
    if status == 401 or error in ("invalid_client", "unauthorized_client"):
        return Tested(False, "The provider does not accept this client ID and secret.", "client_secret")
    if error:
        # SsoError cleans up what it quotes
        return Tested(None, str(SsoError("The address works, but the client ID and secret could not be checked. "
                                         f"The provider answered “{error[:60]}”.")))
    if status == 200:
        return Tested(False, "The provider accepted a code that does not exist, so something is wrong with it.")
    return Tested(False, f"The provider's token address gave an answer that makes no sense, with status {status}.")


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
        "scope": " ".join(provider.scopes.split(",")), "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if link_session:
        query["prompt"] = "login"
    cookie = vault.seal(json.dumps({
        "state": state, "nonce": nonce, "verifier": verifier, "provider": provider.id, "revision": provider.revision,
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


def started_with(attempt: Dict[str, Any]) -> Provider:
    """The provider this attempt was started with. Only its answer can finish it."""
    if not attempt:
        raise SsoError("The answer does not belong to a sign-in that this browser started.")
    provider = next((provider for provider in active_providers() if provider.id == attempt.get("provider")), None)
    if not provider:
        raise SsoError("The provider was turned off or removed while someone was signing in.")
    return provider


def finish(provider: Provider, attempt: Dict[str, Any], state: str, code: str, error: str, issuer: str = "") -> Claims:
    """Check what the provider sent back, and return who signed in."""
    if not hmac.compare_digest(str(attempt["state"]).encode(), state.encode()):
        raise SsoError("The answer does not belong to a sign-in that this browser started.")
    if attempt["revision"] != provider.revision:
        raise SsoError("The settings changed while someone was signing in.")
    if issuer and issuer != provider.issuer:
        raise SsoError(f"The answer comes from {issuer[:200]}, but the sign-in was started with {provider.issuer}.")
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
    who = (provider.id, provider.issuer, claims.subject)
    with connect(immediate=True) as conn:
        _check_unchanged(conn, provider)
        row = conn.execute("SELECT user_id FROM connections WHERE provider_id = ? AND issuer = ? AND subject = ?", who).fetchone()
        blocked = conn.execute("SELECT 1 FROM blocked_identities WHERE issuer = ? AND subject = ?", who[1:]).fetchone()
        same_name = None if row else conn.execute(
            "SELECT users.*, connections.subject FROM users LEFT JOIN connections ON connections.user_id = users.id "
            "AND connections.provider_id = ? AND connections.issuer = ? WHERE users.username = ?",
            (provider.id, provider.issuer, wanted)).fetchone()
        if row:
            user_id = row["user_id"]
            conn.execute("UPDATE connections SET last_used = ? WHERE provider_id = ? AND user_id = ? "
                         "AND (SELECT disabled FROM users WHERE id = user_id) = 0", (_now(), provider.id, user_id))
        elif same_name:
            if same_name["disabled"] or not same_name["password_hash"] or same_name["subject"] is not None:
                raise AskAdmin
            token = _wait_for_password(conn, provider, claims, same_name["id"], next_page)
        elif provider.auto_join and not blocked:
            user_id = _add_person(conn, claims, wanted)
            _connect(conn, *who, user_id, used=True)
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


def link(provider: Provider, claims: Claims, user_id: int, session: str) -> bool:
    """Connect the person to the account that is signed in with this session. False if another account has them."""
    who = (provider.id, provider.issuer, claims.subject)
    with connect(immediate=True) as conn:
        _check_unchanged(conn, provider)
        if not conn.execute("SELECT 1 FROM sessions WHERE token_hash = ? AND user_id = ?", (session, user_id)).fetchone():
            raise SsoError("The person who asked to connect is not signed in any more.")
        row = conn.execute("SELECT user_id FROM connections WHERE provider_id = ? AND issuer = ? AND subject = ?", who).fetchone()
        if row:
            return row["user_id"] == user_id
        _connect(conn, *who, user_id, used=False)
    logger.info("%s was connected", provider.name)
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
    conn.execute("DELETE FROM pending_links WHERE ends <= ? OR (provider_id = ? AND issuer = ? AND subject = ?)",
                 (int(time.time()), provider.id, provider.issuer, claims.subject))
    conn.execute(
        "INSERT INTO pending_links (token_hash, provider_id, issuer, subject, user_id, revision, next, ends) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_hash(token), provider.id, provider.issuer, claims.subject, user_id, provider.revision, next_page,
         int(time.time()) + COOKIE_SECONDS))
    return token


_OPEN_LINK = (
    "FROM pending_links JOIN users ON users.id = pending_links.user_id "
    "JOIN providers ON providers.id = pending_links.provider_id AND providers.enabled = 1 "
    "AND providers.issuer = pending_links.issuer AND providers.revision = pending_links.revision "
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
        who = (row["provider_id"], row["issuer"], row["subject"])
        # Another connection at this address, of the account or of the person. One to another provider does not matter.
        if conn.execute("SELECT 1 FROM connections WHERE provider_id = ? AND issuer = ? AND (subject = ? OR user_id = ?)",
                        (*who, user_id)).fetchone():
            return False
        _connect(conn, *who, user_id, used=True)
    logger.info("Single sign-on was connected with the password of the account")
    return True


def cancel_pending(token: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM pending_links WHERE token_hash = ?", (_hash(token),))
