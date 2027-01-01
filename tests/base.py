"""Runs the real app against a temporary data folder."""

from __future__ import annotations

import re
import shutil
import threading
import unittest
from typing import Any, Dict, List
from unittest import mock

from fastapi.testclient import TestClient

import database
import main
from config import DATA_DIR
from database import get_source, update_settings
from services import access, accounts, sso, sync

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
        access._refusals.clear()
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

    def start_from(self, version: int, rows: Dict[str, List[Any]]) -> None:
        """Replace the database with an empty one from that version, holding these rows."""
        for name in ("db.sqlite", "db.sqlite-wal", "db.sqlite-shm"):
            (DATA_DIR / name).unlink(missing_ok=True)
        with mock.patch("database._MIGRATIONS", database._MIGRATIONS[:version]):
            database.init_db()
        with database.connect() as conn:
            for table, contents in rows.items():
                conn.execute(f"DELETE FROM {table}")
                known = {column["name"] for column in conn.execute(f"PRAGMA table_info({table})")}
                for row in contents:
                    values = {name: value for name, value in dict(row).items() if name in known}
                    conn.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                                 list(values.values()))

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
