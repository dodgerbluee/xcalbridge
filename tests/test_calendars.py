"""Adding, changing and serving calendars through the running app."""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import threading
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from unittest import mock

import pandas as pd
from PIL import Image, ImageDraw

# First, because it points the app at a temporary folder
from tests.base import CSV, AppTest

import config
from database import get_setting, init_db, list_sources, update_settings
from services import fetch, logs, scheduler, sync, venues
from services.errors import UserError
from services.parser import read_spreadsheet_from_bytes

FEED = "/feeds/billy_soccer_spring_27.ics"

OLD_SCHEMA = """
CREATE TABLE sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, slug TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL, source_url TEXT, upload_filename TEXT,
    column_mapping TEXT NOT NULL DEFAULT '{}', kid_name TEXT, sport TEXT, season TEXT, year INTEGER,
    default_duration_minutes INTEGER NOT NULL DEFAULT 90, events_json TEXT, last_sync TEXT,
    status TEXT NOT NULL DEFAULT 'pending', error_message TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO sources (name, slug, source_type, status, created_at, updated_at)
    VALUES ('Old League', 'old_league', 'csv_url', 'syncing', '2026-01-01', '2026-01-01');
INSERT INTO settings VALUES ('ollama_url', 'http://ollama.example.com:11434'), ('timezone', 'Europe/Madrid');
"""


class FeedTests(AppTest):
    def test_address_survives_a_new_name(self):
        self.add_calendar()
        answer = self.client.put("/api/sources/1", data={"kid_name": "William"})
        self.assertEqual(answer.json()["name"], "William Soccer Spring 27")
        self.assertEqual(answer.json()["feed_url"], FEED)
        self.assertEqual(self.client.get(FEED).status_code, 200)

    def test_same_name_gets_its_own_address_and_file(self):
        self.add_calendar()
        second = self.add_calendar()
        self.assertEqual(second.json()["feed_url"], "/feeds/billy_soccer_spring_27_2.ics")
        first, second = sorted(list_sources(), key=lambda s: s.id)
        self.assertNotEqual(first.upload_filename, second.upload_filename)

    def test_an_abandoned_address_is_not_handed_to_another_calendar(self):
        (config.FEEDS_DIR / "billy_soccer_spring_27.ics").write_text("old feed")
        self.assertEqual(self.add_calendar().json()["feed_url"], "/feeds/billy_soccer_spring_27_2.ics")
        self.assertEqual(self.client.get(FEED).text, "old feed")

    def test_a_name_cannot_add_lines_to_the_feed(self):
        self.add_calendar(kid_name="Billy\r\nX-EVIL:1")
        text = self.client.get(self.source().feed_url).text
        self.assertNotIn("\nX-EVIL", text)

    def test_deleted_while_a_sync_waits(self):
        self.add_calendar()
        source = self.source()
        self.client.delete("/api/sources/1")
        sync.sync_source(source)
        self.assertEqual(self.client.get(FEED).status_code, 404)


class EditedEventTests(AppTest):
    form = {"kid_name": "Billy", "sport": "Soccer", "season": "Spring", "year": "2027", "source_type": "csv_upload"}
    edited = json.dumps([{"event_name": "Moved game", "date": "2027-03-06", "start_time": "09:00", "end_time": None}])

    def test_edits_to_an_upload_survive_the_schedule(self):
        self.add_calendar()
        answer = self.send("POST", "/sources/1/update", data={**self.form, "events_json": self.edited})
        self.assertEqual(answer.status_code, 200, answer.text)
        sync.sync_all_sources()
        self.assertIn("Moved game", self.client.get(FEED).text)
        self.send("POST", "/sources/1/sync")
        self.wait()
        self.assertNotIn("Moved game", self.client.get(FEED).text)

    def test_a_new_file_replaces_edits(self):
        self.add_calendar()
        self.send("POST", "/sources/1/update", data={**self.form, "events_json": self.edited})
        self.client.put("/api/sources/1", files={"file": ("b.csv", CSV.replace(b"Lions", b"Tigers"))})
        sync.sync_all_sources()
        self.assertIn("Tigers", self.client.get(FEED).text)

    def test_bad_dates_are_refused(self):
        answer = self.send("POST", "/sources/create", data={**self.form, "events_json": '[{"date": "soon"}]'},
                           files={"file": ("a.csv", CSV)})
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(list_sources(), [])

    def test_time_zone_change_rewrites_feeds(self):
        self.add_calendar()
        self.assertIn("DTSTART:20270306T000000Z", self.client.get(FEED).text)
        self.send("POST", "/settings/option/timezone", data={"value": "Asia/Tokyo"})
        self.assertIn("DTSTART:20270305T090000Z", self.client.get(FEED).text)


class PageTests(AppTest):
    def test_pages_open(self):
        self.add_calendar()
        for path in ("/", "/sources/new", "/sources/new/form", "/sources/1/edit", "/sources/1/form",
                     "/sources/1/events", "/settings", "/settings/integrations", "/settings/appearance",
                     "/settings/account", "/settings/data", "/settings/nonsense", "/setup", "/docs"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(self.client.get("/sources/99/events").status_code, 404)

    def test_uploaded_text_is_escaped(self):
        page = self.send("POST", "/preview", data={"source_type": "csv_upload"},
                         files={"file": ("a.csv", b"Date,<script>x</script>\n03/05/2027,\"\"\"><img src=x onerror=alert(1)>\"\n")})
        self.assertNotIn("<script>x", page.text)
        self.assertNotIn("<img", page.text)

    def test_version_and_export(self):
        self.assertIn(f"Version {config.VERSION}", self.client.get("/").text)
        self.add_calendar()
        exported = self.client.get("/settings/export").json()
        self.assertEqual(len(exported["calendars"][0]["events"]), 2)
        self.assertNotIn("request_secret", json.dumps(exported))

    def test_options(self):
        for key, value, status in (("sync_interval_hours", "6", 200), ("sync_interval_hours", "0", 400),
                                   ("timezone", "Mars/Base", 400), ("request_secret", "x", 404)):
            answer = self.send("POST", f"/settings/option/{key}", data={"value": value})
            self.assertEqual(answer.status_code, status, key)
        self.assertEqual(get_setting("sync_interval_hours"), "6")

    def test_logs_leave_out_links(self):
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)
        logging.getLogger("test").error("Broken")
        self.assertEqual(logs.recent("errors")[0]["message"], "Broken")


class UploadTests(AppTest):
    def refused(self, data, source_type):
        with self.assertRaises(UserError) as caught:
            read_spreadsheet_from_bytes(data, source_type)
        return str(caught.exception)

    def test_files_are_what_they_claim(self):
        self.assertIn("not an Excel", self.refused(b"hello", "excel_upload"))
        self.assertIn(".xls files", self.refused(b"\xd0\xcf\x11\xe0rest", "excel_upload"))
        self.assertIn("not a PDF", self.refused(b"hello", "pdf_upload"))
        self.assertIn("web page", self.refused(b"<!DOCTYPE html><p>Sign in", "csv_url"))
        self.assertIn("not a CSV", self.refused(b"PK\0\0", "csv_upload"))
        self.assertIn("empty", self.refused(b"", "csv_upload"))

    def test_a_file_that_unpacks_to_something_huge_is_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive, archive.open("a.xml", "w", force_zip64=True) as f:
            for _ in range(201):
                f.write(b"0" * 1024 * 1024)
        self.assertLess(len(buffer.getvalue()), 1024 * 1024)
        self.assertIn("too large", self.refused(buffer.getvalue(), "excel_upload"))
        self.assertIn("too large", self.refused(b"a\n" + b"1\n" * 10_001, "csv_upload"))

    def test_excel(self):
        buffer = io.BytesIO()
        pd.DataFrame({"Date": ["03/05/2027"], "Time": ["18:00"]}).to_excel(buffer, index=False)
        self.assertEqual(len(read_spreadsheet_from_bytes(buffer.getvalue(), "excel_upload")), 1)

    def test_size_limit(self):
        with mock.patch("services.sources.MAX_UPLOAD_SIZE", 10):
            self.assertEqual(self.add_calendar().status_code, 413)
        answer = self.client.post("/api/sources", content=b"x", headers={"Content-Length": str(10**9)})
        self.assertEqual(answer.status_code, 413)

        def undeclared():
            yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
            for _ in range(56):
                yield b"x" * 1024 * 1024
        answer = self.client.post("/api/sources", content=undeclared(),
                                  headers={"Content-Type": "multipart/form-data; boundary=b"})
        self.assertEqual(answer.status_code, 413)
        self.assertEqual(list_sources(), [])

    def test_the_senders_file_name_is_never_used(self):
        self.client.post("/api/sources", data={"name": "../../evil", "source_type": "csv_upload"},
                         files={"file": ("../../../tmp/evil.csv", CSV)})
        self.wait()
        self.assertEqual([p.name for p in config.UPLOADS_DIR.iterdir()], ["evil.csv"])

    def test_unknown_type(self):
        self.assertEqual(self.add_calendar(source_type="exe_upload").status_code, 400)

    def test_scanned_pdf(self):
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
        except Exception:
            self.skipTest("Tesseract not installed")
        image = Image.new("RGB", (1000, 300), "white")
        draw = ImageDraw.Draw(image)
        for line, text in enumerate(("Date Time Field Opponent", "09/12/2027 12:25 PM Field 1 SO S03 Away",
                                     "09/19/2027 10:45 AM Field 2 SO S02 Home")):
            draw.text((20, 20 + line * 60), text, fill="black", font_size=32)
        buffer = io.BytesIO()
        image.save(buffer, "PDF")
        self.assertEqual(len(read_spreadsheet_from_bytes(buffer.getvalue(), "pdf_upload")), 2)
        with mock.patch("services.pdf.MAX_IMAGE_PIXELS", 1000):
            self.assertIn("too large", self.refused(buffer.getvalue(), "pdf_upload"))


class _Site(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/away":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()
            return
        self.send_response(200 if self.path == "/a.csv" else 404)
        self.end_headers()
        self.wfile.write(CSV)

    def log_message(self, *args):
        pass


class LinkTests(AppTest):
    def setUp(self):
        super().setUp()
        server = ThreadingTCPServer(("127.0.0.1", 0), _Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.site = f"http://localhost:{server.server_address[1]}"

    def refused(self, url):
        with self.assertRaises(UserError) as caught:
            fetch.fetch(url)
        return str(caught.exception)

    def test_private_addresses_depend_on_the_setting(self):
        update_settings({"allow_private_links": "0"})
        for url in (self.site + "/a.csv", "http://10.0.0.1/", "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://2130706433/"):
            self.assertIn("private network", self.refused(url), url)
        update_settings({"allow_private_links": "1"})
        self.assertEqual(fetch.fetch(self.site + "/a.csv"), CSV)

    def test_metadata_addresses_are_never_opened(self):
        update_settings({"allow_private_links": "1"})
        for url in ("http://169.254.169.254/", self.site + "/away", "http://0.0.0.0/"):
            self.assertIn("never opens", self.refused(url), url)

    def test_other_problems(self):
        update_settings({"allow_private_links": "1"})
        self.assertIn("error 404", self.refused(self.site + "/missing"))
        for url in ("file:///etc/passwd", "ftp://example.com/a", "/etc/passwd", "http://"):
            self.assertIn("full link", self.refused(url), url)
        with mock.patch("services.fetch.MAX_UPLOAD_SIZE", 10):
            self.assertIn("larger than", self.refused(self.site + "/a.csv"))

    def test_sync_from_a_link(self):
        update_settings({"allow_private_links": "1"})
        self.add_calendar(source_type="csv_url", source_url=self.site + "/a.csv")
        self.assertEqual(self.source().status, "synced")
        self.assertIn("Lions", self.client.get(FEED).text)


class UpgradeTests(AppTest):
    def test_from_a_database_without_accounts(self):
        for name in ("db.sqlite", "db.sqlite-wal", "db.sqlite-shm"):
            (self.data / name).unlink(missing_ok=True)
        conn = sqlite3.connect(self.data / "db.sqlite")
        conn.executescript(OLD_SCHEMA)
        conn.close()
        init_db()
        init_db()
        self.assertEqual(self.source().slug, "old_league")
        self.assertEqual(self.source().status, "pending")
        self.assertEqual(get_setting("setup_required"), "0")
        self.assertEqual(get_setting("allow_private_links"), "1")
        self.assertEqual(get_setting("ollama_url"), "http://ollama.example.com:11434")
        self.assertEqual(get_setting("timezone"), "Europe/Madrid")
        self.assertEqual(self.client.get("/").url.path, "/")
        self.assertIn("Europe/Madrid", self.client.get("/settings/calendars").text)
        copy = sqlite3.connect(self.data / "db.sqlite.before-v1")
        self.assertEqual(copy.execute("SELECT name FROM sources").fetchall(), [("Old League",)])
        self.assertEqual(copy.execute("PRAGMA user_version").fetchone(), (0,))
        copy.close()


class BackgroundTests(AppTest):
    def test_a_restart_does_not_postpone_the_schedule(self):
        self.assertGreater(scheduler._first_run(3), datetime.now(timezone.utc) + timedelta(hours=2))
        self.add_calendar(source_type="csv_url", source_url="http://10.0.0.1/a.csv")
        from database import update_source_status
        update_source_status(1, "synced", last_sync=(datetime.now(timezone.utc) - timedelta(hours=5)).isoformat())
        self.assertLess(scheduler._first_run(3), datetime.now(timezone.utc) + timedelta(minutes=2))

    def test_address_lookup_stops_asking_when_it_is_down(self):
        update_settings({"address_lookup": "1"})
        with mock.patch("services.venues._nominatim_search", side_effect=venues.LookupUnavailable("down")) as search:
            found = venues.resolve_locations(["North Park", "South Park"])
            self.assertEqual(found, {"North Park": "North Park", "South Park": "South Park"})
            self.assertEqual(search.call_count, 1)
            update_settings({"address_lookup": "0"})
            venues.resolve_locations(["North Park"])
            self.assertEqual(search.call_count, 1)


if __name__ == "__main__":
    unittest.main()
