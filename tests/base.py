"""Runs the real app against a temporary data folder."""

from __future__ import annotations

import re
import shutil
import threading
import unittest

from fastapi.testclient import TestClient

import main
from config import DATA_DIR
from database import get_source, update_settings
from services import accounts, sso, sync

PASSWORD = "correct horse battery"
CSV = b"Date,Time,Opponent,Location\n03/05/2027,18:00,Lions,Memorial Stadium\n03/12/2027,10:00,Bears,Memorial Stadium\n"


class AppTest(unittest.TestCase):
    """`existing` starts from an install that predates accounts."""

    existing = True

    def setUp(self) -> None:
        for child in DATA_DIR.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        accounts._secret = b""
        accounts._failures.clear()
        sso._found.clear()
        self.data = DATA_DIR
        client = TestClient(main.app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client
        # No test may reach the internet
        update_settings({"address_lookup": "0"})
        if self.existing:
            update_settings({"setup_required": "0"})

    # -- helpers ---------------------------------------------------------

    def wait(self) -> None:
        """Until background syncs are finished."""
        for thread in threading.enumerate():
            if getattr(thread, "_target", None) is sync.sync_source:
                thread.join(10)

    def token(self, client: TestClient | None = None) -> str:
        page = (client or self.client).get("/sign-in")
        found = re.search(r'name="request-token" content="(\w+)"', page.text)
        assert found, page.text
        return found.group(1)

    def send(self, method: str, url: str, client: TestClient | None = None, **kwargs):
        """A change made from one of the app's own pages."""
        client = client or self.client
        headers = {"Origin": "http://testserver", "X-CSRF-Token": self.token(client), "X-Requested-With": "fetch"}
        return client.request(method, url, headers=headers, **kwargs)

    def create_admin(self) -> None:
        answer = self.send("POST", "/setup", data={
            "setup_code": accounts._setup_code, "username": "robin", "name": "Robin", "password": PASSWORD, "confirm_password": PASSWORD})
        self.assertEqual(answer.status_code, 200, answer.text)

    def signed_in(self, username: str, password: str = PASSWORD) -> TestClient:
        client = TestClient(main.app)
        answer = self.send("POST", "/sign-in", client, data={"username": username, "password": password})
        self.assertEqual(answer.status_code, 200, answer.text)
        return client

    def add_calendar(self, client: TestClient | None = None, **changes):
        data = {"kid_name": "Billy", "sport": "Soccer", "season": "Spring", "year": "2027", "source_type": "csv_upload"}
        data.update(changes)
        answer = (client or self.client).post("/api/sources", data=data, files={"file": ("a.csv", CSV)})
        self.wait()
        return answer

    def source(self, source_id: int = 1):
        source = get_source(source_id)
        assert source is not None
        return source
