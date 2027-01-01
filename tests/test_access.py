"""Who can do what, before and after the first account exists."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import os
import re
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest import mock

from fastapi import Request
from fastapi.testclient import TestClient
from PIL import Image

# First, because it points the app at a temporary folder
from tests.base import PASSWORD, AppTest

import config
import main
from database import connect, update_settings
from services import accounts, avatars, logs
from services.access import client_address
from services.errors import UserError

FEED = "/feeds/billy_soccer_spring_27.ics"


class NewInstallTests(AppTest):
    existing = False

    def test_starts_with_setup(self):
        page = self.client.get("/")
        self.assertEqual(page.url.path, "/setup")
        self.assertIn("Create the admin account", page.text)
        self.assertEqual(self.client.get("/api/sources").status_code, 403)
        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_only_one_person_can_claim_it(self):
        self.create_admin()
        other = TestClient(main.app)
        answer = self.send("POST", "/setup", other, data={
            "setup_code": accounts._setup_code, "username": "mallory", "password": PASSWORD, "confirm_password": PASSWORD})
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(len(accounts.list_users()), 1)


class SetupCodeTests(AppTest):
    """The same on new installs and on ones that predate accounts."""

    def claim(self, code):
        return self.send("POST", "/setup", TestClient(main.app), data={
            "setup_code": code, "username": "robin", "password": PASSWORD, "confirm_password": PASSWORD})

    def announced(self):
        with contextlib.redirect_stderr(io.StringIO()) as printed:
            accounts.announce_setup_code()
        return re.findall(r"\b[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}\b", printed.getvalue())

    def test_an_admin_needs_the_code_from_the_log(self):
        for setup_required in ("0", "1"):
            update_settings({"setup_required": setup_required})
            [code] = self.announced()
            for guess in ("", "AAAA-AAAA-AAAA", "é"):
                answer = self.claim(guess)
                self.assertEqual((answer.status_code, answer.json()["field"]), (400, "setup_code"))
            self.assertEqual(accounts.list_users(), [])
        self.assertNotIn(code, str(logs.recent()))
        self.assertNotIn(code, self.client.get("/setup").text)
        self.assertEqual(self.claim(code.lower().replace("-", " ")).status_code, 200)

    def test_a_code_ends_with_a_restart_and_with_the_first_admin(self):
        [old], [code] = self.announced(), self.announced()
        self.assertEqual(self.claim(old).status_code, 400)
        self.assertEqual(self.claim(code).status_code, 200)
        self.assertEqual(self.claim(code).status_code, 400)
        self.assertEqual(self.announced(), [])
        self.assertEqual(self.claim("").status_code, 400)
        self.assertEqual(len(accounts.list_users()), 1)


class ProxyTests(AppTest):
    def address(self, peer, *forwarded, trusted=("172.18.0.0/16", "::1/128")):
        request = Request({"type": "http", "client": (peer, 1), "headers": [
            (b"x-forwarded-for", value.encode()) for value in forwarded]})
        with mock.patch("config.TRUSTED_PROXIES", [ipaddress.ip_network(text) for text in trusted]):
            return client_address(request)

    def test_only_a_trusted_proxy_is_believed(self):
        self.assertEqual(self.address("203.0.113.9", "198.51.100.1"), "203.0.113.9")
        self.assertEqual(self.address("172.18.0.2", "198.51.100.1", trusted=()), "172.18.0.2")
        self.assertEqual(self.address("172.18.0.2", "198.51.100.1"), "198.51.100.1")
        self.assertEqual(self.address("::ffff:172.18.0.2", "198.51.100.1"), "198.51.100.1")
        # What the visitor made up comes first, and is not used
        self.assertEqual(self.address("172.18.0.2", "10.1.1.1, 198.51.100.1, 172.18.0.3"), "198.51.100.1")
        self.assertEqual(self.address("172.18.0.2", "10.1.1.1", "198.51.100.1"), "198.51.100.1")
        self.assertEqual(self.address("172.18.0.2", "nonsense"), "172.18.0.2")
        self.assertEqual(self.address("172.18.0.2"), "172.18.0.2")

    def test_the_setting(self):
        self.assertEqual(config.TRUSTED_PROXIES, [])
        with mock.patch.dict(os.environ, TRUSTED_PROXIES="172.18.0.2, 10.0.0.0/8"):
            self.assertEqual([str(n) for n in config._networks_env("TRUSTED_PROXIES")], ["172.18.0.2/32", "10.0.0.0/8"])
        with mock.patch.dict(os.environ, TRUSTED_PROXIES="proxy"), self.assertRaisesRegex(SystemExit, "TRUSTED_PROXIES"):
            config._networks_env("TRUSTED_PROXIES")

    def test_a_flood_through_the_proxy_stops_only_whoever_sends_it(self):
        self.create_admin()

        def attempt(username, password, address):
            proxy = TestClient(main.app, client=("172.18.0.2", 1))
            return proxy.post("/sign-in", data={"username": username, "password": password},
                              headers={"X-Forwarded-For": address})

        with mock.patch("config.TRUSTED_PROXIES", [ipaddress.ip_network("172.18.0.0/16")]), \
                mock.patch("services.accounts._matches", side_effect=lambda hashed, password: password == PASSWORD):
            for number in range(100):
                attempt(f"user{number}", "wrong", "198.51.100.1")
            self.assertIn("Too many", attempt("robin", PASSWORD, "198.51.100.1").text)
            self.assertEqual(attempt("robin", PASSWORD, "198.51.100.2").status_code, 200)
            for _ in range(10):
                attempt("robin", "wrong", "198.51.100.3")
            self.assertIn("Too many", attempt("robin", PASSWORD, "198.51.100.3").text)


class ExistingInstallTests(AppTest):
    def test_nothing_is_locked_until_someone_creates_an_admin(self):
        self.assertEqual(self.add_calendar().status_code, 200)
        self.assertEqual(self.client.get("/").url.path, "/")
        self.assertEqual(len(self.client.get("/api/sources").json()), 1)
        self.assertEqual(self.client.get("/settings/integrations").url.path, "/settings/integrations")
        self.assertEqual(self.client.delete("/api/sources/1").json(), {"status": "deleted"})

    def test_admin_does_not_exist_without_accounts(self):
        self.assertEqual(self.client.get("/admin/logs").status_code, 403)
        self.assertEqual(self.client.get("/admin/logs/entries").status_code, 403)

    def test_feeds_stay_open_after_accounts_are_on(self):
        self.add_calendar()
        before = self.client.get(FEED)
        self.create_admin()
        stranger = TestClient(main.app)
        after = stranger.get(FEED)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.content, before.content)
        self.assertEqual(after.headers["content-type"], "text/calendar; charset=utf-8")
        self.assertEqual(stranger.get("/feeds/unknown.ics").status_code, 404)

    def test_everything_else_needs_a_sign_in(self):
        self.add_calendar()
        self.create_admin()
        stranger = TestClient(main.app)
        self.assertEqual(stranger.get("/sources/1/events").url.path, "/sign-in")
        for method, path in [("GET", "/api/sources"), ("DELETE", "/api/sources/1"), ("POST", "/api/sources/1/sync"),
                             ("GET", "/openapi.json"), ("GET", "/settings/export")]:
            answer = stranger.request(method, path, headers={"X-Requested-With": "fetch"})
            self.assertEqual(answer.status_code, 401, path)
        self.assertEqual(len(self.client.get("/api/sources").json()), 1)

    def test_path_tricks_do_not_open_the_api(self):
        self.create_admin()
        stranger = TestClient(main.app)
        for path in ("/feeds/../api/sources", "/feeds/%2e%2e/api/sources", "/static/..%2fapi%2fsources",
                     "/static/../db.sqlite", "//api/sources", "/feeds/..%2fdb.sqlite%00.ics"):
            answer = stranger.get(path, headers={"X-Requested-With": "fetch"})
            self.assertIn(answer.status_code, (401, 404), path)

    def test_scripts_use_basic_sign_in(self):
        self.add_calendar()
        self.create_admin()
        script = TestClient(main.app)
        self.assertEqual(script.get("/api/sources", auth=("robin", PASSWORD)).status_code, 200)
        self.assertEqual(script.post("/api/sources/1/sync", auth=("robin", PASSWORD)).status_code, 200)
        self.wait()
        self.assertEqual(script.get("/api/sources", auth=("robin", "wrong")).status_code, 401)
        self.assertEqual(script.get("/settings/calendars", auth=("robin", PASSWORD)).url.path, "/sign-in")


class OtherWebsiteTests(AppTest):
    def test_another_website_cannot_make_changes(self):
        self.add_calendar()
        for headers in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Sec-Fetch-Site": "same-site", "Origin": "http://testserver"},
                        {"Origin": "http://testserver", "X-CSRF-Token": "guess"}):
            answer = self.client.post("/sources/1/sync", headers=headers)
            self.assertEqual(answer.status_code, 403, headers)
        self.assertEqual(self.send("POST", "/sources/1/sync").status_code, 200)
        self.wait()

    def test_the_address_of_the_page_is_compared(self):
        def status(**headers):
            headers = {name.replace("_", "-"): value for name, value in headers.items()}
            return self.client.post("/settings/option/timezone", data={"value": "UTC"},
                                    headers={"X-CSRF-Token": token, **headers}).status_code

        token = self.token()
        for origin in ("http://evil.example", "null", "http://testserver:8081", "http://testserver.evil.example",
                       "https://testserver:80", ""):
            self.assertEqual(status(Origin=origin), 403, origin)
        for host, origin in (("testserver", "http://testserver"), ("TestServer:80", "http://testserver"),
                             ("home.example", "https://home.example"), ("home.example:443", "https://home.example"),
                             ("[::1]:8080", "http://[::1]:8080")):
            self.assertEqual(status(Host=host, Origin=origin), 200, origin)
        # Behind a proxy that changes the Host header
        self.assertEqual(status(Host="app:8080", Origin="http://home.example"), 403)
        self.assertEqual(status(Host="app:8080", Origin="http://home.example", X_Forwarded_Host="home.example"), 200)
        self.assertEqual(status(Host="app:8080", Origin="https://home.example", Sec_Fetch_Site="same-origin"), 200)

    def test_token_belongs_to_the_session(self):
        before = self.token()
        self.create_admin()
        answer = self.client.post("/settings/option/timezone", data={"value": "UTC"}, headers={"X-CSRF-Token": before})
        self.assertEqual(answer.status_code, 403)

    def test_next_never_leaves_the_app(self):
        self.create_admin()
        for target in ("https://evil.example", "//evil.example", "/\\evil.example"):
            answer = self.send("POST", "/sign-in", data={"username": "robin", "password": PASSWORD, "next": target})
            self.assertEqual(answer.json()["goto"], "/")


class SignInTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()

    def attempt(self, username, password):
        return self.send("POST", "/sign-in", TestClient(main.app), data={"username": username, "password": password})

    def test_error_does_not_say_which_part_was_wrong(self):
        self.assertEqual(self.attempt("robin", "wrong").json(), self.attempt("nobody", "wrong").json())

    def test_guessing_is_limited(self):
        for _ in range(10):
            self.attempt("Robin", "wrong")
        self.assertIn("Too many", self.attempt("robin", PASSWORD).json()["detail"])
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def together(self, password, number=80):
        """Send many sign-ins at once. Returns the answers and how many passwords were really checked."""
        checked = []
        real = accounts._matches

        def slow(hashed, given):
            checked.append(given)
            time.sleep(.02)
            return real(hashed, given)

        def attempt(_):
            try:
                return accounts.authenticate("robin", password, "198.51.100.1").username
            except accounts.AccountError as exc:
                return str(exc)

        with mock.patch("services.accounts._matches", side_effect=slow), ThreadPoolExecutor(number) as pool:
            answers = list(pool.map(attempt, range(number)))
        return answers, len(checked)

    def test_guesses_sent_together_are_limited_too(self):
        answers, checked = self.together("wrong")
        self.assertEqual(checked, 10)
        self.assertEqual(sum("Too many" in answer for answer in answers), 70)

    def test_a_script_may_sign_in_many_times_at_once(self):
        answers, checked = self.together(PASSWORD, 20)
        self.assertEqual(set(answers), {"robin"})
        self.assertEqual(checked, 20)
        self.assertEqual((accounts._failures, accounts._checking, accounts._present), ({}, {}, 0))

    def test_a_correct_sign_in_does_not_hand_out_new_guesses(self):
        for _ in range(9):
            self.attempt("robin", "wrong")
        self.assertEqual(self.attempt("robin", PASSWORD).status_code, 200)
        self.attempt("robin", "wrong")
        self.assertEqual(self.attempt("robin", PASSWORD).status_code, 429)

    def test_a_stranger_cannot_keep_the_owner_out(self):
        """Even from the owner's own address, which everyone behind an unknown proxy shares."""
        def owner(username, password):
            return self.send("POST", "/sign-in", known, data={"username": username, "password": password})

        accounts.create_user("Sam", "sam", "", PASSWORD)
        known = self.signed_in("robin")
        self.send("POST", "/sign-out", known)
        for _ in range(11):
            self.attempt("robin", "wrong")
        self.assertEqual(self.attempt("robin", PASSWORD).status_code, 429)
        self.assertEqual(owner("robin", PASSWORD).status_code, 200)
        # It is no way around the limit: not for another account, a made-up cookie or this browser itself
        for _ in range(10):
            self.attempt("sam", "wrong")
        self.assertEqual(owner("sam", PASSWORD).status_code, 429)
        fake = TestClient(main.app, cookies={"xcalbridge_device": f"a.{int(time.time())}." + "0" * 64})
        self.assertEqual(self.send("POST", "/sign-in", fake, data={"username": "robin", "password": PASSWORD}).status_code, 429)
        for _ in range(10):
            owner("robin", "wrong")
        self.assertEqual(owner("robin", PASSWORD).status_code, 429)

    def test_a_known_browser_is_forgotten(self):
        """After 90 days, and when the password changes, so a copied mark stops working."""
        def cookie(client):
            return next(c.value for c in client.cookies.jar if c.name == "xcalbridge_device")

        def known(value):
            with connect() as conn:
                row = conn.execute("SELECT * FROM users WHERE id = 1").fetchone()
            return bool(accounts._known_device(value, row))

        old = cookie(self.signed_in("robin"))
        self.assertTrue(known(old))
        device, issued, mark = old.split(".")
        for changed in (f"{device}.{int(issued) + 1}.{mark}", f"{device}.{mark}", f"{device}{issued}..{mark}", "", "é.1.é"):
            self.assertFalse(known(changed), changed)
        with mock.patch("services.accounts.time.time", return_value=time.time() + 90 * 24 * 3600 + 5):
            self.assertFalse(known(old))
        answer = self.send("POST", "/settings/account/password", data={
            "current_password": PASSWORD, "new_password": "a new password 1", "confirm_password": "a new password 1"})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertFalse(known(old))
        self.assertTrue(known(cookie(self.client)))  # the browser that changed it

    def test_collecting_known_browsers_gives_few_more_guesses(self):
        marks = [accounts.device_cookie(1) for _ in range(6)]
        outcomes = []
        with mock.patch("services.accounts._matches", return_value=False):
            for mark in marks:
                for _ in range(10):
                    try:
                        accounts.authenticate("robin", "wrong", "198.51.100.1", mark)
                    except accounts.AccountError as exc:
                        outcomes.append(exc.status)
        self.assertEqual((outcomes.count(400), outcomes.count(429)), (30, 30))

    def test_guessing_the_current_password_from_an_open_session_is_limited(self):
        ways = [("POST", "/settings/account/password", {"new_password": "another password", "confirm_password": "another password"}),
                ("POST", "/settings/account/profile", {"username": "robin2"}),
                ("POST", "/settings/account/delete", {"typed_username": "robin"})]
        for method, path, data in ways:
            accounts._failures.clear()
            codes = [self.send(method, path, data={**data, "current_password": "wrong"}).status_code for _ in range(11)]
            self.assertEqual(codes, [400] * 10 + [429], path)
            # The other forms share the count, and the right password does not get past it
            for method_, path_, data_ in ways:
                answer = self.send(method_, path_, data={**data_, "current_password": PASSWORD})
                self.assertEqual(answer.status_code, 429, path_)
        # Signing in is counted apart
        self.assertEqual(self.attempt("robin", PASSWORD).status_code, 200)

    def test_nothing_is_hashed_for_a_stranger_who_cannot_succeed(self):
        accounts._setup_code = "AAAA"
        form = {"username": "x", "password": PASSWORD, "confirm_password": PASSWORD, "setup_code": "AAAA"}
        taken = {**form, "username": "robin"}
        invite = self.send("POST", "/admin/invites", data={}).json()["link"]["path"]
        with mock.patch("services.accounts._hash", side_effect=AssertionError("hashed")):
            for path, data in (("/setup", form), ("/invite/unknown", form), (invite, taken)):
                self.assertEqual(self.send("POST", path, TestClient(main.app), data=data).status_code, 400, path)
            with mock.patch("services.accounts.any_users", return_value=False):
                answer = self.send("POST", "/setup", TestClient(main.app), data={**form, "setup_code": "BBBB"})
            self.assertEqual(answer.json()["field"], "setup_code")

    def test_one_invite_cannot_keep_the_server_hashing(self):
        token = self.send("POST", "/admin/invites", data={}).json()["link"]["path"].rsplit("/")[-1]
        codes = []
        with mock.patch("services.accounts._hash", return_value="x") as hashed, \
                mock.patch("services.invites.use", side_effect=accounts.AccountError("used")):
            for n in range(12):
                with self.assertRaises(accounts.AccountError) as caught:
                    accounts.create_user("", f"new{n}", "", PASSWORD, invite=token)
                codes.append(caught.exception.status)
        self.assertEqual((hashed.call_count, codes.count(429)), (5, 7))

    def test_long_values_are_refused_before_anything_is_kept(self):
        for path in ("/sign-in", "/setup", "/invite/x"):
            for data in ({"username": "a" * 70_000}, {"username": "robin", "password": "a" * 70_000}):
                answer = self.send("POST", path, TestClient(main.app), data=data)
                self.assertEqual(answer.status_code, 413, path)
        self.assertEqual(accounts._failures, {})
        self.attempt("a" * 60_000, "wrong")
        self.assertLess(max(len(key[1]) for key in accounts._failures), 100)

    def test_junk_neither_resets_nor_fills_the_counters(self):
        def guess(username, password, address):
            try:
                return accounts.authenticate(username, password, address).username
            except accounts.AccountError as exc:
                return type(exc).__name__

        with mock.patch("services.accounts._matches", side_effect=lambda hashed, given: given == PASSWORD):
            for _ in range(10):
                guess("robin", "wrong", "198.51.100.1")
            for number in range(6000):
                guess(f"junk{number}", "wrong", f"100.64.{number // 250}.{number % 250}")
            self.assertEqual(guess("robin", PASSWORD, "198.51.100.1"), "TooManyAttempts")
            self.assertEqual(guess("robin", PASSWORD, "203.0.113.9"), "robin")

    def test_only_a_few_passwords_are_hashed_at_once(self):
        """Every way to have a password hashed shares three places and a short queue."""
        running, most = [], []
        gate = threading.Event()

        def slow(*_):
            running.append(1)
            most.append(len(running))
            gate.wait(20)
            running.pop()
            return True

        def outcome(work):
            try:
                work()
                return 200
            except accounts.AccountError as exc:
                return exc.status

        ways = [lambda n=n: accounts.authenticate(f"junk{n}", "wrong", f"198.51.100.{n}") for n in range(20)]
        robin = accounts.get_user(1)
        ways += [lambda n=n: accounts.confirm_password(robin, "wrong", accounts.Session("x", 0, 0)) for n in range(20)]
        ways += [lambda n=n: accounts.create_user("", f"new{n}", "", PASSWORD) for n in range(20)]
        ways += [lambda n=n: accounts.reset_password("nobody", PASSWORD) for n in range(20)]
        hasher = mock.Mock(hash=mock.Mock(side_effect=lambda _: slow() and "x"), verify=mock.Mock(side_effect=slow))
        with mock.patch("services.accounts._hasher", hasher), ThreadPoolExecutor(80) as pool:
            work = [pool.submit(outcome, way) for way in ways]
            deadline = time.monotonic() + 10
            while sum(job.done() for job in work) < 80 - 23 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([job.result() for job in work if job.done()], [429] * (80 - 23))
            # The rest of the app answers meanwhile, and says so to browsers, scripts and first setup
            self.assertEqual(self.client.get("/healthz").status_code, 200)
            self.assertEqual(self.attempt("robin", PASSWORD).status_code, 429)
            script = TestClient(main.app)
            self.assertEqual(script.get("/api/sources", auth=("robin", PASSWORD)).status_code, 429)
            self.assertEqual(self.send("POST", "/admin/users", data={"username": "alex", "password": PASSWORD}).status_code, 429)
            with mock.patch("services.accounts.any_users", return_value=False), \
                    mock.patch("services.accounts._setup_code", "AAAA"):
                self.assertEqual(self.send("POST", "/setup", TestClient(main.app), data={
                    "setup_code": "AAAA", "username": "x", "password": PASSWORD, "confirm_password": PASSWORD}).status_code, 429)
            gate.set()
        self.assertEqual(max(most), 3)
        self.assertEqual(accounts._present, 0)
        self.assertEqual(self.attempt("robin", PASSWORD).status_code, 200)

    def test_one_home_with_ipv6_counts_as_one(self):
        self.assertEqual(accounts._keys("a", "2001:db8::1"), accounts._keys("a", "2001:db8::ffff"))
        self.assertNotEqual(accounts._keys("a", "2001:db8::1"), accounts._keys("a", "2001:db8:0:1::1"))

    def test_cookie(self):
        answer = self.attempt("robin", PASSWORD)
        cookie = answer.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        self.assertNotIn("Secure", cookie)
        client = TestClient(main.app, headers={"X-Forwarded-Proto": "https"})
        answer = client.post("/sign-in", data={"username": "robin", "password": PASSWORD})
        self.assertIn("Secure", answer.headers["set-cookie"])

    def test_token_is_stored_hashed(self):
        token = self.client.cookies["xcalbridge_session"]
        with connect() as conn:
            stored = [row[0] for row in conn.execute("SELECT token_hash FROM sessions")]
        self.assertNotIn(token, stored)

    def test_sessions_end(self):
        now = int(time.time())
        for column, value in (("last_seen", now - accounts.IDLE_SECONDS - 5), ("created_at", now - accounts.MAX_SECONDS - 5)):
            client = self.signed_in("robin")
            self.assertEqual(client.get("/api/sources").status_code, 200)
            with connect() as conn:
                conn.execute(f"UPDATE sessions SET {column} = ?", (value,))
            self.assertEqual(client.get("/api/sources").status_code, 401)

    def test_sign_out(self):
        self.assertEqual(self.send("POST", "/sign-out").status_code, 200)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)


class PeopleTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()
        answer = self.send("POST", "/admin/users", data={"username": "sam", "name": "Sam", "password": PASSWORD})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.sam = self.signed_in("sam")

    def edit(self, user_id=2, **changes):
        data = {"username": "sam", "name": "Sam", "password": ""}
        data.update(changes)
        return self.send("POST", f"/admin/users/{user_id}", data=data)

    def snapshot(self):
        with connect() as conn:
            return [[tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]
                    for table in ("users", "invites", "identities")] + [
                    [row[0] for row in conn.execute("SELECT token_hash FROM sessions ORDER BY 1")]]

    # Everything that hands out lasting access
    GRANTS = [("/admin/users", {"username": "alex", "password": "another long one", "is_admin": "true"}),
              ("/admin/users/2", {"username": "sam", "name": "Sam", "is_admin": "true"}),
              ("/admin/users/2", {"username": "sam", "name": "Sam", "password": "another long one"}),
              ("/admin/users/2", {"username": "sam", "name": "Sam", "password": "another long one", "is_admin": "true"}),
              ("/admin/users/2", {"username": "sam", "name": "Sam", "password": "another long one", "disabled": "true"}),
              ("/admin/users/1", {"username": "robin", "name": "Robin", "is_admin": "true", "password": "another long one"}),
              ("/admin/invites", {"note": "x", "is_admin": "true"})]

    def test_giving_access_needs_the_admins_own_password(self):
        before = self.snapshot()
        with mock.patch("services.accounts._hash", side_effect=AssertionError("hashed")):
            for path, data in self.GRANTS:
                for given in ({}, {"current_password": ""}, {"current_password": "wrong password"}):
                    accounts._failures.clear()
                    answer = self.send("POST", path, data={**data, **given})
                    self.assertEqual((answer.status_code, answer.json()["field"]), (400, "current_password"), (path, data))
                    self.assertEqual(self.snapshot(), before, (path, data))
        # The password of the person being changed is not the admin's
        accounts.update_user(2, "Sam", "sam", "", "password of sam", False, False, confirmed=True)
        self.assertEqual(self.edit(is_admin="true", current_password="password of sam").status_code, 400)
        for path, data in self.GRANTS:
            accounts.update_user(2, "Sam", "sam", "", "", False, False)
            before = self.snapshot()
            answer = self.send("POST", path, data={**data, "current_password": PASSWORD})
            self.assertEqual(answer.status_code, 200, (path, data, answer.text))
            self.assertNotEqual(self.snapshot(), before)
            if path == "/admin/users/1":
                accounts.update_user(1, "Robin", "robin", "", PASSWORD, True, False, confirmed=True)
                self.client = self.signed_in("robin")
        self.assertTrue(accounts.get_user(3).is_admin)

    def test_an_admin_without_a_password_is_refused(self):
        accounts.update_user(2, "Sam", "sam", "", "", True, False, confirmed=True)
        sam = self.signed_in("sam")
        with connect() as conn:  # as if single sign-on had made the account
            conn.execute("UPDATE users SET password_hash = '' WHERE id = 2")
        before = self.snapshot()
        nothing = AssertionError("hashed")
        with mock.patch("services.accounts._hash", side_effect=nothing), mock.patch("services.accounts._matches", side_effect=nothing):
            for path, data in self.GRANTS:
                for given in ("", PASSWORD):
                    if path == "/admin/users/2" and "password" not in data:
                        path, data = "/admin/users/1", {"username": "robin", "password": "another long one", "is_admin": "true"}
                    answer = self.send("POST", path, sam, data={**data, "current_password": given})
                    self.assertEqual(answer.status_code, 400, (path, data))
                    self.assertRegex(answer.json()["detail"], "another instance admin .* reset-password")
        self.assertEqual(self.snapshot(), before)
        for path in ("/admin/users/new", "/admin/users/1/edit", "/admin/invites/new"):
            page = sam.get(path).text
            self.assertIn("Your account has no password", page)
            self.assertNotIn('name="current_password"', page)
            self.assertIn('name="current_password"', self.client.get(path).text)

    def test_guessing_the_admins_password_is_limited(self):
        before = self.snapshot()
        codes = [self.send("POST", path, data={**data, "current_password": "wrong"}).status_code
                 for path, data in (self.GRANTS * 2)[:11]]
        self.assertEqual(codes, [400] * 10 + [429])
        with mock.patch("services.accounts._matches", side_effect=AssertionError("hashed")):
            for path, data in self.GRANTS:
                answer = self.send("POST", path, data={**data, "current_password": PASSWORD})
                self.assertEqual(answer.status_code, 429, (path, data))
        self.assertEqual(self.snapshot(), before)
        # It is the same count as in the person's own settings, and other work goes on
        answer = self.send("POST", "/settings/account/password", data={
            "current_password": PASSWORD, "new_password": "another long one", "confirm_password": "another long one"})
        self.assertEqual(answer.status_code, 429)
        self.assertEqual(self.edit(name="Samuel").status_code, 200)

    def test_a_stolen_session_cannot_use_up_the_owners_tries(self):
        stolen, elsewhere = self.client, self.signed_in("robin")
        form = {"new_password": "another long one", "confirm_password": "another long one"}
        ways = [("/settings/account/password", form), ("/settings/account/profile", {"username": "robin2"}),
                ("/settings/account/delete", {}), *self.GRANTS]
        for path, data in ways:
            accounts._failures.clear()
            for _ in range(10):
                self.assertEqual(self.send("POST", path, stolen, data={**data, "current_password": "wrong"}).status_code, 400)
            self.assertEqual(self.send("POST", path, stolen, data={**data, "current_password": PASSWORD}).status_code, 429)
            answer = self.send("POST", path, elsewhere, data={**data, "current_password": "wrong"})
            self.assertEqual(answer.status_code, 400, path)
        # Only the stored hash of the session is kept, and the owner can still change the password
        token = stolen.cookies["xcalbridge_session"]
        self.assertNotIn(token, str(accounts._failures))
        self.assertEqual(len(accounts._failures), 2)
        answer = self.send("POST", ways[0][0], elsewhere, data={**form, "current_password": PASSWORD})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(stolen.get("/api/sources").status_code, 401)

    def test_other_changes_need_no_password(self):
        with mock.patch("services.accounts._matches", side_effect=AssertionError("asked")):
            for path, data in [("/admin/users", {"username": "alex", "password": "another long one"}),
                               ("/admin/invites", {"note": "x"}),
                               ("/admin/users/2", {"username": "sam", "disabled": "true"}),
                               ("/admin/users/2", {"username": "sam", "name": "Samuel"}),
                               ("/admin/users/1", {"username": "robin", "name": "Rob", "is_admin": "true"})]:
                self.assertEqual(self.send("POST", path, data=data).status_code, 200, (path, data))
            accounts.update_user(2, "Sam", "sam", "", "", True, False, confirmed=True)
            self.assertEqual(self.edit().status_code, 200)
        self.assertFalse(accounts.get_user(2).is_admin)

    def test_a_role_that_changed_meanwhile_is_not_given_back(self):
        """The page saw an admin, who was demoted before this was saved."""
        with self.assertRaises(accounts.AccountError):
            accounts.update_user(2, "Sam", "sam", "", "", True, False)
        self.assertFalse(accounts.get_user(2).is_admin)

    def test_a_user_is_refused_admin_work(self):
        self.assertEqual(self.sam.get("/admin/users").status_code, 403)
        self.assertEqual(self.sam.get("/admin/logs/entries").status_code, 403)
        for path in ("/settings", "/settings/calendars", "/settings/integrations", "/settings/nonsense"):
            page = self.sam.get(path)
            self.assertEqual(page.url.path, "/settings/appearance", path)
            self.assertNotIn("/settings/calendars", page.text)
        for method, path in [("POST", "/admin/users"), ("POST", "/admin/users/1"), ("DELETE", "/admin/users/1"),
                             ("POST", "/settings/ollama"), ("DELETE", "/settings/ollama"), ("POST", "/api/test-ollama"),
                             *(("POST", f"/settings/option/{key}") for key in (
                                 "allow_private_links", "address_lookup", "timezone", "sync_interval_hours",
                                 "default_event_duration_minutes", "nonsense"))]:
            self.assertEqual(self.send(method, path, self.sam).status_code, 403, path)
        self.assertEqual(self.send("POST", "/settings/option/timezone", data={"value": "UTC"}).status_code, 200)

    def test_disable_reset_and_role_change_end_sessions(self):
        for change in ({"disabled": "true"}, {}, {"password": "another long one", "current_password": PASSWORD},
                       {"is_admin": "true", "current_password": PASSWORD}):
            self.assertEqual(self.edit(**change).status_code, 200)
            self.assertEqual(self.sam.get("/api/sources").status_code, 401, change)
            if "disabled" in change:
                answer = self.send("POST", "/sign-in", TestClient(main.app), data={"username": "sam", "password": PASSWORD})
                self.assertEqual(answer.status_code, 400)
                self.edit()
                self.sam = self.signed_in("sam")
                self.edit(name="Samuel")
                self.assertEqual(self.sam.get("/api/sources").status_code, 200)
                self.edit(password=PASSWORD, current_password=PASSWORD)
            else:
                self.sam = self.signed_in("sam", "another long one" if change else PASSWORD)

    def test_the_last_admin_stays(self):
        robin = {"username": "robin", "name": "Robin"}
        self.assertEqual(self.edit(1, **robin).status_code, 400)
        self.assertEqual(self.edit(1, **robin, is_admin="true", disabled="true").status_code, 400)
        self.assertEqual(self.send("DELETE", "/admin/users/1").status_code, 400)
        answer = self.send("POST", "/settings/account/delete", data={"current_password": PASSWORD})
        self.assertEqual(answer.status_code, 400)
        self.assertTrue(accounts.get_user(1).is_admin)

    def test_own_account(self):
        def post(path, **data):
            return self.send("POST", f"/settings/account/{path}", self.sam, data=data)

        self.assertEqual(post("profile", name="Sam B", username="sam").status_code, 200)
        self.assertEqual(post("profile", name="Sam B", username="sammy").json()["field"], "current_password")
        self.assertEqual(post("profile", name="Sam B", username="ROBIN", current_password=PASSWORD).json()["field"], "username")
        self.assertEqual(post("profile", name="Sam B", username="sammy", current_password=PASSWORD).status_code, 200)
        other = self.signed_in("sammy")
        self.assertEqual(post("password", current_password="no", new_password="b" * 10, confirm_password="b" * 10).status_code, 400)
        self.assertEqual(post("password", current_password=PASSWORD, new_password="short", confirm_password="short").status_code, 400)
        self.assertEqual(post("password", current_password=PASSWORD, new_password="b" * 10, confirm_password="b" * 10).status_code, 200)
        self.assertEqual(other.get("/api/sources").status_code, 401)
        self.assertEqual(self.sam.get("/api/sources").status_code, 200)
        self.assertEqual(post("delete", current_password="b" * 10).status_code, 200)
        self.assertEqual(len(accounts.list_users()), 1)

    def test_reset_from_the_command_line(self):
        self.edit(disabled="true")
        accounts.reset_password("SAM", "a new long password")
        self.signed_in("sam", "a new long password")
        with self.assertRaises(accounts.AccountError):
            accounts.reset_password("nobody", "a new long password")


class InviteTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()

    def invite(self, **data):
        answer = self.send("POST", "/admin/invites", data={"note": "Sam", "current_password": PASSWORD if data else "", **data})
        self.assertEqual(answer.status_code, 200, answer.text)
        return answer.json()["link"]["path"]

    def accept(self, path, username="sam", client=None):
        return self.send("POST", path, client or TestClient(main.app), data={
            "username": username, "password": PASSWORD, "confirm_password": PASSWORD})

    def test_works_once(self):
        path = self.invite()
        self.assertIn("Sam", self.client.get("/admin/users").text)
        with connect() as conn:
            self.assertNotIn(path.rsplit("/")[-1], str([tuple(row) for row in conn.execute("SELECT * FROM invites")]))
        sam = TestClient(main.app)
        self.assertIn("Create your account", sam.get(path).text)
        self.assertEqual(self.accept(path, "ROBIN").json()["field"], "username")
        self.assertEqual(self.accept(path, client=sam).status_code, 200)
        self.assertEqual(sam.get("/api/sources").status_code, 200)
        self.assertFalse(accounts.get_user(2).is_admin)
        self.assertEqual(TestClient(main.app).get(path).status_code, 404)
        self.assertEqual(self.accept(path, "alex").status_code, 400)
        self.assertEqual(len(accounts.list_users()), 2)

    def test_two_people_at_once(self):
        token = self.invite().rsplit("/")[-1]

        def take(number):
            try:
                return accounts.create_user("", f"user{number}", "", PASSWORD, invite=token)
            except accounts.AccountError:
                return None

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(bool(user) for user in pool.map(take, range(8))), 1)

    def test_expires_and_can_be_revoked(self):
        first, second, third = self.invite(), self.invite(is_admin="true"), self.invite()
        with connect() as conn:
            ends = conn.execute("SELECT expires_at FROM invites WHERE id = 1").fetchone()[0]
            days = datetime.fromisoformat(ends) - datetime.now(timezone.utc)
            self.assertAlmostEqual(days.total_seconds(), 7 * 24 * 3600, delta=60)
            conn.execute("UPDATE invites SET expires_at = '2020-01-01T00:00:00+00:00' WHERE id = 1")
        self.assertEqual(self.accept(first).status_code, 400)
        self.assertEqual(self.send("DELETE", "/admin/invites/3").status_code, 200)
        self.assertEqual(self.accept(third).status_code, 400)
        self.assertEqual(self.accept(second).status_code, 200)
        self.assertTrue(accounts.get_user(2).is_admin)

    def test_ends_with_the_admin_who_made_it(self):
        self.accept(self.invite(is_admin="true"))
        sam = self.signed_in("sam")
        path = self.send("POST", "/admin/invites", sam, data={}).json()["link"]["path"]
        self.send("POST", "/admin/users/2", data={"username": "sam"})
        self.assertEqual(self.accept(path, "alex").status_code, 400)
        # For good, also when they become an admin again
        self.send("POST", "/admin/users/2", data={"username": "sam", "is_admin": "true", "current_password": PASSWORD})
        self.assertEqual(self.accept(path, "alex").status_code, 400)
        path = self.send("POST", "/admin/invites", self.signed_in("sam"), data={}).json()["link"]["path"]
        for disabled in ("true", ""):
            self.send("POST", "/admin/users/2", data={"username": "sam", "is_admin": "true", "disabled": disabled})
            self.assertEqual(self.accept(path, "alex").status_code, 400)
        # A change that keeps the role keeps the invites
        path = self.send("POST", "/admin/invites", self.signed_in("sam"), data={}).json()["link"]["path"]
        self.send("POST", "/admin/users/2", data={"username": "sam", "name": "Sam", "is_admin": "true"})
        self.assertEqual(self.accept(path, "alex").status_code, 200)

    def test_only_admins_invite(self):
        sam = TestClient(main.app)
        self.accept(self.invite(), client=sam)
        self.assertEqual(self.send("POST", "/admin/invites", sam, data={}).status_code, 403)
        self.assertEqual(self.send("DELETE", "/admin/invites/1", sam).status_code, 403)


class AvatarTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()
        accounts.create_user("Sam", "sam", "", PASSWORD)

    def picture(self, kind="PNG", size=(900, 300), **options):
        buffer = io.BytesIO()
        Image.new("RGB", size, "red").save(buffer, kind, **options)
        return buffer.getvalue()

    def upload(self, data, client=None):
        return self.send("POST", "/settings/account/avatar", client, files={"picture": ("a.png", data)})

    def test_is_drawn_again_and_shown(self):
        exif = Image.Exif()
        exif[0x010E] = "a private note"
        for kind in ("PNG", "JPEG", "WEBP"):
            self.assertEqual(self.upload(self.picture(kind, exif=exif)).status_code, 200, kind)
            stored = self.client.get("/avatar/1")
            self.assertEqual(stored.headers["content-type"], "image/jpeg")
            self.assertNotIn(b"private note", stored.content)
            with Image.open(io.BytesIO(stored.content)) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (256, 256)))
        self.assertIn("/avatar/1?v=", self.client.get("/settings/account").text)
        self.assertIn("/avatar/1?v=", self.client.get("/admin/users").text)
        self.assertEqual(self.send("DELETE", "/settings/account/avatar").status_code, 200)
        self.assertEqual(self.client.get("/avatar/1").status_code, 404)

    def test_other_files_are_refused(self):
        gif = self.picture("GIF")
        for data in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", gif, self.picture()[:60],
                     self.picture(size=(1025, 1)), b"x" * (2 * 1024 * 1024 + 1)):
            self.assertEqual(self.upload(data).status_code, 400, data[:20])

    def test_a_huge_picture_is_refused_before_it_is_unpacked(self):
        with mock.patch("PIL.ImageFile.ImageFile.load", side_effect=AssertionError("unpacked")):
            answer = self.upload(self.picture(size=(6000, 6000)))
        self.assertEqual((answer.status_code, "1024" in answer.text), (400, True))

    def test_one_picture_at_a_time_with_a_short_queue(self):
        running, most, gate = [], [], threading.Event()

        def slow(data):
            running.append(1)
            most.append(len(running))
            gate.wait(20)
            running.pop()
            return b"x"

        def outcome(_):
            try:
                avatars.save(1, io.BytesIO(b"x"))
                return 200
            except UserError as exc:
                return exc.status

        with mock.patch("services.avatars._redraw", slow), ThreadPoolExecutor(20) as pool:
            work = [pool.submit(outcome, n) for n in range(20)]
            deadline = time.monotonic() + 10
            while sum(job.done() for job in work) < 9 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual([job.result() for job in work if job.done()], [429] * 9)
            gate.set()
        self.assertEqual((max(most), [job.result() for job in work].count(200)), (1, 11))

    def test_a_turned_photo_stands_upright(self):
        photo = Image.new("RGB", (400, 400), "red")
        photo.paste("blue", (0, 0, 400, 200))
        exif = Image.Exif()
        exif[0x0112] = 3  # upside down
        buffer = io.BytesIO()
        photo.save(buffer, "JPEG", exif=exif)
        self.upload(buffer.getvalue())
        with Image.open(io.BytesIO(self.client.get("/avatar/1").content)) as image:
            self.assertGreater(image.getpixel((128, 20))[0], 200)

    def test_who_sees_it(self):
        sam = self.signed_in("sam")
        self.upload(self.picture())
        self.upload(self.picture(), sam)
        self.assertEqual(sam.get("/avatar/2").status_code, 200)
        self.assertEqual(sam.get("/avatar/1").status_code, 404)
        self.assertEqual(self.client.get("/avatar/2").status_code, 200)
        self.assertEqual(TestClient(main.app).get("/avatar/1", headers={"X-Requested-With": "fetch"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
