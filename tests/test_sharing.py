"""Whose calendars are whose, and who else may see them."""

from __future__ import annotations

import json
import re
import sqlite3
import unittest
from unittest import mock

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

# First, because it points the app at a temporary folder
from tests.base import CSV, PASSWORD, AppTest

import database
import main
from config import DATA_DIR, FEEDS_DIR
from database import connect, get_source, init_db, list_sources
from routes import admin, api, auth, feeds, preferences, ui
from services import accounts, logs, sync
from services.errors import UserError

MODULES = (admin, api, auth, feeds, preferences, ui)
ROUTES = [route for module in MODULES for route in module.router.routes if isinstance(route, APIRoute)]
NAME = "Billy Soccer Spring 27"
FEED = "/feeds/billy_soccer_spring_27.ics"
LINK = "http://10.0.0.1/private-key-123.csv"
FORM = {"kid_name": "Billy", "sport": "Soccer", "season": "Spring", "year": "2027", "source_type": "csv_upload"}
# Anything that would tell someone about Robin's calendar
TRACES = ("Billy Soccer", "billy_soccer", "Lions", "Memorial", "private-key-123")


class SharingTest(AppTest):
    """Robin and Alex are admins, and Sam is not. The calendar is Robin's."""

    def setUp(self):
        super().setUp()
        self.create_admin()
        self.robin = self.client
        accounts.create_user("Alexandra Stone", "alex", "", PASSWORD, is_admin=True)
        accounts.create_user("Samuel Reed", "sam", "", PASSWORD)
        self.alex, self.sam = self.signed_in("alex"), self.signed_in("sam")
        self.add(self.robin)

    def add(self, client, **changes):
        answer = self.send("POST", "/sources/create", client, data={**FORM, **changes}, files={"file": ("a.csv", CSV)})
        self.assertEqual(answer.status_code, 200, answer.text)
        self.wait()

    def share(self, username="sam", access="view", client=None, **changes):
        return self.send("POST", "/sources/1/share", client or self.robin, data={"username": username, "access": access, **changes})

    def names(self, client):
        return [source["name"] for source in client.get("/api/sources").json()]


class PrivateTests(SharingTest):
    def test_every_route_answers_as_if_it_did_not_exist(self):
        routes = [(method, route.path) for route in ROUTES
                  if "{source_id}" in route.path for method in route.methods]
        self.assertGreater(len(routes), 9)
        before = [source.model_dump() for source in list_sources()]
        form = {**FORM, "kid_name": "Changed", "username": "alex", "access": "edit"}
        for client in (self.sam, self.alex):
            for method, path in routes:
                answers = []
                for source_id in ("1", "999"):
                    body = {} if method in ("GET", "DELETE") else {"data": form}
                    answer = self.send(method, path.replace("{source_id}", source_id), client, **body)
                    self.assertEqual(answer.status_code, 404, (method, path))
                    answers.append(answer.text)
                    page = client.get(path.replace("{source_id}", source_id))
                    answers.append(re.sub('content="[^"]*"', "", page.text))
                self.assertEqual(answers[:2], answers[2:], (method, path))
        self.wait()
        self.assertEqual([source.model_dump() for source in list_sources()], before)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0], 0)

    def test_preview_does_not_read_the_file(self):
        for source_id in ("1", "999"):
            answer = self.send("POST", "/preview", self.alex, data={"source_type": "csv_upload", "source_id": source_id})
            self.assertEqual(answer.status_code, 404)
            self.assertNotIn("Lions", answer.text)
        self.assertIn("Lions", self.send("POST", "/preview", data={"source_type": "csv_upload", "source_id": "1"}).text)

    def test_nothing_shows_anywhere(self):
        self.send("POST", "/api/sources/1/sync")
        self.wait()
        with connect() as conn:
            conn.execute("UPDATE sources SET source_type = 'csv_url', source_url = ? WHERE id = 1", (LINK,))
        for problem in (ValueError, UserError):  # only the second is for its owner to read
            with mock.patch("services.sync._read_schedule", side_effect=problem(f"Billy played the Lions: {LINK}")):
                self.send("POST", "/api/sources/1/sync")
                self.wait()
        self.assertIn("Lions", self.robin.get("/").text)
        pages = [route.path for route in ROUTES if "GET" in route.methods and "{" not in route.path]
        self.assertGreater(len(pages), 15)
        pages += [f"/settings/{tab}" for tab in ("calendars", "integrations", "appearance", "account", "data")]
        pages += [f"/admin/{tab}" for tab in ("users", "sign-in", "logs")]
        pages += ["/admin/users/1/edit", "/admin/users/1/delete", "/admin/logs/entries?show=errors", "/avatar/1"]
        for client in (self.sam, self.alex):
            for path in pages:
                text = client.get(path).text
                for trace in TRACES:
                    self.assertNotIn(trace, text, path)
        self.assertEqual(self.alex.get("/api/sources").json(), [])
        self.assertEqual(self.alex.get("/settings/export").json(), {"calendars": []})
        self.assertIn("No calendars yet", self.alex.get("/").text)
        self.assertIn("Could not sync calendar 1", str(logs.recent("errors")))

    def test_the_routes_never_ask_for_everyones_calendars(self):
        for module in MODULES:
            for name in ("list_sources", "get_source", "get_source_by_slug", "database"):
                self.assertFalse(hasattr(module, name), (module, name))

    def test_the_feed_needs_no_sign_in(self):
        self.assertIn("Lions", TestClient(main.app).get(FEED).text)

    def test_everything_still_syncs_by_itself(self):
        self.add(self.sam, kid_name="Casey")
        with mock.patch("services.sync._sync") as synced:
            sync.sync_all_sources()
        self.assertEqual(synced.call_count, 2)

    def test_an_address_that_is_taken_tells_little(self):
        self.add(self.robin)
        self.assertEqual({s["feed_url"] for s in self.robin.get("/api/sources").json()},
                         {FEED, "/feeds/billy_soccer_spring_27_2.ics"})
        self.add(self.sam)
        self.add(self.sam)
        for source in self.sam.get("/api/sources").json():
            self.assertRegex(source["feed_url"], r"^/feeds/billy_soccer_spring_27_[0-9a-f]{8}\.ics$")

    def test_basic_sign_in_sees_the_same(self):
        for username, expected in (("robin", [NAME]), ("alex", []), ("sam", [])):
            answer = TestClient(main.app).get("/api/sources", auth=(username, PASSWORD))
            self.assertEqual([source["name"] for source in answer.json()], expected)


class ShareTests(SharingTest):
    def test_viewing(self):
        with connect() as conn:
            conn.execute("UPDATE sources SET source_type = 'csv_url', source_url = ?, status = 'error', error_message = ?",
                         (LINK, f"No answer from {LINK}"))
        self.assertEqual(self.share("  SAM ").status_code, 200)
        shown = self.sam.get("/api/sources").json()[0]
        self.assertEqual((shown["name"], shown["owner"], shown["access"], shown["feed_url"], shown["shared_with"]),
                         (NAME, "robin", "view", FEED, 0))
        for page in (self.sam.get("/").text, self.sam.get("/sources/1/events").text):
            self.assertIn("Shared by robin", page)
            self.assertIn(FEED, page)
            for control in ("sync-1", "edit-1", "share-1"):
                self.assertNotIn(f'id="{control}"', page)
        self.assertIn("Lions", self.sam.get("/sources/1/events").text)
        for path in ("/", "/sources/1/events", "/api/sources"):
            self.assertNotIn("private-key-123", self.sam.get(path).text)
        before = get_source(1)
        for method, path in (("GET", "/sources/1/edit"), ("GET", "/sources/1/form"), ("POST", "/sources/1/update"),
                             ("POST", "/sources/1/sync"), ("DELETE", "/sources/1"), ("GET", "/sources/1/share"),
                             ("POST", "/sources/1/share"), ("PUT", "/api/sources/1"), ("POST", "/api/sources/1/sync"),
                             ("DELETE", "/api/sources/1")):
            self.assertEqual(self.send(method, path, self.sam).status_code, 403, (method, path))
        preview = self.send("POST", "/preview", self.sam, data={"source_type": "csv_upload", "source_id": "1"})
        self.assertEqual(preview.status_code, 403)
        self.assertEqual(get_source(1), before)
        self.assertEqual(self.names(self.alex), [])

    def test_editing(self):
        self.share(access="edit")
        page = self.sam.get("/").text
        self.assertIn('id="edit-1"', page)
        self.assertIn('id="sync-1"', page)
        self.assertNotIn("Delete calendar", self.sam.get("/sources/1/form").text)
        self.assertIn("Delete calendar", self.robin.get("/sources/1/form").text)
        self.assertEqual(self.send("POST", "/sources/1/update", self.sam, data={**FORM, "kid_name": "Bill"}).status_code, 200)
        self.wait()
        self.assertEqual(self.send("POST", "/api/sources/1/sync", self.sam).status_code, 200)
        self.wait()
        answer = self.send("PUT", "/api/sources/1", self.sam, data={"sport": "Tennis"}).json()
        self.assertEqual((answer["name"], answer["access"], answer["owner"]), ("Bill Tennis Spring 27", "edit", "robin"))
        for method, path in (("DELETE", "/sources/1"), ("DELETE", "/api/sources/1"), ("GET", "/sources/1/share"),
                             ("POST", "/sources/1/share")):
            self.assertEqual(self.send(method, path, self.sam, **({"data": {"username": "alex"}} if method == "POST" else {})).status_code, 403)
        self.assertEqual(self.names(self.robin), ["Bill Tennis Spring 27"])
        self.assertEqual(self.names(self.alex), [])

    def test_changing_and_removing(self):
        self.share()
        self.share("alex", "edit")
        page = self.robin.get("/sources/1/share").text
        self.assertRegex(page, r'(?s)name="person-2".*?value="edit" selected.*?name="person-3".*?value="view" selected')
        self.assertIn("Shared with 2", self.robin.get("/").text)
        self.assertEqual(self.share("", **{"person-2": "view", "person-3": "remove"}).status_code, 200)
        self.assertEqual(self.sam.get("/sources/1/events").status_code, 404)
        self.assertEqual(self.alex.get("/api/sources").json()[0]["access"], "view")
        # Adding someone again changes what they may do
        self.share("alex", "edit")
        self.assertEqual(self.alex.get("/api/sources").json()[0]["access"], "edit")
        # A page that is out of date does not bring back who is gone
        self.assertEqual(self.share("", **{"person-3": "edit", "person-1": "edit", "person-99": "edit"}).status_code, 200)
        self.assertEqual(self.names(self.sam), [])

    def test_leaving(self):
        self.share()
        self.assertEqual(self.send("DELETE", "/sources/1/share", self.sam).json()["goto"], "/")
        self.assertEqual(self.names(self.sam), [])
        self.assertEqual(self.names(self.robin), [NAME])
        self.assertEqual(self.send("DELETE", "/sources/1/share", self.robin).status_code, 400)

    def test_mistakes(self):
        accounts.create_user("", "gone", "", PASSWORD)
        accounts.update_user(4, "", "gone", "", "", False, True)
        for username in ("nobody", "Samuel Reed", "gone", "robin", "sam\0", "x" * 5000):
            answer = self.share(username)
            self.assertEqual((answer.status_code, answer.json()["field"]), (400, "username"), username)
        with connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0], 0)
        # Nobody is told who else has an account
        for name in ("alex", "sam", "gone"):
            self.assertNotIn(name, self.robin.get("/sources/1/share").text)

    def test_guessing_usernames_is_limited(self):
        self.add(self.sam, kid_name="Casey")

        def ask(client, username, source_id):
            return self.send("POST", f"/sources/{source_id}/share", client, data={"username": username}).status_code

        self.assertEqual([ask(self.sam, f"guess{n}", 2) for n in range(21)], [400] * 20 + [429])
        self.assertEqual(ask(self.sam, "alex", 2), 429)
        self.assertEqual(ask(self.sam, "", 2), 200)
        self.assertEqual(ask(self.robin, "sam", 1), 200)

    def test_an_export_holds_only_your_own(self):
        self.share(access="edit")
        self.add(self.sam, kid_name="Casey")
        exported = self.sam.get("/settings/export").json()["calendars"]
        self.assertEqual([calendar["name"] for calendar in exported], ["Casey Soccer Spring 27"])
        self.assertNotIn("robin", json.dumps(self.robin.get("/settings/export").json()))

    def test_an_import_is_yours_and_changes_nobody_elses(self):
        exported = self.robin.get("/settings/export").content
        feed = (FEEDS_DIR / "billy_soccer_spring_27.ics").read_bytes()

        def bring(client):
            answer = self.send("POST", "/settings/import", client, files={"file": ("export.json", exported)})
            return answer.json()["toast"]

        self.assertIn("1 already here", bring(self.robin))
        self.assertIn("1 calendar added. 1 got a new feed address", bring(self.sam))
        self.assertEqual(self.sam.get("/api/sources").json()[0]["access"], "own")
        self.assertEqual(self.names(self.robin), [NAME])
        self.assertEqual((FEEDS_DIR / "billy_soccer_spring_27.ics").read_bytes(), feed)
        # One that is shared with you is here already
        self.share("alex")
        self.assertIn("1 already here", bring(self.alex))


class DeletedOwnerTests(SharingTest):
    def give(self, user_id=1, client=None, **data):
        return self.send("POST", f"/admin/users/{user_id}/delete", client or self.alex,
                         data={"new_owner": "3", "current_password": PASSWORD, **data})

    def test_calendars_never_go_with_their_owner(self):
        refused = self.send("DELETE", "/admin/users/1", self.alex)
        self.assertEqual(refused.status_code, 400)
        self.assertIn("still has calendars", refused.json()["detail"])
        self.assertIn('data-dialog="/admin/users/1/delete"', self.alex.get("/admin/users/1/edit").text)
        self.assertNotIn("/delete", self.alex.get("/admin/users/3/edit").text)
        own = self.send("POST", "/settings/account/delete", self.robin, data={"current_password": PASSWORD})
        self.assertIn("You still have calendars", own.json()["detail"])
        with self.assertRaises(sqlite3.IntegrityError), connect() as conn:
            conn.execute("DELETE FROM users WHERE id = 1")
        self.assertEqual(self.names(self.robin), [NAME])

    def test_someone_else_gets_them(self):
        self.share("sam")
        self.share("alex", "edit")
        dialog = self.alex.get("/admin/users/1/delete").text
        self.assertIn(">sam</option>", dialog)
        self.assertNotIn(">robin</option>", dialog)
        for change in ({"new_owner": "0"}, {"new_owner": "1"}, {"new_owner": "99"}, {"current_password": ""}, {"current_password": "wrong"}):
            self.assertEqual(self.give(**change).status_code, 400, change)
        self.assertEqual(self.give(client=self.sam).status_code, 403)
        self.assertEqual(self.names(self.robin), [NAME])
        self.assertEqual(self.give().status_code, 200)
        self.assertEqual(self.robin.get("/api/sources").status_code, 401)
        mine = self.sam.get("/api/sources").json()[0]
        self.assertEqual((mine["access"], mine["shared_with"]), ("own", 1))
        self.assertEqual(self.alex.get("/api/sources").json()[0]["owner"], "sam")
        self.assertIn("Lions", TestClient(main.app).get(FEED).text)

    def test_nothing_moves_if_the_account_stays(self):
        accounts.update_user(2, "", "alex", "", "", False, False)
        with self.assertRaises(accounts.AccountError):  # the last admin
            accounts.delete_user(1, 3)
        self.assertEqual(self.names(self.robin), [NAME])

    def test_deleting_ends_what_was_shared_with_them(self):
        self.share()
        self.assertEqual(self.send("DELETE", "/admin/users/3", self.alex).status_code, 200)
        self.assertEqual(self.robin.get("/api/sources").json()[0]["shared_with"], 0)


class WithoutAccountsTests(AppTest):
    def test_everything_is_open_and_then_belongs_to_the_first_admin(self):
        self.add_calendar()
        self.add_calendar(kid_name="Casey")
        stranger = TestClient(main.app)
        self.assertEqual(len(stranger.get("/api/sources").json()), 2)
        self.assertNotIn('id="share-1"', stranger.get("/").text)
        self.assertEqual(self.send("GET", "/sources/1/share", stranger).status_code, 403)
        self.create_admin()
        self.assertEqual({source.owner_id for source in list_sources()}, {1})
        accounts.create_user("", "alex", "", PASSWORD, is_admin=True)
        self.assertEqual(self.signed_in("alex").get("/api/sources").json(), [])
        self.assertEqual(len(self.client.get("/api/sources").json()), 2)

    def test_one_added_while_the_admin_is_created(self):
        self.create_admin()
        made = database.create_source(database.SourceCreate(name="Late", source_type="csv_url"), "late", owner_id=None)
        self.assertEqual(made.owner_id, 1)


class UpgradeTests(AppTest):
    """From the version whose calendars everyone could see."""

    def upgrade(self, *people):
        """Each is a username, whether they are an admin, whether they are disabled, and the day they joined."""
        columns = ("id", "username", "name", "password_hash", "is_admin", "disabled", "created_at")
        users = [dict(zip(columns, (n, name, name, "x", admin, disabled, f"2026-01-{day:02}"), strict=True))
                 for n, (name, admin, disabled, day) in enumerate(people, start=1)]
        source = {"id": 5, "name": NAME, "slug": "billy_soccer_spring_27", "source_type": "csv_url", "created_at": "2026", "updated_at": "2026"}
        self.start_from(2, {"users": users, "sources": [source]})
        init_db()
        self.assertTrue((DATA_DIR / "db.sqlite.before-v3").exists())
        with connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        source = get_source(5)
        self.assertEqual(source.slug, "billy_soccer_spring_27")
        return source.owner_id

    def test_the_first_admin_who_can_sign_in_gets_them(self):
        self.assertEqual(self.upgrade(("user", 0, 0, 1), ("disabled", 1, 1, 2), ("later", 1, 0, 9), ("first", 1, 0, 3)), 4)

    def test_a_disabled_admin_rather_than_nobody(self):
        self.assertEqual(self.upgrade(("user", 0, 0, 1), ("later", 1, 1, 9), ("first", 1, 1, 3)), 3)

    def test_without_accounts_they_wait_for_one(self):
        self.assertIsNone(self.upgrade())
        self.create_admin()
        self.assertEqual(self.client.get("/api/sources").json()[0]["access"], "own")


if __name__ == "__main__":
    unittest.main()
