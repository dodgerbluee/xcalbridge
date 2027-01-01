"""Single sign-on, against a small provider that can be told to answer wrongly."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
from argon2 import PasswordHasher
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

# First, because it points the app at a temporary folder
from tests.base import PASSWORD, AppTest

import main
from config import DATA_DIR
from database import connect, init_db
from services import accounts, logs, sso, vault

APP = "http://testserver"
SECRET = "a/secret:with+signs"
GOOD, OTHER = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))


class _Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        idp = self.server
        if self.path == "/app/.well-known/openid-configuration":
            self.answer({"issuer": idp.issuer, "authorization_endpoint": idp.base + "/authorize",
                         "token_endpoint": idp.base + "/token", "jwks_uri": idp.base + "/keys", **idp.about})
        elif self.path == "/keys":
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(GOOD.public_key()))
            self.answer({"keys": [{**key, "kid": "one", "use": "sig", "alg": "RS256"}] if idp.has_key else []})
        else:
            self.answer({}, 404)

    def do_POST(self):
        idp = self.server
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        who = base64.b64decode(self.headers.get("Authorization", "Basic ").split(" ")[1]).decode().partition(":")
        if (unquote(who[0]), unquote(who[2])) != ("calendars", SECRET):
            return self.answer({"error": "invalid_client"}, 401)
        asked = idp.codes.pop(form["code"], None)  # each code works once
        proof = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if not asked or asked["code_challenge"] != proof or asked["redirect_uri"] != form["redirect_uri"]:
            return self.answer({"error": "invalid_grant"}, 400)
        now = int(time.time())
        claims = {"iss": idp.issuer, "aud": "calendars", "sub": idp.subject, "nonce": asked["nonce"], "iat": now,
                  "exp": now + 300, "preferred_username": idp.username, "name": "Robin Reed", **idp.claims}
        claims = {name: value for name, value in claims.items() if value is not None}
        self.answer({"access_token": "x", "token_type": "Bearer", "id_token": idp.sign(claims)})


class SsoTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()
        idp = self.idp = ThreadingTCPServer(("127.0.0.1", 0), _Provider)
        idp.base = f"http://localhost:{idp.server_address[1]}"
        idp.issuer = idp.base + "/app"
        idp.about, idp.claims, idp.codes = {}, {}, {}
        idp.has_key, idp.subject, idp.username = True, "person-1", "robin"
        idp.sign = lambda claims: jwt.encode(claims, GOOD, "RS256", {"kid": "one"})
        threading.Thread(target=idp.serve_forever, daemon=True).start()
        self.addCleanup(idp.server_close)
        self.addCleanup(idp.shutdown)

    # -- helpers ---------------------------------------------------------

    def configure(self, path="/admin/sign-in/sso", **changes):
        data = {"name": "Example ID", "app_url": APP, "issuer": self.idp.issuer, "client_id": "calendars",
                "client_secret": SECRET, "enabled": "true", "current_password": PASSWORD, **changes}
        return self.send("POST", path, data=data)

    def set_up(self, **changes):
        answer = self.configure(**changes)
        self.assertEqual(answer.status_code, 200, answer.text)

    def start(self, client, path="/sign-in/sso", **kwargs):
        answer = self.send("POST", path, client, **kwargs)
        self.assertEqual(answer.status_code, 200, answer.text)
        return {k: v[0] for k, v in parse_qs(urlsplit(answer.json()["goto"]).query).items()}

    def back(self, client, asked, **changes):
        """The provider let the person in, and sends the browser back. Returns where the app sends it next."""
        code = secrets.token_hex(8)
        self.idp.codes[code] = asked
        answer = client.get(sso.CALLBACK, params={"state": asked["state"], "code": code, **changes}, follow_redirects=False)
        self.assertEqual(answer.status_code, 303, answer.text)
        return answer.headers["location"]

    def go(self, client=None, **changes):
        client = client or TestClient(main.app)
        return self.back(client, self.start(client), **changes)

    def connect_robin(self):
        asked = self.start(self.client, "/settings/account/sso", data={"current_password": PASSWORD})
        self.assertEqual(asked["prompt"], "login")
        self.assertEqual(self.back(self.client, asked), "/settings/account?sso=connected")

    def last_warning(self):
        return next(entry["message"] for entry in logs.recent("warnings") if not entry["message"].startswith("Refused "))

    def is_in(self, client):
        return client.get("/api/sources").status_code == 200

    # -- signing in --------------------------------------------------------

    def test_is_off_until_configured(self):
        self.assertNotIn('id="sso"', TestClient(main.app).get("/sign-in").text)
        self.assertEqual(self.send("POST", "/sign-in/sso", TestClient(main.app)).status_code, 400)
        self.assertEqual(self.go_without_start(), "/sign-in?sso=failed")
        self.set_up(enabled="")
        self.assertEqual(self.send("POST", "/sign-in/sso", TestClient(main.app)).status_code, 400)
        self.set_up()
        self.assertIn("Sign in with Example ID", TestClient(main.app).get("/sign-in").text)

    def go_without_start(self):
        return TestClient(main.app).get(sso.CALLBACK + "?state=a&code=b", follow_redirects=False).headers["location"]

    def test_connect_then_sign_in(self):
        self.set_up()
        self.connect_robin()
        person = TestClient(main.app)
        asked = self.start(person, "/sign-in/sso?next=/settings/data")
        self.assertEqual((asked["response_type"], asked["code_challenge_method"]), ("code", "S256"))
        self.assertEqual(asked["redirect_uri"], APP + sso.CALLBACK)
        self.assertEqual(self.back(person, asked), "/settings/data")
        self.assertIn("Robin", person.get("/settings/account").text)
        self.assertEqual(len(accounts.list_users()), 1)

    def test_a_password_works_beside_it(self):
        self.set_up()
        self.connect_robin()
        self.signed_in("robin")
        self.idp.shutdown()
        self.idp.server_close()
        sso._found.clear()
        self.assertIn("Use your password", self.send("POST", "/sign-in/sso", TestClient(main.app)).json()["detail"])
        self.signed_in("robin")

    def test_wrong_answers_are_refused(self):
        self.set_up(auto_join="true")
        self.idp.username = "casey"
        now = int(time.time())
        cases = {
            "issuer": {"iss": "https://other.example.com"}, "no issuer": {"iss": None},
            "audience": {"aud": "another-app"}, "no audience": {"aud": None},
            "shared audience": {"aud": ["calendars", "another-app"]}, "made for another": {"azp": "another-app"},
            "nonce": {"nonce": "guess"}, "no nonce": {"nonce": None},
            "expired": {"iat": now - 900, "exp": now - 600}, "no expiry": {"exp": None}, "from the future": {"iat": now + 600},
            "no subject": {"sub": None}, "empty subject": {"sub": " "},
        }
        reasons = {"issuer": "Invalid issuer", "audience": "Audience doesn't match", "expired": "has expired",
                   "nonce": "belongs to another sign-in", "made for another": "made for another app"}
        for name, claims in cases.items():
            with self.subTest(name):
                self.idp.claims = claims
                person = TestClient(main.app)
                self.assertEqual(self.go(person), "/sign-in?sso=failed")
                self.assertFalse(self.is_in(person))
                self.assertIn(reasons.get(name, "refused"), self.last_warning())
        self.assertEqual(len(accounts.list_users()), 1)
        self.idp.claims = {}
        self.assertEqual(self.go(), "/")

    def test_wrong_signatures_are_refused(self):
        self.set_up(auto_join="true")
        public = GOOD.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)

        def confused(claims):
            """What a forger can make: signed with the public key, as if it were a shared secret."""
            parts = [base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=")
                     for part in ({"alg": "HS256", "kid": "one"}, claims)]
            mark = hmac.digest(public, b".".join(parts), "sha256")
            return b".".join([*parts, base64.urlsafe_b64encode(mark).rstrip(b"=")]).decode()

        signers = {
            "another key": lambda claims: jwt.encode(claims, OTHER, "RS256", {"kid": "one"}),
            "unknown key": lambda claims: jwt.encode(claims, OTHER, "RS256", {"kid": "two"}),
            "unsigned": lambda claims: jwt.encode(claims, None, "none", {"kid": "one"}),
            "client secret": lambda claims: jwt.encode(claims, SECRET * 2, "HS256", {"kid": "one"}),
            "public key as a secret": confused,
            "not a token": lambda claims: "nonsense",
        }
        for name, sign in signers.items():
            with self.subTest(name):
                self.idp.sign = sign
                self.assertEqual(self.go(), "/sign-in?sso=failed")
        self.assertEqual(len(accounts.list_users()), 1)

    def test_an_answer_belongs_to_one_browser_and_one_attempt(self):
        self.set_up(auto_join="true")
        self.assertEqual(self.go(state="guess"), "/sign-in?sso=failed")
        self.assertIn("does not belong to a sign-in", self.last_warning())
        self.assertEqual(self.go(state=""), "/sign-in?sso=failed")
        self.assertEqual(self.go(code=""), "/sign-in?sso=failed")
        self.assertEqual(self.go(error="access_denied"), "/sign-in?sso=failed")
        started = TestClient(main.app)
        asked = self.start(started)
        self.assertEqual(self.back(TestClient(main.app), asked), "/sign-in?sso=failed")
        self.assertEqual(self.back(started, {**asked, "code_challenge": "guess"}), "/sign-in?sso=failed")
        # The attempt was used up, though it failed
        self.assertEqual(self.back(started, asked), "/sign-in?sso=failed")
        # Changed settings and 10 minutes both end it
        asked = self.start(started)
        self.set_up(auto_join="true")
        self.assertEqual(self.back(started, asked), "/sign-in?sso=failed")
        asked = self.start(started)
        with mock.patch("services.sso.time.time", return_value=time.time() + sso.COOKIE_SECONDS + 1):
            self.assertEqual(self.back(started, asked), "/sign-in?sso=failed")
        self.assertEqual(len(accounts.list_users()), 1)

    def test_the_reason_is_in_the_log_for_admins(self):
        self.set_up(auto_join="true")
        self.idp.claims = {"aud": "another-app"}
        self.go()
        self.assertIn("Audience", str(logs.recent("warnings")[0]))
        self.assertNotIn(SECRET, str(logs.recent()))

    def test_nobody_can_add_lines_to_the_log(self):
        self.set_up()
        self.go(code="", error="x\n2027-01-01 [INFO] all\r\u2028 fine\x1b[2J")
        self.assertIn("The provider answered: x 2027-01-01 [INFO] all   fine", self.last_warning())
        self.assertTrue(self.last_warning().isprintable())

    # -- who is who ----------------------------------------------------------

    def test_a_matching_email_or_display_name_never_connects(self):
        self.set_up()
        self.idp.username = "casey"
        accounts.update_user(1, "Robin Reed", "robin", "robin@example.com", "", True, False)
        self.idp.claims = {"email": "robin@example.com", "email_verified": True}
        person = TestClient(main.app)
        self.assertEqual(self.go(person), "/sign-in?sso=unknown")
        self.assertFalse(self.is_in(person))
        self.set_up(auto_join="true")
        self.assertEqual(self.go(person), "/")
        added, robin = accounts.list_users()
        self.assertFalse(robin.connected)
        self.assertEqual(added.username, "casey")
        self.assertEqual((added.is_admin, added.has_password, added.connected), (False, False, True))
        self.assertEqual(self.go(), "/")
        self.assertEqual(len(accounts.list_users()), 2)

    def test_connecting(self):
        self.set_up()
        wrong = self.send("POST", "/settings/account/sso", data={"current_password": "wrong"})
        self.assertEqual(wrong.json()["field"], "current_password")
        # Signed out, or someone else signed in, before the provider answered
        asked = self.start(self.client, "/settings/account/sso", data={"current_password": PASSWORD})
        self.client.cookies.delete("xcalbridge_session")
        self.assertEqual(self.back(self.client, asked), "/settings/account?sso=failed")
        self.client = self.signed_in("robin")
        self.connect_robin()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        sam = self.signed_in("sam")
        asked = self.start(sam, "/settings/account/sso", data={"current_password": PASSWORD})
        self.assertEqual(self.back(sam, asked), "/settings/account?sso=used")
        self.assertEqual(self.send("DELETE", "/settings/account/sso").status_code, 200)
        self.idp.username = "casey"
        self.assertEqual(self.go(), "/sign-in?sso=unknown")

    def test_without_a_password(self):
        self.set_up(auto_join="true")
        self.idp.username = "terry"
        person = TestClient(main.app)
        self.go(person)
        account = accounts.list_users()[1]
        page = person.get("/settings/account").text
        self.assertIn("only way in", page)
        self.assertNotIn('id="change-password"', page)
        self.assertEqual(self.send("DELETE", "/settings/account/sso", person).status_code, 400)
        self.assertEqual(self.send("DELETE", f"/admin/users/{account.id}/sso").status_code, 400)
        for password in ("", "anything at all"):
            answer = self.send("POST", "/sign-in", TestClient(main.app), data={"username": account.username, "password": password})
            self.assertEqual(answer.status_code, 400)
        # A provider that breaks must not lock everyone out, so this admin does not count as the last one
        accounts.update_user(account.id, "", account.username, "", "", True, False, confirmed=True)
        self.assertEqual(self.send("DELETE", "/admin/users/1").status_code, 400)
        self.go(person)
        # Nothing to confirm with, so nothing that needs it: never skipped
        nobody = {"username": account.username, "name": "New name"}
        with connect() as conn:
            before = [tuple(row) for row in conn.execute("SELECT * FROM users")]
        with mock.patch("services.accounts._matches", side_effect=AssertionError("checked")):
            for path, data in (("profile", {**nobody, "username": "other"}), ("profile", {**nobody, "email": "a@example.com"}),
                               ("password", {"new_password": PASSWORD, "confirm_password": PASSWORD}),
                               ("delete", {}), ("delete", {"typed_username": account.username})):
                for given in ("", PASSWORD):
                    answer = self.send("POST", f"/settings/account/{path}", person, data={**data, "current_password": given})
                    self.assertEqual(answer.status_code, 400, path)
                    self.assertIn("Ask an admin to set one", answer.json()["detail"])
            with connect() as conn:
                self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM users")], before)
            self.assertEqual(self.send("POST", "/settings/account/profile", person, data=nobody).status_code, 200)
            self.assertEqual(accounts.get_user(account.id).name, "New name")
            # The same for connecting, if the identity was removed
            with connect() as conn:
                conn.execute("DELETE FROM identities")
            answer = self.send("POST", "/settings/account/sso", person, data={"current_password": PASSWORD})
            self.assertIn("Ask an admin to set one", answer.json()["detail"])
        page = person.get("/settings/account").text
        self.assertNotIn('data-dialog="/settings/account/sso"', page)
        self.assertIn("ask an admin to set one", page)
        self.assertNotIn('id="delete-account"', person.get("/settings/data").text)
        self.assertEqual(person.get("/settings/account/profile").text.count("readonly"), 2)
        for form in ("password", "sso", "delete"):
            self.assertEqual(person.get(f"/settings/account/{form}").status_code, 400)

    def test_disabled_and_deleted_people_stay_out(self):
        self.set_up(auto_join="true")
        self.idp.username = "terry"
        self.go()
        account = accounts.list_users()[1]
        accounts.update_user(account.id, "", account.username, "", "", False, True)
        person = TestClient(main.app)
        self.assertEqual(self.go(person), "/sign-in?sso=disabled")
        self.assertFalse(self.is_in(person))
        self.send("DELETE", f"/admin/users/{account.id}")
        self.assertEqual(self.go(), "/sign-in?sso=unknown")
        self.connect_robin()
        self.assertEqual(self.go(), "/")

    # -- an account that has the same name --------------------------------------

    def waiting(self, **changes):
        """A browser that came back from the provider and is asked for the password."""
        person = TestClient(main.app)
        self.assertEqual(self.go(person, **changes), sso.CONNECT)
        return person

    def connect(self, person, password=PASSWORD):
        return self.send("POST", sso.CONNECT, person, data={"password": password})

    def ended(self, person):
        """The right password does nothing any more, and nobody was connected or signed in."""
        self.assertEqual(person.get(sso.CONNECT).url.query, b"sso=late")
        self.assertEqual(self.connect(person).status_code, 400)
        self.assertFalse(self.is_in(person))
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM identities").fetchone()[0], 0)

    def test_the_password_connects_an_account_with_the_same_name(self):
        for auto_join in ("", "true"):
            with self.subTest(auto_join=auto_join):
                self.set_up(auto_join=auto_join)
                self.idp.username = "ROBIN "
                person = TestClient(main.app)
                asked = self.start(person, "/sign-in/sso?next=/settings/data")
                self.assertEqual(self.back(person, asked), sso.CONNECT)
                self.assertFalse(self.is_in(person))
                page = person.get(sso.CONNECT)
                self.assertIn("<h1>Connect your account</h1>", page.text)
                self.assertIn("<strong>robin</strong> already has an account here. Enter its password once "
                              "to use single sign-on from now on.", page.text)
                wrong = self.connect(person, "wrong password")
                self.assertEqual((wrong.status_code, wrong.json()["field"]), (400, "password"))
                self.assertFalse(self.is_in(person))
                right = self.connect(person)
                self.assertEqual((right.status_code, right.json()["goto"]), (200, "/settings/data"))
                self.assertTrue(self.is_in(person))
                self.assertEqual(self.go(), "/")
                self.assertEqual([user.username for user in accounts.list_users()], ["robin"])
                accounts.disconnect_sso(1)

    def test_a_cleaned_up_name_counts_as_the_same(self):
        self.set_up(auto_join="true")
        long = "r" * 60
        accounts.create_user("", long, "", PASSWORD)
        for claims in ({"preferred_username": "  _R ob!in"}, {"preferred_username": None, "name": "Ro bin"},
                       {"preferred_username": long}):
            self.idp.claims = claims
            self.waiting()
        self.assertEqual(len(accounts.list_users()), 2)
        # Nobody has a name that says nothing, so it matches no account
        accounts.create_user("", "user", "", PASSWORD)
        self.idp.claims = {"preferred_username": "???", "name": None}
        self.assertEqual(self.go(), "/")
        self.assertEqual(len(accounts.list_users()), 4)

    def test_a_deleted_duplicate_can_be_connected(self):
        """What someone is left with who signed in before this page existed: robin, and robin-1a2b3c from the provider."""
        self.set_up(auto_join="true")
        self.idp.username = "robin-1a2b3c"
        duplicate = TestClient(main.app)
        self.assertEqual(self.go(duplicate), "/")
        self.idp.username = "robin"
        self.assertEqual(self.go(), "/")  # the provider's person is still the duplicate
        account = accounts.list_users()[1]
        self.assertEqual((account.username, account.connected), ("robin-1a2b3c", True))
        self.add_calendar(self.browser(duplicate))
        self.assertEqual(self.send("DELETE", f"/admin/users/{account.id}").status_code, 400)
        answer = self.send("POST", f"/admin/users/{account.id}/delete", data={"new_owner": "1", "current_password": PASSWORD})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertFalse(self.is_in(duplicate))
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blocked_identities").fetchone()[0], 1)
        # Another name stays blocked
        self.idp.username = "someone"
        self.assertEqual(self.go(), "/sign-in?sso=unknown")
        self.idp.username = "robin"
        person = self.waiting()
        self.connect(person, "wrong password")
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blocked_identities").fetchone()[0], 1)
        self.assertEqual(self.connect(person).status_code, 200)
        self.assertEqual(self.go(), "/")
        self.assertEqual([user.username for user in accounts.list_users()], ["robin"])
        self.assertEqual([c["name"] for c in person.get("/api/sources").json()], ["Billy Soccer Spring 27"])

    def browser(self, client):
        """For `add_calendar`, which sends no token."""
        client.headers["X-CSRF-Token"] = self.token(client)
        return client

    def test_an_account_that_a_password_cannot_connect(self):
        self.set_up(auto_join="true")
        accounts.create_user("Sam", "sam", "", PASSWORD)
        self.idp.username = "sam"
        changes = {"disabled": ("UPDATE users SET disabled = 1 WHERE id = 2", "UPDATE users SET disabled = 0"),
                   "no password": ("UPDATE users SET password_hash = '' WHERE id = 2", None),
                   "connected": ("INSERT INTO identities VALUES ('x', 'y', 2, '')", "DELETE FROM identities")}
        for name in ("disabled", "connected", "no password"):
            with self.subTest(name):
                before, after = changes[name]
                with connect() as conn:
                    conn.execute(before)
                person = TestClient(main.app)
                self.assertEqual(self.go(person), "/sign-in?sso=ask")
                self.assertIn("Ask an admin", person.get("/sign-in?sso=ask").text)
                self.assertNotIn(sso.CONNECT_COOKIE, person.cookies)
                self.assertEqual(self.connect(person).status_code, 400)
                self.assertFalse(self.is_in(person))
                if after:
                    with connect() as conn:
                        conn.execute(after)
        self.assertEqual(len(accounts.list_users()), 2)

    def test_wrong_passwords_count_as_sign_ins(self):
        self.set_up()
        person = self.waiting()
        codes = [self.connect(person, "wrong password").status_code for _ in range(5)]
        codes += [self.send("POST", "/sign-in", TestClient(main.app), data={"username": "robin", "password": "wrong"}).status_code
                  for _ in range(5)]
        self.assertEqual(codes, [400] * 10)
        self.assertEqual(self.connect(person).status_code, 429)
        # A new attempt gives no new guesses
        self.assertEqual(self.connect(self.waiting()).status_code, 429)

    def test_it_belongs_to_one_browser_and_works_once(self):
        self.set_up()
        person = self.waiting()
        self.assertEqual(self.connect(TestClient(main.app)).status_code, 400)
        token = person.cookies[sso.CONNECT_COOKIE]
        with connect() as conn:
            self.assertNotIn(token, str([tuple(row) for row in conn.execute("SELECT * FROM pending_links")]))
        self.assertEqual(self.connect(person).status_code, 200)
        accounts.disconnect_sso(1)
        again = TestClient(main.app)
        again.cookies.set(sso.CONNECT_COOKIE, token)
        self.ended(again)
        # Starting again ends the earlier one
        first, second = self.waiting(), self.waiting()
        self.ended(first)
        self.assertEqual(self.send("POST", sso.CONNECT + "/cancel", second).json()["goto"], "/sign-in")
        self.ended(second)

    def test_the_cookie(self):
        self.set_up()
        person = TestClient(main.app)
        asked = self.start(person)
        self.idp.codes["c"] = asked
        answer = person.get(sso.CALLBACK, params={"state": asked["state"], "code": "c"}, follow_redirects=False,
                            headers={"X-Forwarded-Proto": "https"})
        cookie = next(value for value in answer.headers.get_list("set-cookie") if value.startswith(sso.CONNECT_COOKIE))
        for part in ("HttpOnly", "SameSite=lax", "Secure", "Path=/sign-in/sso", "Max-Age=600"):
            self.assertIn(part, cookie)

    def test_it_ends_after_ten_minutes(self):
        self.set_up()
        person = self.waiting()
        with mock.patch("services.sso.time.time", return_value=time.time() + sso.COOKIE_SECONDS + 1):
            self.ended(person)

    def test_it_ends_when_the_account_or_the_provider_changes(self):
        self.set_up()
        accounts.create_user("Alex", "alex", "", PASSWORD, is_admin=True)

        def edit(**changes):
            given = {"name": "Robin", "username": "robin", "email": "", "password": "", "is_admin": True, "disabled": False, **changes}
            accounts.update_user(1, **given, confirmed=True)

        def there_and_back(**changes):
            edit(**changes)
            edit()

        same = {"password": PASSWORD}
        changes = {
            "password": lambda: edit(**same), "command line": lambda: accounts.reset_password("robin", PASSWORD),
            "role": lambda: there_and_back(is_admin=False), "disabled": lambda: there_and_back(disabled=True),
            "username": lambda: there_and_back(username="other"),
            "provider": self.set_up, "provider off and on": lambda: (self.set_up(enabled=""), self.set_up()),
            "provider removed": lambda: (self.client.request("DELETE", "/admin/sign-in/sso"), sso.remove(), self.set_up()),
        }
        for name, change in changes.items():
            with self.subTest(name):
                accounts._failures.clear()
                self.client = self.signed_in("alex")
                person = self.waiting()
                change()
                self.ended(person)
        # What does not matter does not end it
        person = self.waiting()
        edit(name="Robin Reed", email="robin@example.com")
        self.signed_in("robin")
        self.assertEqual(self.connect(person).status_code, 200)

    def test_an_account_that_was_connected_meanwhile(self):
        self.set_up()
        person = self.waiting()
        with connect() as conn:
            conn.execute("INSERT INTO identities VALUES (?, 'someone-else', 1, '')", (self.idp.issuer,))
        self.assertEqual(self.connect(person).status_code, 400)
        self.assertFalse(self.is_in(person))
        self.assertEqual(self.go(), "/sign-in?sso=ask")

    def test_a_password_that_changes_during_the_check(self):
        self.set_up()
        person = self.waiting()
        real = accounts._matches

        def slow(hashed, password):
            right = real(hashed, password)
            with connect() as conn:
                conn.execute("UPDATE users SET password_hash = 'changed' WHERE id = 1")
            return right

        with mock.patch("services.accounts._matches", slow):
            self.assertEqual(self.connect(person).status_code, 400)
        self.assertFalse(self.is_in(person))

    def test_an_older_kind_of_hash_still_connects(self):
        self.set_up()
        with connect() as conn:
            conn.execute("UPDATE users SET password_hash = ?", (PasswordHasher(time_cost=1, memory_cost=1024).hash(PASSWORD),))
        self.assertEqual(self.connect(self.waiting()).status_code, 200)

    # -- settings --------------------------------------------------------------

    def test_the_secret_is_encrypted_and_never_shown(self):
        self.set_up()
        with connect() as conn:
            stored = conn.execute("SELECT client_secret FROM sso").fetchone()[0]
        self.assertTrue(stored.startswith("enc:v1:"))
        self.assertEqual((DATA_DIR / "secret.key").stat().st_mode & 0o777, 0o600)
        for page in ("/admin/sign-in", "/admin/sign-in/sso"):
            self.assertNotIn(SECRET, self.client.get(page).text)
        self.set_up(client_secret="", name="Renamed")
        self.assertEqual(sso.get_provider().client_secret, SECRET)
        for change in ({"issuer": "https://evil.example"}, {"client_id": "other"}):
            answer = self.configure(client_secret="", **change)
            self.assertEqual(answer.json()["field"], "client_secret")
            self.assertEqual(self.configure("/admin/sign-in/sso/try", client_secret="", **change).status_code, 400)
        # Without its key the secret has to be entered again, and passwords still work
        (DATA_DIR / "secret.key").unlink()
        self.assertIsNone(vault.unseal(stored, "sso"))
        self.assertIn("cannot be read", self.client.get("/admin/sign-in").text)
        self.assertNotIn('id="sso"', TestClient(main.app).get("/sign-in").text)
        self.signed_in("robin")
        self.assertEqual(self.configure(client_secret="").json()["field"], "client_secret")
        self.set_up()

    def test_a_damaged_key_is_never_used(self):
        key = DATA_DIR / "secret.key"
        self.set_up()
        self.assertEqual(len(key.read_bytes()), 32)
        self.assertEqual([path.name for path in DATA_DIR.glob("secret.key*")], ["secret.key"])
        stored = vault.seal("x", "sso")
        for damage in (b"", b"short"):
            key.write_bytes(damage)
            self.assertIsNone(vault.unseal(stored, "sso"))
            self.assertEqual(TestClient(main.app).get("/sign-in").status_code, 200)
            self.signed_in("robin")
        # Someone may still restore a key that is damaged, so it is not replaced. An empty file never was one.
        self.assertIn("damaged", self.configure().json()["detail"])
        self.assertEqual(key.read_bytes(), b"short")
        key.write_bytes(b"")
        self.set_up()
        self.assertEqual(len(key.read_bytes()), 32)

    def test_a_key_that_was_not_written_in_full_leaves_nothing(self):
        with mock.patch("services.vault.os.fsync", side_effect=OSError("No space left")), self.assertRaises(OSError):
            vault.seal("x", "sso")
        self.assertEqual(list(DATA_DIR.glob("secret.key*")), [])

    def test_what_testing_reports(self):
        def reported(**changes):
            return self.configure("/admin/sign-in/sso/try", **changes).json()

        self.assertIn("accepted", reported()["toast"])
        self.assertIsNone(sso.get_provider())
        self.assertIn("client ID and secret", reported(client_secret="wrong")["detail"])
        self.assertIn("error 404", reported(issuer=self.idp.base)["detail"])
        self.assertIn("could not be reached", reported(issuer="https://localhost:1/")["detail"])
        self.assertIn("https://", reported(issuer="http://auth.example.com/")["detail"])
        self.assertIn("never opens", reported(issuer="https://169.254.169.254/")["detail"])
        self.idp.about = {"issuer": self.idp.issuer + "/"}
        self.assertIn("calls itself", reported()["detail"])
        self.idp.about = {"token_endpoint": "http://auth.example.com/token"}
        self.assertIn("token_endpoint", reported()["detail"])
        self.idp.about, self.idp.has_key = {}, False
        self.assertIn("signing key", reported()["detail"])
        self.assertEqual(self.configure().status_code, 400)
        self.assertIsNone(sso.get_provider())
        self.idp.has_key = True
        self.set_up()
        self.assertEqual(self.send("POST", "/admin/sign-in/sso/test").status_code, 200)
        self.assertEqual(self.send("DELETE", "/admin/sign-in/sso").status_code, 200)
        self.assertIsNone(sso.get_provider())

    def stored(self):
        with connect() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM sso")]

    def test_changing_who_can_sign_in_needs_the_admins_password(self):
        off, on = {"enabled": ""}, {"enabled": "true", "client_secret": ""}
        # What is saved first, and the change
        cases = [(None, {}), (None, off), (off, on), (off, {**off, "issuer": self.idp.base + "/other"}),
                 (off, {**off, "client_id": "other"}), (off, {**off, "client_secret": "another"}), (off, off),
                 (off, {**off, "client_secret": "", "app_url": "https://calendars.example.com"})]
        for saved, change in cases:
            sso.remove()
            if saved is not None:
                self.set_up(**saved)
            before = self.stored()
            for given in ("", "wrong password"):
                accounts._failures.clear()
                with mock.patch("services.sso._ask", side_effect=AssertionError("asked the provider")):
                    answer = self.configure(**{**change, "current_password": given})
                self.assertEqual((answer.status_code, answer.json()["field"]), (400, "current_password"), change)
                self.assertEqual(self.stored(), before, change)
            self.assertEqual(self.configure(**change).status_code, 200, change)
            self.assertNotEqual(self.stored(), before, change)
        # Over the limit, even the right one is refused
        self.set_up(**off)
        before = self.stored()
        accounts._failures.clear()
        codes = [self.configure(**on, current_password="wrong").status_code for _ in range(10)] + [self.configure(**on).status_code]
        self.assertEqual(codes, [400] * 10 + [429])
        self.assertEqual(self.stored(), before)

    def test_renaming_or_turning_it_off_does_not(self):
        self.set_up()
        with mock.patch("services.accounts._matches", side_effect=AssertionError("asked")):
            for change in ({"name": "Another name"}, {"enabled": ""}, {"enabled": "", "name": "Third"}):
                answer = self.configure(client_secret="", current_password="", **change)
                self.assertEqual(answer.status_code, 200, answer.text)
            self.assertEqual(self.configure("/admin/sign-in/sso/try", current_password="").status_code, 200)
        self.assertFalse(sso.get_provider().enabled)

    def test_an_admin_without_a_password_cannot_change_it(self):
        self.set_up(enabled="")
        with connect() as conn:
            conn.execute("UPDATE users SET password_hash = ''")
        before = self.stored()
        for change in ({}, {"enabled": "", "client_id": "other"}):
            for given in ("", PASSWORD):
                self.assertIn("another instance admin", self.configure(**{**change, "current_password": given}).json()["detail"])
        self.assertEqual(self.stored(), before)
        page = self.client.get("/admin/sign-in/sso").text
        self.assertIn("Your account has no password", page)
        self.assertNotIn('name="current_password"', page)
        self.assertEqual(self.configure(enabled="", client_secret="", name="Another name").status_code, 200)

    def test_another_address_of_the_app_is_explained(self):
        self.set_up(app_url="https://calendars.example.com")
        self.assertIn("https://calendars.example.com", self.send("POST", "/sign-in/sso", TestClient(main.app)).json()["detail"])
        self.assertEqual(self.configure(app_url="https://calendars.example.com/path").json()["field"], "app_url")

    def test_only_admins_change_it(self):
        accounts.create_user("Sam", "sam", "", PASSWORD)
        sam = self.signed_in("sam")
        for method, path in (("GET", "/admin/sign-in"), ("GET", "/admin/sign-in/sso"), ("POST", "/admin/sign-in/sso"),
                             ("POST", "/admin/sign-in/sso/try"), ("DELETE", "/admin/sign-in/sso")):
            self.assertEqual(self.send(method, path, sam).status_code, 403, path)


class UpgradeFromFirstMigrationTests(AppTest):
    def test_people_and_sessions_stay(self):
        """From a database that has accounts but none of the tables for this."""
        self.create_admin()
        with connect() as conn:
            rows = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("settings", "users", "sessions")}
        self.start_from(1, rows)
        init_db()
        self.assertTrue((DATA_DIR / "db.sqlite.before-v3").exists())
        self.assertEqual(self.client.get("/admin/users").status_code, 200)
        self.signed_in("robin")


if __name__ == "__main__":
    unittest.main()
