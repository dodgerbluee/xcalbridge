"""What the log says, and what it keeps to itself."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import main
from services import access, accounts, logs
from tests.base import CSV, PASSWORD, AppTest


class LogTests(AppTest):
    def setUp(self):
        super().setUp()
        self.create_admin()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        self.sam = self.signed_in("sam")
        logs._buffer.entries.clear()
        access._refusals.clear()

    def said(self, show="all"):
        return [(entry["message"], entry["user"]) for entry in logs.recent(show)]

    def test_signing_in_and_out(self):
        stranger = TestClient(main.app)
        for username, password in (("sam", "wrong password"), ("my secret typed here", PASSWORD), ("sam", PASSWORD)):
            self.send("POST", "/sign-in", stranger, data={"username": username, "password": password})
        self.send("POST", "/sign-out", stranger)
        self.assertEqual(self.said(), [
            ("sam signed out", "sam"), ("sam signed in", ""),
            ("Sign-in refused from testclient: unknown username", ""),
            ("Sign-in refused from testclient: wrong password for sam", "")])
        for secret in ("wrong password\"", "my secret", PASSWORD):
            self.assertNotIn(secret, json.dumps(logs.recent()))

    def test_changes_say_who_made_them(self):
        def change(method, path, client=None, **data):
            answer = self.send(method, path, client, data=data)
            self.assertEqual(answer.status_code, 200, answer.text)
            return answer.json()

        new = {"password": "another long one", "current_password": PASSWORD}
        change("POST", "/admin/users", username="alex", email="alex@example.com", password=PASSWORD)
        change("POST", "/admin/users/3", username="alexa", is_admin="true", **new)
        change("POST", "/admin/users/3", username="alexa", name="alex", disabled="true")
        change("DELETE", "/admin/users/3")
        link = change("POST", "/admin/invites", note="for my neighbour")["link"]["path"]
        change("DELETE", "/admin/invites/1")
        change("POST", "/settings/account/profile", self.sam, username="sam", name="Samuel")
        change("POST", "/settings/account/password", self.sam, current_password=PASSWORD,
               new_password="another long one", confirm_password="another long one")
        change("POST", "/settings/ollama", ollama_url="http://ollama.example.com", ollama_model="llama")
        self.assertEqual(self.said(), [
            ("Ollama settings changed", "robin"),
            ("sam has a new password", "sam"),
            ("The profile of sam was changed", "sam"),
            ("An invite was revoked", "robin"),
            ("An invite was made", "robin"),
            ("User alexa was deleted", "robin"),
            ("User alexa was changed: new name or email, no longer an instance admin, disabled", "robin"),
            ("User alex was changed: the username is now alexa, new name or email, new password, now an instance admin",
             "robin"),
            ("User alex was added", "robin")])
        for private in (link, "neighbour", "another long one", "alex@example.com"):
            self.assertNotIn(private, str(logs.recent()))

    def test_calendars_are_named_by_number_only(self):
        form = {"kid_name": "Billy", "sport": "Soccer", "season": "Spring", "source_type": "csv_upload"}
        self.send("POST", "/sources/create", self.sam, data=form, files={"file": ("a.csv", CSV)})
        self.wait()
        self.send("DELETE", "/sources/1", self.sam)
        self.assertIn(("Calendar 1 was added", "sam"), self.said())
        self.assertIn(("Synced calendar 1", ""), self.said())
        self.assertIn(("Calendar 1 was deleted", "sam"), self.said())
        self.assertNotIn("Billy", str(logs.recent()))

    def test_refused_requests(self):
        for _ in range(3):
            self.sam.get("/admin/users")
        TestClient(main.app).get("/api/sources")
        self.client.post("/sources/1/sync", headers={"Origin": "https://evil.example"})
        self.assertEqual(self.said("warnings"), [
            ("Refused POST /sources/1/sync from testclient with 403", "robin"),
            ("Refused GET /api/sources from testclient with 401", ""),
            ("Refused GET /admin/users from testclient with 403", "sam")])
        with mock.patch("services.invites.find", side_effect=accounts.TooManyAttempts("Wait.")):
            TestClient(main.app).get("/invite/a-token")
        self.assertEqual(self.said("warnings")[0][0], "Refused GET /invite/… from testclient with 429")

    def test_a_stranger_cannot_fill_it(self):
        for number in range(100):
            TestClient(main.app).get(f"/api/{number}")
        self.assertEqual(len(self.said()), access._MOST_REFUSALS + 1)
        self.assertIn("left out for a minute", self.said()[0][0])
        with mock.patch("services.access.time.monotonic", return_value=access._refusals_since + 61):
            self.sam.get("/admin/users")
        self.assertEqual(self.said()[0][1], "sam")

    def test_each_line_on_stdout_is_json(self):
        handler = logging.getLogger("uvicorn.access").handlers[0]
        self.assertIn(handler, logging.getLogger().handlers)
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(handler, "stream", out):
            try:
                raise ValueError("two\nlines")
            except ValueError:
                logging.getLogger("test").exception("Broken\nhere")
            logging.getLogger("uvicorn.access").info("GET /invite/abc")
        first, second = map(json.loads, out.getvalue().splitlines())
        self.assertEqual((first["level"], first["message"], first["source"]), ("error", "Broken\nhere", "test"))
        self.assertIn("ValueError: two\nlines", first["error"])
        self.assertTrue(re.match(r"\d{4}-\d\d-\d\dT", first["time"]))
        self.assertEqual(second["message"], "GET /invite/abc")
        self.assertNotIn("/invite/abc", str(logs.recent()))


if __name__ == "__main__":
    unittest.main()
