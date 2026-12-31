"""Who can do what, before and after the first account exists."""

from __future__ import annotations

import time
import unittest

from fastapi.testclient import TestClient

# First, because it points the app at a temporary folder
from tests.base import PASSWORD, AppTest

import main
from database import connect
from services import accounts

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
            "username": "mallory", "password": PASSWORD, "confirm_password": PASSWORD})
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(len(accounts.list_users()), 1)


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

    def test_a_user_is_refused_admin_work(self):
        self.assertEqual(self.sam.get("/admin/users").status_code, 403)
        self.assertEqual(self.sam.get("/admin/logs/entries").status_code, 403)
        self.assertEqual(self.sam.get("/settings/integrations").url.path, "/settings/calendars")
        for method, path in [("POST", "/admin/users"), ("POST", "/admin/users/1"), ("DELETE", "/admin/users/1"),
                             ("POST", "/settings/ollama"), ("DELETE", "/settings/ollama"), ("POST", "/api/test-ollama"),
                             ("POST", "/settings/option/allow_private_links"), ("POST", "/settings/option/address_lookup")]:
            self.assertEqual(self.send(method, path, self.sam).status_code, 403, path)
        self.assertEqual(self.send("POST", "/settings/option/timezone", self.sam, data={"value": "UTC"}).status_code, 200)

    def test_disable_reset_and_role_change_end_sessions(self):
        for change in ({"disabled": "true"}, {}, {"password": "another long one"}, {"is_admin": "true"}):
            self.assertEqual(self.edit(**change).status_code, 200)
            self.assertEqual(self.sam.get("/api/sources").status_code, 401, change)
            if "disabled" in change:
                answer = self.send("POST", "/sign-in", TestClient(main.app), data={"username": "sam", "password": PASSWORD})
                self.assertEqual(answer.status_code, 400)
                self.edit()
                self.sam = self.signed_in("sam")
                self.edit(name="Samuel")
                self.assertEqual(self.sam.get("/api/sources").status_code, 200)
                self.edit(password=PASSWORD)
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


if __name__ == "__main__":
    unittest.main()
