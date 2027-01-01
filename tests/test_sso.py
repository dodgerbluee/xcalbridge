"""Single sign-on, against a small provider that can be told to answer wrongly."""

from __future__ import annotations

import base64
import hmac
import json
import secrets
import time
import unittest
from contextlib import contextmanager
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import jwt
from argon2 import PasswordHasher
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient

# First, because it points the app at a temporary folder
from tests.base import PASSWORD, AppTest

import main
from config import DATA_DIR
from database import connect, init_db
from services import accounts, logs, sso, vault
from tests.idp import GOOD, OTHER, SECRET, start_idp

APP = "http://testserver"


class SsoTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()
        self.idp = self.new_idp()

    def new_idp(self):
        return start_idp(self)

    # -- helpers ---------------------------------------------------------

    def the_id(self):
        """The provider most tests have only one of."""
        found = sso.list_providers()
        return found[0].id if found else 0

    def provider(self):
        return sso.get_provider(self.the_id())

    def save(self, provider_id=0, **changes):
        data = {"name": "Example ID", "app_url": APP, "issuer": self.idp.issuer, "client_id": "calendars",
                "client_secret": SECRET, "scopes": "openid,profile,email", "enabled": "true", "current_password": PASSWORD, **changes}
        return self.send("POST", "/admin/sign-in/providers" + (f"/{provider_id}" if provider_id else ""), data=data)

    def configure(self, **changes):
        """Add the first provider, or change it."""
        return self.save(self.the_id(), **changes)

    def try_out(self, provider_id=0, **changes):
        data = {"provider_id": str(provider_id), "app_url": APP, "issuer": self.idp.issuer, "client_id": "calendars",
                "client_secret": SECRET, **changes}
        answer = self.send("POST", "/admin/sign-in/providers/try", data=data)
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()

    def remove(self):
        with connect() as conn:
            conn.execute("DELETE FROM providers")

    def set_up(self, **changes):
        answer = self.configure(**changes)
        self.assertEqual(answer.status_code, 200, answer.text)

    def start(self, client, path="/sign-in/sso?provider=example-id", **kwargs):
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
        asked = self.start(self.client, f"/settings/account/sso/{self.the_id()}", data={"current_password": PASSWORD})
        self.assertEqual(asked["prompt"], "login")
        self.assertEqual(self.back(self.client, asked), "/settings/account?sso=connected")

    def last_warning(self):
        return next(entry["message"] for entry in logs.recent("warnings") if not entry["message"].startswith("Refused "))

    def is_in(self, client):
        return client.get("/api/sources").status_code == 200

    # -- signing in --------------------------------------------------------

    def test_is_off_until_configured(self):
        self.assertNotIn('id="sso-', TestClient(main.app).get("/sign-in").text)
        self.assertEqual(self.send("POST", "/sign-in/sso?provider=example-id", TestClient(main.app)).status_code, 400)
        self.assertEqual(self.go_without_start(), "/sign-in?sso=failed")
        self.set_up(enabled="")
        self.assertEqual(self.send("POST", "/sign-in/sso?provider=example-id", TestClient(main.app)).status_code, 400)
        self.set_up()
        self.assertIn("Sign in with Example ID", TestClient(main.app).get("/sign-in").text)

    def go_without_start(self):
        return TestClient(main.app).get(sso.CALLBACK + "?state=a&code=b", follow_redirects=False).headers["location"]

    def test_connect_then_sign_in(self):
        self.set_up()
        self.connect_robin()
        person = TestClient(main.app)
        asked = self.start(person, "/sign-in/sso?provider=example-id&next=/settings/data")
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
        self.assertIn("Use your password", self.send("POST", "/sign-in/sso?provider=example-id", TestClient(main.app)).json()["detail"])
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
        wrong = self.send("POST", f"/settings/account/sso/{self.the_id()}", data={"current_password": "wrong"})
        self.assertEqual(wrong.json()["field"], "current_password")
        # Signed out, or someone else signed in, before the provider answered
        asked = self.start(self.client, f"/settings/account/sso/{self.the_id()}", data={"current_password": PASSWORD})
        self.client.cookies.delete("xcalbridge_session")
        self.assertEqual(self.back(self.client, asked), "/settings/account?sso=failed")
        self.client = self.signed_in("robin")
        self.connect_robin()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        sam = self.signed_in("sam")
        asked = self.start(sam, f"/settings/account/sso/{self.the_id()}", data={"current_password": PASSWORD})
        self.assertEqual(self.back(sam, asked), "/settings/account?sso=used")
        self.assertEqual(self.disconnect().json()["field"], "current_password")
        self.assertEqual(self.disconnect("wrong password").json()["field"], "current_password")
        self.assertEqual(self.disconnect(PASSWORD).status_code, 200)
        self.idp.username = "casey"
        self.assertEqual(self.go(), "/sign-in?sso=unknown")

    def disconnect(self, password="", client=None):
        return self.send("POST", f"/settings/account/sso/{self.the_id()}/disconnect", client, data={"current_password": password})

    def test_without_a_password(self):
        self.set_up(auto_join="true")
        self.idp.username = "terry"
        person = TestClient(main.app)
        self.go(person)
        account = accounts.list_users()[1]
        page = person.get("/settings/account").text
        self.assertIn("you can&#39;t disconnect these", page.replace("can't", "can&#39;t"))
        self.assertNotIn('id="change-password"', page)
        self.assertEqual(self.disconnect(PASSWORD, person).status_code, 400)
        self.assertEqual(self.send("DELETE", f"/admin/users/{account.id}/sso/{self.the_id()}").status_code, 400)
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
                conn.execute("DELETE FROM connections")
            answer = self.send("POST", f"/settings/account/sso/{self.the_id()}", person, data={"current_password": PASSWORD})
            self.assertIn("Ask an admin to set one", answer.json()["detail"])
        page = person.get("/settings/account").text
        self.assertNotIn('data-dialog="/settings/account/sso', page)
        self.assertIn("first ask an admin to set a password for you", page)
        self.assertNotIn('id="delete-account"', person.get("/settings/data").text)
        self.assertEqual(person.get("/settings/account/profile").text.count("readonly"), 2)
        for form in ("password", f"sso/{self.the_id()}", "delete"):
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
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0], 0)

    def test_the_password_connects_an_account_with_the_same_name(self):
        for auto_join in ("", "true"):
            with self.subTest(auto_join=auto_join):
                self.set_up(auto_join=auto_join)
                self.idp.username = "ROBIN "
                person = TestClient(main.app)
                asked = self.start(person, "/sign-in/sso?provider=example-id&next=/settings/data")
                self.assertEqual(self.back(person, asked), sso.CONNECT)
                self.assertFalse(self.is_in(person))
                page = person.get(sso.CONNECT)
                self.assertIn("<h1>Connect your account</h1>", page.text)
                self.assertIn("An account named <strong>robin</strong> already exists. Enter its password to connect it.", page.text)
                wrong = self.connect(person, "wrong password")
                self.assertEqual((wrong.status_code, wrong.json()["field"]), (400, "password"))
                self.assertFalse(self.is_in(person))
                right = self.connect(person)
                self.assertEqual((right.status_code, right.json()["goto"]), (200, "/settings/data"))
                self.assertTrue(self.is_in(person))
                self.assertEqual(self.go(), "/")
                self.assertEqual([user.username for user in accounts.list_users()], ["robin"])
                sso.disconnect(1, self.the_id())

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
                   "connected": ("INSERT INTO connections SELECT id, 2, issuer, 'y', NULL, NULL FROM providers", "DELETE FROM connections")}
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
        sso.disconnect(1, self.the_id())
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

    def take_away(self, provider_id=0, client=None):
        return self.send("POST", f"/admin/sign-in/providers/{provider_id or self.the_id()}/remove", client)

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
            "provider removed": lambda: (self.assertEqual(self.take_away().status_code, 200), self.set_up()),
            "address of the app": lambda: (sso.save_app_url("https://x.example.com"), sso.save_app_url(APP)),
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
            conn.execute("INSERT INTO connections VALUES (?, 1, ?, 'someone-else', NULL, NULL)", (self.the_id(), self.idp.issuer))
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
            stored = conn.execute("SELECT client_secret FROM providers").fetchone()[0]
        self.assertTrue(stored.startswith("enc:v1:"))
        self.assertEqual((DATA_DIR / "secret.key").stat().st_mode & 0o777, 0o600)
        for page in ("/admin/sign-in", f"/admin/sign-in/providers/{self.the_id()}/edit"):
            self.assertNotIn(SECRET, self.client.get(page).text)
        self.set_up(client_secret="", name="Renamed")
        self.assertEqual(self.provider().client_secret, SECRET)
        for change in ({"issuer": "https://evil.example"}, {"client_id": "other"}):
            answer = self.configure(client_secret="", **change)
            self.assertEqual(answer.json()["field"], "client_secret")
            with mock.patch("services.sso._discover", return_value={}), mock.patch("services.sso._keys"), \
                    mock.patch("services.sso._ask", side_effect=AssertionError("sent the secret")):
                self.assertIsNone(self.try_out(self.the_id(), client_secret="", **change)["works"])
        self.assertEqual(self.try_out(self.the_id(), client_secret=""), {"works": True, "reason": ""})
        # Without its key the secret has to be entered again, and passwords still work
        (DATA_DIR / "secret.key").unlink()
        self.assertIsNone(vault.unseal(stored, "sso"))
        self.assertIn("Press Edit and enter it again", self.client.get("/admin/sign-in").text)
        self.assertIn("The saved one can", self.client.get(f"/admin/sign-in/providers/{self.the_id()}/edit").text)
        broken = self.send("POST", f"/admin/sign-in/providers/{self.the_id()}/test").json()
        self.assertEqual(broken, {"works": False, "reason": sso.UNREADABLE})
        self.assertNotIn('id="sso-', TestClient(main.app).get("/sign-in").text)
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
        def reported(works=False, **changes):
            found = self.try_out(**changes)
            self.assertIs(found["works"], works, found)
            return found["reason"]

        self.assertEqual(reported(True), "")
        self.assertEqual(sso.list_providers(), [])
        self.assertIn("does not accept this client ID and secret", reported(client_secret="wrong"))
        for missing in ({"client_id": ""}, {"client_secret": ""}):
            self.assertIn("The address works. Enter the client ID and secret", reported(None, **missing))
        self.assertIn("error 404", reported(issuer=self.idp.base))
        self.assertIn("could not be reached", reported(issuer="https://localhost:1/"))
        for issuer in ("http://auth.example.com/", ""):
            self.assertIn("https://", reported(issuer=issuer))
        self.assertIn("never opens", reported(issuer="https://169.254.169.254/"))
        # What the provider says about a code that does not exist
        for refusal, works, words in (
                (({"error": "invalid_grant"}, 401), True, ""), (({"error": "unauthorized_client"}, 400), False, "does not accept"),
                (("no", 401), False, "does not accept"), (({"error": "invalid_request\n"}, 400), None, "“invalid_request ”"),
                (({}, 200), False, "does not exist"), (("moved", 302), False, "status 302"), ((["x"], 500), False, "status 500")):
            with self.subTest(refusal):
                self.idp.refusal = refusal
                self.assertIn(words, reported(works))
        self.idp.refusal = None
        self.idp.about = {"issuer": self.idp.issuer + "/"}
        self.assertIn("calls itself", reported())
        self.idp.about = {"token_endpoint": "http://auth.example.com/token"}
        self.assertIn("token_endpoint", reported())
        self.idp.about, self.idp.has_key = {}, False
        self.assertIn("signing key", reported())
        self.assertEqual(self.configure().status_code, 400)
        self.assertEqual(sso.list_providers(), [])
        self.idp.has_key = True
        self.set_up()
        self.assertEqual(self.send("POST", f"/admin/sign-in/providers/{self.the_id()}/test").json(), {"works": True, "reason": ""})
        self.assertEqual(self.take_away().status_code, 200)
        self.assertEqual(sso.list_providers(), [])

    def stored(self):
        with connect() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM providers")]

    def test_changing_who_can_sign_in_needs_the_admins_password(self):
        off, on = {"enabled": ""}, {"enabled": "true", "client_secret": ""}
        # What is saved first, and the change
        cases = [(None, {}), (None, off), (off, on), (off, {**off, "issuer": self.idp.base + "/other"}),
                 (off, {**off, "client_id": "other"}), (off, {**off, "client_secret": "another"}), (off, off)]
        for saved, change in cases:
            self.remove()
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
            for change in ({"name": "Another name"}, {"scopes": "openid"}, {"enabled": ""}, {"enabled": "", "name": "Third"}):
                answer = self.configure(client_secret="", current_password="", **change)
                self.assertEqual(answer.status_code, 200, answer.text)
            self.assertTrue(self.try_out()["works"])
        self.assertFalse(self.provider().enabled)

    def test_an_admin_without_a_password_cannot_change_it(self):
        self.set_up(enabled="")
        with connect() as conn:
            conn.execute("UPDATE users SET password_hash = ''")
        before = self.stored()
        for change in ({}, {"enabled": "", "client_id": "other"}):
            for given in ("", PASSWORD):
                self.assertIn("another instance admin", self.configure(**{**change, "current_password": given}).json()["detail"])
        self.assertEqual(self.stored(), before)
        page = self.client.get(f"/admin/sign-in/providers/{self.the_id()}/edit").text
        self.assertIn("Your account has no password", page)
        self.assertNotIn('name="current_password"', page)
        self.assertEqual(self.configure(enabled="", client_secret="", name="Another name").status_code, 200)

    def test_the_address_of_the_app(self):
        self.assertIn(APP + sso.CALLBACK, self.client.get("/admin/sign-in").text)
        self.assertEqual(self.configure(app_url="https://calendars.example.com/path").json()["field"], "app_url")
        elsewhere = "https://calendars.example.com"
        self.set_up(app_url=elsewhere)
        self.assertIn(elsewhere + sso.CALLBACK, self.client.get("/admin/sign-in").text)
        self.assertIn(elsewhere, self.send("POST", "/sign-in/sso?provider=example-id", TestClient(main.app)).json()["detail"])
        # It is one setting for all providers, so a provider does not change it
        self.set_up()
        self.assertEqual(sso.app_url(), elsewhere)

        def move(url, password=PASSWORD):
            return self.send("POST", "/admin/sign-in/address", data={"app_url": url, "current_password": password})

        self.assertEqual(move(APP + "/path").json()["field"], "app_url")
        for password in ("", "wrong password"):
            self.assertEqual(move(APP, password).json()["field"], "current_password")
        self.assertEqual(sso.app_url(), elsewhere)
        self.assertEqual(move(elsewhere, "").status_code, 200)  # nothing changes
        self.assertEqual(move(APP + "/").status_code, 200)
        self.assertEqual(sso.app_url(), APP)
        # Whatever was started before ends
        person = TestClient(main.app)
        asked = self.start(person)
        self.assertEqual(asked["redirect_uri"], APP + sso.CALLBACK)
        sso.save_app_url(APP)
        self.assertEqual(self.back(person, asked), "/sign-in?sso=failed")

    def test_only_admins_change_it(self):
        self.set_up()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        sam = self.signed_in("sam")
        one = f"/admin/sign-in/providers/{self.the_id()}"
        for method, path in (("GET", "/admin/sign-in"), ("GET", "/admin/sign-in/providers/new"), ("GET", one + "/edit"),
                             ("GET", one + "/remove"), ("POST", "/admin/sign-in/providers"), ("POST", one), ("POST", one + "/test"),
                             ("POST", one + "/remove"), ("POST", "/admin/sign-in/providers/try"), ("GET", "/admin/sign-in/address"),
                             ("POST", "/admin/sign-in/address"), ("DELETE", "/admin/users/1/sso/1")):
            self.assertEqual(self.send(method, path, sam).status_code, 403, path)

    def test_scopes(self):
        self.set_up()
        self.assertEqual(self.start(TestClient(main.app))["scope"], "openid profile email")
        for given, kept in (("profile, groups  groups", "openid,profile,groups"), ("", "openid"), ("openid", "openid")):
            self.set_up(scopes=given)
            self.assertEqual(self.provider().scopes, kept)
            self.assertEqual(self.start(TestClient(main.app))["scope"], kept.replace(",", " "))
        for wrong in ('pro"file', "profilé", "x" * 501):
            self.assertEqual(self.configure(scopes=wrong).json()["field"], "scopes")

    # -- several providers -------------------------------------------------------

    def two(self, **changes):
        """A second provider, which says the same about people as the first. Returns its server and number."""
        self.set_up(**changes)
        second = self.new_idp()
        answer = self.save(name="Work login", issuer=second.issuer, **changes)
        self.assertEqual(answer.status_code, 200, answer.text)
        return second, sso.list_providers()[1].id

    @contextmanager
    def at(self, idp):
        """The browser goes to this provider instead of the first."""
        first, self.idp = self.idp, idp
        try:
            yield
        finally:
            self.idp = first

    def go_second(self, idp, client=None):
        client = client or TestClient(main.app)
        with self.at(idp):
            return self.back(client, self.start(client, "/sign-in/sso?provider=work-login"))

    def rows(self, query="SELECT provider_id, user_id, subject FROM connections ORDER BY 1, 2"):
        with connect() as conn:
            return [tuple(row) for row in conn.execute(query)]

    def test_the_same_subject_elsewhere_is_someone_else(self):
        second, _ = self.two(auto_join="true")
        self.idp.username, second.username = "casey", "jamie"
        casey, jamie = TestClient(main.app), TestClient(main.app)
        self.assertEqual((self.go(casey), self.go_second(second, jamie)), ("/", "/"))
        self.assertEqual([user.username for user in accounts.list_users()], ["casey", "jamie", "robin"])
        self.assertIn("casey", casey.get("/settings/account").text)
        self.assertIn("jamie", jamie.get("/settings/account").text)
        page = TestClient(main.app).get("/sign-in").text
        self.assertLess(page.index("Sign in with Example ID"), page.index("Sign in with Work login"))

    def test_the_same_address_twice_keeps_people_apart(self):
        self.set_up()
        self.assertEqual(self.save(name="Again").status_code, 200)
        self.connect_robin()
        person = TestClient(main.app)
        asked = self.start(person, "/sign-in/sso?provider=again")
        self.assertEqual(self.back(person, asked), sso.CONNECT)
        self.assertEqual(self.connect(person).status_code, 200)
        self.assertEqual([row[1:] for row in self.rows()], [(1, "person-1")] * 2)

    def test_an_answer_of_another_provider_never_finishes(self):
        second, number = self.two(auto_join="true")
        self.idp.username = second.username = "casey"
        # The code of the other provider, whichever was started
        person = TestClient(main.app)
        asked = self.start(person)
        with self.at(second):
            self.assertEqual(self.back(person, asked), "/sign-in?sso=failed")
        # A token that the other one made, with everything else right
        asked = self.start(person)
        self.idp.claims = {"iss": second.issuer}
        self.assertEqual(self.back(person, asked), "/sign-in?sso=failed")
        self.idp.claims = {}
        # The provider says who it is, and it is not the one that was started
        self.assertEqual(self.go(person, iss=second.issuer), "/sign-in?sso=failed")
        self.assertIn("but the sign-in was started with", self.last_warning())
        # The same sealed attempt, claimed for the other provider
        asked = self.start(person)
        attempt = {**sso.read_attempt(person.cookies[sso.COOKIE]), "provider": number}
        with self.assertRaises(sso.SsoError):
            sso.finish(sso.started_with(attempt), attempt, asked["state"], "code", "")
        self.assertEqual(len(accounts.list_users()), 1)
        self.assertEqual(self.go(person, iss=self.idp.issuer), "/")

    def test_connecting_several(self):
        second, number = self.two()
        page = self.client.get("/settings/account").text
        self.assertIn("You have not connected any yet.", page)
        self.connect_robin()
        page = self.client.get("/settings/account").text
        self.assertIn('aria-label="Disconnect Example ID"', page)
        self.assertIn('aria-label="Connect Work login"', page)
        self.assertIn("Not yet", page)
        # Someone who has one already can connect another with the password, when they sign in with it
        person = TestClient(main.app)
        self.assertEqual(self.go_second(second, person), sso.CONNECT)
        self.assertEqual(self.connect(person).status_code, 200)
        self.assertEqual(self.go_second(second), "/")
        first, other = sso.connections(1)
        self.assertEqual((first.name, other.name), ("Example ID", "Work login"))
        self.assertIsNone(first.last_used)
        self.assertEqual(self.go(), "/")
        self.assertIsNotNone(sso.connections(1)[0].last_used)
        # Disconnecting one leaves the other
        self.assertEqual(self.disconnect(PASSWORD).status_code, 200)
        self.assertEqual(self.rows(), [(number, 1, "person-1")])
        self.assertEqual(self.go_second(second), "/")
        self.assertEqual(self.go(), sso.CONNECT)

    def test_connecting_again_replaces_it(self):
        self.set_up()
        self.connect_robin()
        self.idp.subject = "person-2"
        self.connect_robin()
        self.assertEqual([row[1:] for row in self.rows()], [(1, "person-2")])

    def test_a_new_address_ends_its_connections(self):
        self.set_up()
        self.connect_robin()
        moved = self.new_idp()
        with self.at(moved):
            self.set_up()
            self.assertEqual(sso.connections(1), [])
            self.assertFalse(accounts.get_user(1).connected)
            self.assertIn("Nobody is connected", self.client.get(f"/admin/sign-in/providers/{self.the_id()}/remove").text)
            person = self.waiting()
            self.assertEqual(self.connect(person).status_code, 200)
            self.assertEqual(self.go(), "/")
        self.assertEqual(len(self.rows()), 1)

    def test_two_cannot_share_a_name(self):
        self.two()
        for name in ("work login", " Example  ID"):
            self.assertEqual(self.save(name=name).json()["field"], "name")
        self.assertEqual(self.configure(name="WORK LOGIN").json()["field"], "name")
        # What tells them apart in links is made here, and stays
        self.set_up(name="Renamed")
        for name in ("Example-ID", "Ärzte & Co.", "???"):
            self.assertEqual(self.save(name=name).status_code, 200)
        self.assertEqual([provider.slug for provider in sso.list_providers()],
                         ["example-id", "work-login", "example-id-2", "rzte-co", "sso"])

    def test_saving_over_someone_elses_change(self):
        self.set_up()
        old = self.provider()
        self.set_up(enabled="")
        with self.assertRaisesRegex(sso.SsoError, "changed or removed meanwhile"):
            sso.save(old, accounts.get_user(1))
        self.assertFalse(self.provider().enabled)
        self.assertEqual(self.save(99).status_code, 404)

    def test_removing(self):
        second, number = self.two(auto_join="true")
        accounts.create_user("Alex", "alex", "", PASSWORD, is_admin=True)
        self.connect_robin()
        self.go_second(second, self.waiting_second(second))
        self.idp.subject, self.idp.username = "person-2", "casey"
        casey = TestClient(main.app)
        self.go(casey)
        self.idp.subject, self.idp.username = "person-3", "alex"
        pending = self.waiting()
        started = TestClient(main.app)
        asked = self.start(started)
        ask = self.client.get(f"/admin/sign-in/providers/{self.the_id()}/remove").text
        self.assertIn("2 people are connected. Their connections are deleted, and they sign in with their password or another "
                      "provider. Their accounts stay. To pause it, turn it off in Edit. 1 of them has no other way to sign in. "
                      "Set a password for them in Users first.", ask)
        self.assertIn("1 person is connected. Their connection is deleted, and they sign in with their password or another "
                      "provider. Their accounts stay. To pause it, turn it off in Edit.</p>",
                      self.client.get(f"/admin/sign-in/providers/{number}/remove").text)
        people = [user.username for user in accounts.list_users()]
        answer = self.take_away()
        self.assertEqual(answer.json()["toast"], "Example ID was removed")
        self.assertIn("with it", logs.recent()[0]["message"])
        self.assertIn("2 connections", logs.recent()[0]["message"])
        self.assertEqual(self.rows(), [(number, 1, "person-1")])
        self.assertEqual(self.rows("SELECT * FROM pending_links"), [])
        # Accounts, passwords, sessions and the other provider stay
        self.assertEqual([user.username for user in accounts.list_users()], people)
        self.assertTrue(self.is_in(casey))
        self.assertEqual(self.go_second(second), "/")
        self.signed_in("robin")
        # The same provider again connects nobody, and finishes nothing
        self.assertEqual(self.save().status_code, 200)
        self.assertEqual(self.back(started, asked), "/sign-in?sso=failed")
        self.assertEqual(self.connect(pending).status_code, 400)
        self.idp.subject, self.idp.username = "person-1", "robin"
        self.assertEqual(self.go(started, next=""), sso.CONNECT)
        self.idp.subject, self.idp.username = "person-2", "casey"
        self.assertEqual(self.go(started), "/sign-in?sso=ask")
        self.assertEqual(len(self.rows()), 1)

    def waiting_second(self, second):
        person = TestClient(main.app)
        self.assertEqual(self.go_second(second, person), sso.CONNECT)
        self.assertEqual(self.connect(person).status_code, 200)
        return person

    def test_removal_is_all_or_nothing(self):
        self.set_up()
        self.connect_robin()
        before = self.stored(), self.rows()
        with mock.patch("services.sso._keeping_own_way_in", side_effect=OSError("disk full")), self.assertRaises(OSError):
            sso.remove(self.the_id(), accounts.get_user(1))
        self.assertEqual((self.stored(), self.rows()), before)

    def test_an_admin_keeps_their_own_way_in(self):
        second, number = self.two(auto_join="true")
        self.idp.username = "casey"
        casey = TestClient(main.app)
        self.go(casey)
        with connect() as conn:
            conn.execute("UPDATE users SET is_admin = 1")
        self.assertIn("only way to sign in", self.take_away(client=casey).json()["detail"])
        off = {"name": "Example ID", "issuer": self.idp.issuer, "client_id": "calendars"}
        self.assertEqual(self.send("POST", f"/admin/sign-in/providers/{self.the_id()}", casey, data=off).status_code, 400)
        self.assertTrue(self.provider().enabled)
        self.assertEqual(self.take_away(number, casey).status_code, 200)
        self.assertEqual(self.take_away().status_code, 200)  # someone with a password

    def test_whoever_was_deleted_stays_out_when_the_provider_returns(self):
        self.set_up(auto_join="true")
        self.idp.username = "terry"
        self.go()
        self.send("DELETE", f"/admin/users/{accounts.list_users()[1].id}")
        self.take_away()
        self.set_up(auto_join="true")
        self.assertEqual(self.go(), "/sign-in?sso=unknown")

    # -- an admin disconnects someone ----------------------------------------------

    def test_an_admin_disconnects_someone(self):
        second, number = self.two()
        accounts.create_user("Sam Lee", "sam", "", PASSWORD)
        self.idp.username = second.username = "sam"
        sam = self.waiting()
        self.assertEqual(self.connect(sam).status_code, 200)
        self.assertEqual(self.go_second(second, other := TestClient(main.app)), sso.CONNECT)
        self.assertEqual(self.connect(other).status_code, 200)
        self.idp.subject = "person-9"
        self.assertEqual(self.go(), "/sign-in?sso=ask")
        token = accounts.device_cookie(2)
        self.add_invite_by(2)
        page = self.client.get("/admin/users/2/edit").text
        self.assertIn("They can also sign in with their password", page)
        self.assertIn('data-confirm="Disconnect Example ID for Sam Lee?"', page)
        path = f"/admin/users/2/sso/{self.the_id()}"
        answer = self.send("DELETE", path)
        self.assertEqual(answer.json()["toast"], "Example ID is disconnected for sam")
        self.assertIn("Example ID was disconnected from sam", logs.recent()[0]["message"])
        self.assertEqual(self.rows(), [(number, 2, "person-1")])
        self.assertFalse(self.is_in(sam) or self.is_in(other))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM invites"), [(1,)])
        with connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = 2").fetchone()
        self.assertEqual(accounts._known_device(token, row), "")
        self.assertNotEqual(accounts._known_device(accounts.device_cookie(2), row), "")
        self.assertEqual(self.send("DELETE", path).status_code, 400)
        # The password connects it again
        self.assertEqual(self.connect(self.waiting()).status_code, 200)

    def add_invite_by(self, user_id):
        with connect() as conn:
            conn.execute("INSERT INTO invites (token_hash, note, is_admin, created_by, expires_at) VALUES ('x', '', 0, ?, '')", (user_id,))

    def test_when_an_admin_cannot_disconnect(self):
        self.set_up(auto_join="true")
        self.connect_robin()
        own = self.send("DELETE", f"/admin/users/1/sso/{self.the_id()}")
        self.assertIn("Settings, Account", own.json()["detail"])
        self.assertNotIn("Single sign-on", self.client.get("/admin/users/1/edit").text)
        self.idp.username, self.idp.subject = "casey", "person-2"
        self.go()
        number = accounts.list_users()[0].id
        page = self.client.get(f"/admin/users/{number}/edit").text
        self.assertRegex(page, r"Set a password first, or they can(&#39;|')t get in")
        self.assertRegex(page, r"disabled aria-label=\"Disconnect Example ID\"")
        self.assertEqual(self.send("DELETE", f"/admin/users/{number}/sso/{self.the_id()}").status_code, 400)
        self.assertEqual(len(self.rows()), 2)

    def test_disconnecting_ends_what_is_half_finished(self):
        second, number = self.two()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        self.idp.username = second.username = "sam"
        self.assertEqual(self.connect(self.waiting()).status_code, 200)
        half = TestClient(main.app)
        self.assertEqual(self.go_second(second, half), sso.CONNECT)
        self.send("DELETE", f"/admin/users/2/sso/{self.the_id()}")
        self.assertEqual(self.connect(half).status_code, 400)
        self.assertEqual(self.rows(), [])


class UpgradeFromFirstMigrationTests(AppTest):
    def test_people_and_sessions_stay(self):
        """From a database that has accounts but none of the tables for this."""
        self.create_admin()
        with connect() as conn:
            rows = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("settings", "users", "sessions")}
        self.start_from(1, rows)
        init_db()
        self.assertTrue((DATA_DIR / "db.sqlite.before-v4").exists())
        self.assertEqual(self.client.get("/admin/users").status_code, 200)
        self.signed_in("robin")



class UpgradeFromOneProviderTests(AppTest):
    """From a database that held one provider, with people connected by address and subject only."""

    ISSUER = "https://auth.example.com/app"

    def old(self, **changes):
        self.create_admin()
        with connect() as conn:
            kept = {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in ("settings", "users", "sessions")}
        robin = kept["users"][0]
        kept["users"] += [{**robin, "id": 2, "username": "casey", "password_hash": "", "is_admin": 0},
                          {**robin, "id": 3, "username": "sam", "is_admin": 0}]
        kept["identities"] = [
            {"issuer": self.ISSUER, "subject": "one", "user_id": 1, "created_at": "2027-01-01T10:00:00+00:00"},
            {"issuer": self.ISSUER, "subject": "two", "user_id": 2, "created_at": ""},
            {"issuer": "https://gone.example.com", "subject": "one", "user_id": 3, "created_at": "2026-01-01T10:00:00+00:00"}]
        kept["blocked_identities"] = [{"issuer": self.ISSUER, "subject": "bad"}]
        kept["sso"] = [{"id": 1, "revision": "r1", "enabled": 1, "auto_join": 1, "name": "Home", "app_url": APP, "issuer": self.ISSUER,
                        "client_id": "calendars", "client_secret": vault.seal(SECRET, "sso"), **changes}]
        kept["pending_links"] = [{"token_hash": "x", "issuer": self.ISSUER, "subject": "three", "user_id": 3, "revision": "r1",
                                  "next": "/", "ends": int(time.time()) + 600}]
        return kept

    def everything(self):
        with connect() as conn:
            tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")] for table in tables}

    def test_everyone_who_could_sign_in_still_can(self):
        old = self.old()
        device = accounts.device_cookie(1)
        self.start_from(3, old)
        init_db()
        provider, = sso.list_providers()
        self.assertEqual((provider.name, provider.slug, provider.app_url, provider.issuer, provider.client_id, provider.client_secret,
                          provider.scopes, provider.enabled, provider.auto_join),
                         ("Home", "sso", APP, self.ISSUER, "calendars", SECRET, "openid,profile", True, True))
        for subject, user_id in (("one", 1), ("two", 2)):
            self.assertEqual(sso.sign_in(provider, sso.Claims(subject, "", "")).id, user_id)
        with connect() as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT user_id, subject, connected_at FROM connections ORDER BY 1")],
                             [(1, "one", "2027-01-01T10:00:00+00:00"), (2, "two", None)])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM pending_links").fetchone()[0], 0)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertNotEqual(accounts._known_device(device, conn.execute("SELECT * FROM users WHERE id = 1").fetchone()), "")
        # Whoever was deleted stays out, and a leftover of another provider lets nobody in
        with self.assertRaises(sso.NotConnected):
            sso.sign_in(provider, sso.Claims("bad", "someone", ""))
        self.assertFalse(accounts.get_user(3).connected)
        # Sessions and passwords too
        self.assertIn("Before this was recorded", self.client.get("/admin/users/2/edit").text)
        self.signed_in("robin")
        before = self.everything()
        init_db()
        self.assertEqual(self.everything(), before)

    def test_what_is_half_finished_still_ends_with_the_account(self):
        self.start_from(3, self.old())
        init_db()
        provider, = sso.list_providers()
        with self.assertRaises(sso.NameTaken) as taken:
            sso.sign_in(provider, sso.Claims("three", "sam", ""))
        self.assertIsNotNone(sso.pending_link(taken.exception.token))
        accounts.reset_password("sam", PASSWORD)
        self.assertIsNone(sso.pending_link(taken.exception.token))

    def test_a_removed_provider_leaves_nothing(self):
        old = self.old()
        self.start_from(3, {**old, "sso": []})
        init_db()
        self.assertEqual(sso.list_providers(), [])
        self.assertEqual(sso.app_url(), "")
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blocked_identities").fetchone()[0], 1)
        self.signed_in("robin")

    def test_one_that_is_off_keeps_its_people(self):
        self.start_from(3, self.old(enabled=0, client_secret="enc:v1:broken"))
        init_db()
        provider, = sso.list_providers()
        self.assertEqual((provider.enabled, provider.client_secret), (False, ""))
        self.assertEqual(len(sso.connections(1)), 1)

if __name__ == "__main__":
    unittest.main()
