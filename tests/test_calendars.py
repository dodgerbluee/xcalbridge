"""Adding, changing and serving calendars through the running app."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from datetime import time as clock
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer
from unittest import mock

import pandas as pd
from PIL import Image, ImageDraw

# First, because it points the app at a temporary folder
from tests.base import CSV, PASSWORD, AppTest

import config
import database
from database import connect, get_setting, init_db, list_sources, update_settings
from services import accounts, excel, fetch, ics_generator, logs, scheduler, sync, transfer, venues
from services.errors import UserError
from services.parser import _read, read_spreadsheet_from_bytes
from services.reader import TOO_SLOW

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


class FailedSyncTests(AppTest):
    def test_an_unexpected_error_is_in_the_log_and_not_on_the_page(self):
        with mock.patch("services.ics_generator.build_ics", side_effect=RuntimeError("/data/private/path")):
            self.add_calendar()
        self.assertEqual((self.source().status, self.source().error_message),
                         ("error", "Something went wrong. The details are in the server log."))
        self.assertNotIn("private/path", self.client.get("/").text)
        self.assertEqual(logs.recent("errors")[0]["message"], "Could not sync calendar 1 (RuntimeError)")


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
                     "/settings/account", "/settings/data", "/settings/nonsense", "/setup", "/docs", "/redoc"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(self.client.get("/sources/99/events").status_code, 404)

    def test_nothing_is_loaded_from_another_website(self):
        for path in ("/", "/sign-in", "/docs"):
            page = self.client.get(path)
            self.assertEqual(re.findall(r'(?:src|href)="(?:https?:)?//(?!github\.com/dodgerbluee)[^"]*', page.text), [], path)
            self.assertIn("default-src 'self'", page.headers["content-security-policy"], path)

    def test_browsers_keep_files_until_they_change(self):
        address = re.search(r'src="(/static/app\.js\?v=\w+)"', self.client.get("/").text).group(1)
        self.assertEqual(self.client.get(address).headers["cache-control"], "public, max-age=31536000, immutable")
        for other in ("/static/app.js", "/static/app.js?v=old", "/static/missing.js"):
            self.assertNotIn("immutable", self.client.get(other).headers.get("cache-control", ""), other)

    def test_uploaded_text_is_escaped(self):
        page = self.send("POST", "/preview", data={"source_type": "csv_upload"},
                         files={"file": ("a.csv", b"Date,<script>x</script>\n03/05/2027,\"\"\"><img src=x onerror=alert(1)>\"\n")})
        self.assertNotIn("<script>x", page.text)
        self.assertNotIn("<img", page.text)

    def test_version_and_export(self):
        page = self.client.get("/").text
        self.assertIn(f'aria-label="Version {config.VERSION}, release notes">{config.VERSION}<svg', page)
        self.assertIn(f'href="{config.SOURCE_URL}/releases"', page)
        self.assertIn(f'href="{config.SOURCE_URL}" target="_blank" rel="noopener noreferrer" aria-label="xCalBridge on GitHub"', page)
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

    def workbook(self, row, times):
        """A sheet written by hand, because a few bytes of it can stand for millions of cells."""
        buffer = io.BytesIO()
        pd.DataFrame().to_excel(buffer)
        packed = io.BytesIO()
        with zipfile.ZipFile(buffer) as old, zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as new:
            for name in old.namelist():
                if name != "xl/worksheets/sheet1.xml":
                    new.writestr(name, old.read(name))
            with new.open("xl/worksheets/sheet1.xml", "w") as f:
                f.write(b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>')
                for _ in range(times):
                    f.write(b"<row>" + row + b"</row>")
                f.write(b"</sheetData></worksheet>")
        return packed.getvalue()

    def test_a_very_wide_sheet_is_refused_at_once(self):
        number = b"<c><v>1</v></c>"
        wide = self.workbook(number * 14_000, 900)
        self.assertLess(len(wide), 400_000)
        for data, source_type in ((wide, "excel_upload"), (self.workbook(b"<c/>" * 5_000_000, 4), "excel_upload"),
                                  (b"a," * 14_000 + b"a\n" + b"1," * 14_000 + b"1\n", "csv_upload")):
            started = time.monotonic()
            self.assertIn("500 columns", self.refused(data, source_type))
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(read_spreadsheet_from_bytes(self.workbook(number * 500, 2), "excel_upload").shape, (1, 500))
        self.assertIn("500 columns", self.refused(self.workbook(number * 501, 2), "excel_upload"))
        # Empty cells with only a format, far to the right, are no reason to refuse
        self.assertEqual(read_spreadsheet_from_bytes(
            self.workbook(number * 3 + b"<c/>" * 14_000, 3), "excel_upload").shape, (2, 3))

    def test_excel_values_are_read_as_pandas_reads_them(self):
        buffer = io.BytesIO()
        pd.DataFrame({"Date": [datetime(2027, 3, 5), None, "soon"], "Time": [clock(18, 0), None, 1.5],
                      "Count": [1, 2, 3], "Home": [True, None, False]}).to_excel(buffer, index=False, startrow=2)
        pd.testing.assert_frame_equal(excel.read_excel(buffer.getvalue()), pd.read_excel(buffer, engine="openpyxl"))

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
        for line, text in enumerate(("Date Time Field Opponent", "04/12/2027 2:05 PM Field 1 SO S13 Away",
                                     "04/19/2027 9:15 AM Field 2 SO S12 Home")):
            draw.text((20, 20 + line * 60), text, fill="black", font_size=32)
        buffer = io.BytesIO()
        image.save(buffer, "PDF")
        self.assertEqual(len(read_spreadsheet_from_bytes(buffer.getvalue(), "pdf_upload")), 2)
        with mock.patch("services.pdf.MAX_IMAGE_PIXELS", 1000), self.assertRaisesRegex(UserError, "too large"):
            _read(buffer.getvalue(), "pdf_upload")

    def test_a_huge_picture_in_a_pdf_is_refused_before_it_is_unpacked(self):
        def pdf(kind, size, **options):
            buffer = io.BytesIO()
            Image.new("L", size).save(buffer, "PDF", **options)
            return buffer.getvalue()

        honest = pdf("L", (9000, 9000))
        self.assertLess(len(honest), 2_000_000)
        lying = re.sub(rb"/(Width|Height) 9000", rb"/\1 90", honest)
        self.assertNotEqual(lying, honest)
        with mock.patch("PIL.ImageFile.ImageFile.load", side_effect=AssertionError("unpacked")):
            for data in (honest, lying):
                with self.assertRaisesRegex(UserError, "too large"):
                    _read(data, "pdf_upload")
        # Within the limit when it is grey, but not in colour
        buffer = io.BytesIO()
        Image.new("RGB", (5100, 6600)).save(buffer, "PDF")
        self.assertIn("too large", self.refused(buffer.getvalue(), "pdf_upload"))

    def test_one_schedule_is_read_at_a_time(self):
        running, most, gate = [], [], threading.Event()

        def slow(data, source_type):
            running.append(1)
            most.append(len(running))
            gate.wait(20)
            running.pop()

        def outcome(wait):
            try:
                read_spreadsheet_from_bytes(CSV, "csv_upload", wait)
                return 200
            except UserError as exc:
                return exc.status

        with mock.patch("services.parser._read", slow), ThreadPoolExecutor(12) as pool:
            work = [pool.submit(outcome, False) for _ in range(10)]
            deadline = time.monotonic() + 10
            while sum(job.done() for job in work) < 5 and time.monotonic() < deadline:
                time.sleep(.01)
            sync_job = pool.submit(outcome, True)  # a background sync waits instead
            self.assertEqual([job.result() for job in work if job.done()], [429] * 5)
            gate.set()
        self.assertEqual((max(most), sync_job.result()), (1, 200))


class SlowFileTests(AppTest):
    """With a stand-in for Tesseract, which is not installed everywhere."""

    def tesseract(self, script):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        self.log = folder / "log"
        self.log.touch()
        (folder / "tesseract").write_text(f"#!/bin/sh\nLOG='{self.log}'\n{script}\n")
        (folder / "tesseract").chmod(0o755)
        patch = mock.patch.dict(os.environ, {"PATH": f"{folder}:{os.environ['PATH']}"})
        patch.start()
        self.addCleanup(patch.stop)

    def pdf(self, shades, size=(40, 40)):
        pages = [Image.new("L", size, shade) for shade in shades]
        buffer = io.BytesIO()
        pages[0].save(buffer, "PDF", save_all=True, append_images=pages[1:])
        return buffer.getvalue()

    def add_pdf(self, data, **changes):
        form = {"kid_name": "Alex", "sport": "Chess", "season": "Fall", "year": "2027", "source_type": "pdf_upload", **changes}
        return self.client.post("/api/sources", data=form, files={"file": ("a.pdf", data)})

    def test_a_slow_file_is_stopped_and_the_next_calendar_syncs(self):
        self.tesseract('while true; do echo alive >> "$LOG"; sleep .1; done')
        self.add_calendar()
        feed = self.client.get(FEED).text
        with connect() as conn:  # a calendar that worked until its file was replaced
            conn.execute("UPDATE sources SET source_type = 'pdf_upload'")
        with mock.patch("services.reader.MAX_READ_SECONDS", 5):
            self.client.put("/api/sources/1", files={"file": ("a.pdf", self.pdf([0]))})
            self.client.post("/api/sources/1/sync")
            self.assertEqual(self.add_calendar(kid_name="Sam").status_code, 200)
            self.wait()
        self.assertEqual((self.source(1).status, self.source(1).error_message), ("error", TOO_SLOW))
        self.assertEqual(self.client.get(FEED).text, feed)
        self.assertEqual(self.source(2).status, "synced")
        # Tesseract is gone too
        size = self.log.stat().st_size
        self.assertGreater(size, 0)
        time.sleep(.5)
        self.assertEqual(self.log.stat().st_size, size)

    def test_tesseract_gets_what_is_left_of_the_time(self):
        self.tesseract("exec sleep 30")
        with mock.patch("services.pdf.MAX_READ_SECONDS", 11), self.assertRaisesRegex(UserError, "too long"):
            _read(self.pdf([0]), "pdf_upload")

    def test_several_pages_are_read_and_a_repeated_picture_once(self):
        self.tesseract('echo read >> "$LOG"; n=$(wc -l < "$LOG"); '
                       'echo "09/1$((n))/2027 2:05 PM Field 1 SO S13 Away" > "$2.txt"')
        df = read_spreadsheet_from_bytes(self.pdf([0, 50, 100, 0, 50, 0]), "pdf_upload")
        self.assertEqual((len(df), self.log.read_text().count("read")), (3, 3))

    def test_too_many_pictures(self):
        self.tesseract('echo > "$2.txt"')
        with mock.patch("services.pdf.MAX_PDF_PICTURES", 2), self.assertRaisesRegex(UserError, "The limit is 2"):
            _read(self.pdf([0, 50, 100]), "pdf_upload")

    def test_the_schedule_tries_slow_files_last_and_one_at_a_time(self):
        for name, source_type in (("A", "pdf_url"), ("B", "pdf_url"), ("C", "pdf_upload"), ("D", "csv_upload")):
            self.add_calendar(kid_name=name, source_type="csv_upload")
            with connect() as conn:
                conn.execute("UPDATE sources SET source_type = ? WHERE kid_name = ?", (source_type, name))
        for number in (2, 1, 3):
            database.update_source_status(number, "error", TOO_SLOW)
        for expected in ([4, 2], [4, 1], [4, 2]):
            tried = []

            def fails_again(source, tried=tried):
                tried.append(source.id)
                if source.id != 4:
                    database.update_source_status(source.id, "error", TOO_SLOW)

            with mock.patch("services.sync.sync_source", fails_again):
                sync.sync_all_sources()
            self.assertEqual(tried, expected)


class _Site(BaseHTTPRequestHandler):
    data = CSV

    def do_GET(self):
        if self.path == "/away":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data")
            self.end_headers()
            return
        self.send_response(200 if self.path == "/a.csv" else 404)
        self.end_headers()
        self.wfile.write(self.data)

    def log_message(self, *args):
        pass


class SharedFileTests(AppTest):
    """Renaming a calendar in an earlier version could leave two calendars with one file."""

    def setUp(self):
        super().setUp()
        self.add_calendar()
        self.add_calendar(kid_name="Alex")
        shared = config.UPLOADS_DIR / "billy_soccer_spring_27.csv"
        (config.UPLOADS_DIR / "alex_soccer_spring_27.csv").unlink()
        with connect() as conn:
            conn.execute("UPDATE sources SET upload_filename = ?", (shared.name,))
        self.shared = shared

    def files(self):
        return sorted(path.name for path in config.UPLOADS_DIR.iterdir())

    def check_replacing(self, source_id, other):
        answer = self.client.put(f"/api/sources/{source_id}", files={"file": ("b.csv", CSV.replace(b"Lions", b"Hawks"))})
        self.assertEqual(answer.status_code, 200, answer.text)
        for number in (source_id, other):
            self.client.post(f"/api/sources/{number}/sync")
        self.wait()
        self.assertEqual(self.source(other).upload_filename, self.shared.name)
        self.assertEqual(self.source(other).status, "synced")
        self.assertIn("Lions", self.client.get(self.source(other).feed_url).text)
        self.assertIn("Hawks", self.client.get(self.source(source_id).feed_url).text)
        self.assertEqual(len(self.files()), 2)

    def test_a_new_file_leaves_the_other_calendar_alone(self):
        self.check_replacing(2, 1)

    def test_nor_is_it_written_over_the_shared_one(self):
        # This calendar's own name for its file is the name of the shared one
        self.check_replacing(1, 2)

    def test_the_file_goes_with_the_last_calendar_that_uses_it(self):
        self.client.delete("/api/sources/1")
        self.assertEqual(self.files(), [self.shared.name])
        self.client.post("/api/sources/2/sync")
        self.wait()
        self.assertEqual(self.source(2).status, "synced")
        self.client.delete("/api/sources/2")
        self.assertEqual(self.files(), [])


class ImportTests(AppTest):
    def bring(self, data):
        data = data if isinstance(data, bytes) else json.dumps(data).encode()
        answer = self.send("POST", "/settings/import", files={"file": ("export.json", data)})
        self.wait()
        return answer

    def test_an_export_comes_back_with_the_same_feeds(self):
        self.add_calendar()
        self.add_calendar(kid_name="Alex", source_type="csv_url", source_url="http://10.0.0.1/a.csv")
        exported = self.client.get("/settings/export").content

        def events():
            # The number of the calendar is part of each UID, and it may change
            return re.sub("UID:.*", "", self.client.get(FEED).text)

        feed = events()
        self.assertIn("Lions", feed)
        for source in list_sources():
            self.client.delete(f"/api/sources/{source.id}")
        self.assertEqual(self.client.get(FEED).status_code, 404)
        self.assertIn("2 calendars added", self.bring(exported).json()["toast"])
        self.assertEqual(events(), feed)
        self.assertEqual({source.slug for source in list_sources()}, {"billy_soccer_spring_27", "alex_soccer_spring_27"})
        again = self.client.get("/settings/export").json()["calendars"]
        for before, after in zip(sorted(json.loads(exported)["calendars"], key=lambda c: c["slug"]),
                                 sorted(again, key=lambda c: c["slug"]), strict=True):
            before.pop("last_sync"), after.pop("last_sync")
            self.assertEqual(before, after)
        # The file is not in the export, so the schedule must not wipe the events
        sync.sync_all_sources()
        self.assertEqual(events(), feed)

    def test_what_is_here_already_is_left_alone(self):
        self.add_calendar()
        exported = self.client.get("/settings/export").json()
        exported["calendars"][0]["name"] = "Changed"
        self.assertIn("1 already here", self.bring(exported).json()["toast"])
        self.assertEqual(self.source().name, "Billy Soccer Spring 27")

    def test_a_bad_file_changes_nothing(self):
        self.add_calendar()
        good = self.client.get("/settings/export").json()["calendars"][0]
        good["slug"] = "other"
        bad = [{"slug": "../evil"}, {"slug": "a\n"}, {"source_type": "exe"}, {"events": [{"event_name": "x", "date": "soon"}]},
               {"source_type": "csv_url", "source_url": "file:///etc/passwd"}, {"default_duration_minutes": 0}, {"name": ""},
               {"events": [{"event_name": "x", "date": "9999-12-31"}]},
               {"events": [{"event_name": "x", "date": "9999-12-31", "start_time": "23:00"}]}]
        for data in [b"", b"[]", b"{}", b"\xff", b"[" * 100_000, *({"calendars": [good, {**good, **change}]} for change in bad)]:
            answer = self.bring(data)
            self.assertEqual(answer.status_code, 400, data)
        self.assertEqual(len(list_sources()), 1)
        self.assertEqual([path.name for path in config.FEEDS_DIR.iterdir()], ["billy_soccer_spring_27.ics"])

    def test_a_failure_halfway_leaves_nothing(self):
        self.add_calendar()
        one = self.client.get("/settings/export").json()["calendars"][0]
        first, second = {**one, "slug": "first"}, {**one, "slug": "second"}
        real = ics_generator.generate_ics

        def full_disk(events, source_id, name, slug, **kwargs):
            if slug == "second":
                raise OSError("No space left on device")
            return real(events, source_id, name, slug, **kwargs)

        with mock.patch("services.ics_generator.generate_ics", full_disk), self.assertRaises(OSError):
            transfer.import_calendars(json.dumps({"calendars": [first, second]}).encode(), None, None)
        self.assertEqual([source.slug for source in list_sources()], ["billy_soccer_spring_27"])
        self.assertEqual([path.name for path in config.FEEDS_DIR.iterdir()], ["billy_soccer_spring_27.ics"])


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

    def test_other_ways_to_write_those_addresses(self):
        never = ["100.100.100.200", "fd00:ec2::254", "168.63.129.16", "192.0.0.192", "fd20:ce::254", "fe80::1",
                 "64:ff9b::a9fe:a9fe", "::169.254.169.254", "::ffff:100.100.100.200", "2002:a9fe:a9fe::1",
                 "::ffff:0:169.254.169.254", "::ffff:0:10.0.0.1", "::ffff:0:8.8.8.8"]
        private = ["fec0::1", "64:ff9b::a00:1", "::10.0.0.1", "::7f00:1", "2002:a00:1::1", "fd12::1", "::1"]
        for address in never:
            for allowed in (True, False):
                with self.assertRaisesRegex(UserError, "never opens", msg=address):
                    fetch._check_address(address, allowed)
        for address in private:
            fetch._check_address(address, True)
            with self.assertRaisesRegex(UserError, "private network", msg=address):
                fetch._check_address(address, False)
        for address in ("8.8.8.8", "2606:4700::1111", "64:ff9b::808:808", "::ffff:8.8.8.8"):
            fetch._check_address(address, False)

    def test_other_problems(self):
        update_settings({"allow_private_links": "1"})
        self.assertIn("error 404", self.refused(self.site + "/missing"))
        for url in ("file:///etc/passwd", "ftp://example.com/a", "/etc/passwd", "http://"):
            self.assertIn("full link", self.refused(url), url)
        with mock.patch("services.fetch.MAX_UPLOAD_SIZE", 10):
            self.assertIn("larger than", self.refused(self.site + "/a.csv"))

    def test_a_corrected_time_replaces_the_event(self):
        """An earlier version read "6:30 PM" as 06:30. The next sync must not leave both."""
        update_settings({"allow_private_links": "1"})
        with mock.patch.object(_Site, "data", CSV.replace(b"18:00", b"6:30 PM")):
            with mock.patch("services.parser._parse_time", return_value="06:30"):
                self.add_calendar(source_type="csv_url", source_url=self.site + "/a.csv")
            wrong = self.client.get(FEED).text
            sync.sync_all_sources()
            right = self.client.get(FEED).text
            sync.sync_all_sources()
        self.assertEqual([event["start_time"] for event in json.loads(self.source().events_json)], ["18:30", "10:00"])
        self.assertEqual((wrong.count("BEGIN:VEVENT"), right.count("BEGIN:VEVENT")), (2, 2))
        self.assertIn("T123000Z", wrong)    # 6:30 in Chicago
        self.assertNotIn("T123000Z", right)
        self.assertIn("20270306T003000Z", right)

        def ids(feed):
            return set(re.findall("UID:(.*)", feed))

        # A calendar app sees the old event leave the feed and a new one arrive
        self.assertEqual(len(ids(wrong) | ids(right)), 4)
        self.assertEqual(ids(self.client.get(FEED).text), ids(right))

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
        copy = sqlite3.connect(self.data / "db.sqlite.before-v4")
        self.assertEqual(copy.execute("SELECT name FROM sources").fetchall(), [("Old League",)])
        self.assertEqual(copy.execute("PRAGMA user_version").fetchone(), (0,))
        copy.close()


class FailedUpgradeTests(AppTest):
    def setUp(self):
        super().setUp()
        for name in ("db.sqlite", "db.sqlite-wal", "db.sqlite-shm"):
            (self.data / name).unlink(missing_ok=True)
        conn = sqlite3.connect(self.data / "db.sqlite")
        conn.executescript(OLD_SCHEMA)
        conn.close()
        self.copy = self.data / "db.sqlite.before-v4"

    def test_the_first_copy_survives_an_upgrade_that_keeps_failing(self):
        broken = [*database._MIGRATIONS[:-1], database._MIGRATIONS[-1] + "INSERT INTO nowhere VALUES (1);"]
        with mock.patch("database._MIGRATIONS", broken):
            for _ in range(3):
                with self.assertRaises(sqlite3.OperationalError):
                    init_db()
                conn = sqlite3.connect(self.copy)
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone(), (0,))
                self.assertEqual(conn.execute("SELECT name FROM sources").fetchall(), [("Old League",)])
                conn.close()
        init_db()
        self.assertEqual(self.source().slug, "old_league")

    def test_an_interrupted_copy_does_not_pass_for_a_good_one(self):
        partial = self.data / "db.sqlite.before-v4.tmp"
        partial.write_bytes(b"half a cop")
        with mock.patch("database.os.fsync", side_effect=OSError("No space left")), self.assertRaises(OSError):
            init_db()
        self.assertFalse(self.copy.exists())
        with database.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        init_db()
        self.assertFalse(partial.exists())
        self.assertTrue(self.copy.exists())

    def test_a_damaged_copy_stops_the_upgrade(self):
        def damage(handle):
            os.pwrite(handle, b"\xff" * 4096, 4096)

        with mock.patch("database.os.fsync", side_effect=damage), self.assertRaisesRegex(RuntimeError, "damaged"):
            init_db()
        self.assertEqual([path.name for path in self.data.glob("*.before-*")], [])
        with database.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        init_db()
        self.assertEqual(self.source().slug, "old_league")
        self.assertTrue(self.copy.exists())


class StopTests(AppTest):
    def test_the_running_sync_finishes_and_no_other_begins(self):
        self.add_calendar()
        self.add_calendar(kid_name="Alex")
        reading, gate, read = threading.Event(), threading.Event(), []

        def slowly(source):
            read.append(source.id)
            reading.set()
            gate.wait(10)
            raise UserError("Finished")

        with mock.patch("services.sync._read_schedule", side_effect=slowly):
            syncs = threading.Thread(target=sync.sync_all_sources)
            syncs.start()
            self.assertTrue(reading.wait(10))
            self.client.post("/api/sources/1/sync")
            stop = threading.Thread(target=scheduler.stop_scheduler)
            stop.start()
            stop.join(.3)
            self.assertTrue(stop.is_alive(), "It did not wait")
            gate.set()
            stop.join(10)
            syncs.join(10)
            self.wait()
        self.assertEqual(len(read), 1)
        self.assertEqual(self.source(read[0]).error_message, "Finished")

    def test_it_does_not_wait_for_ever(self):
        with mock.patch("services.sync._FINISH_SECONDS", .1), sync._busy:
            scheduler.stop_scheduler()
        self.assertIn("middle of a sync", logs.recent("warnings")[0]["message"])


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


class KnownPlacesTests(AppTest):
    ADDRESS = "100 Example Ave, Springfield"

    def save(self, text, client=None):
        return self.send("POST", "/settings/places", client, data={"places": text})

    def test_an_admin_enters_them_and_the_next_sync_uses_them(self):
        self.add_calendar()
        self.assertEqual(self.source().events_json.count("Memorial Stadium"), 2)
        self.assertEqual(self.save(f"\n Memorial   Stadium = {self.ADDRESS}\nNorth Park=1 Example St = Gate 2\n").status_code, 200)
        self.assertEqual(venues.known_places(), {"Memorial Stadium": self.ADDRESS, "North Park": "1 Example St = Gate 2"})
        self.assertIn(f"Memorial Stadium = {self.ADDRESS}\n", self.client.get("/settings/places/edit").text)
        self.client.post("/api/sources/1/sync")
        self.wait()
        self.assertIn("LOCATION:100 Example Ave", self.client.get(FEED).text)
        self.assertEqual(self.save("").status_code, 200)
        self.assertEqual(venues.known_places(), {})

    def test_mistakes_change_nothing(self):
        self.save(f"North Park = {self.ADDRESS}")
        for text in ("South Park", "= x", "South Park =", "--- = x", "a = " + "x" * 600,
                     "\n".join(f"Park {n} = x" for n in range(201))):
            answer = self.save(text)
            self.assertEqual((answer.status_code, answer.json()["field"]), (400, "places"), text[:30])
        self.assertEqual(venues.known_places(), {"North Park": self.ADDRESS})

    def test_only_admins(self):
        self.create_admin()
        accounts.create_user("Sam", "sam", "", PASSWORD)
        sam = self.signed_in("sam")
        self.assertEqual(self.save("North Park = x", sam).status_code, 403)
        self.assertEqual(sam.get("/settings/places/edit").status_code, 403)
        self.assertNotIn("Known places", sam.get("/settings/calendars").text)
        self.assertIn("Known places", self.client.get("/settings/calendars").text)

    def test_an_upgrade_keeps_the_addresses_an_earlier_version_knew(self):
        self.add_calendar()
        self.add_calendar(kid_name="Alex")
        self.add_calendar(kid_name="Edited")

        def event(location, description):
            return {"event_name": "Game", "date": "2027-03-05", "start_time": "18:00", "location": location, "description": description}

        events = [event(self.ADDRESS, "Wear Blue\nCedar Fields - Phase 1 - 5A - 20x30"),
                  event(self.ADDRESS, "Cedar Fields - Phase 1 - 5C - 20x30"),
                  event("9 Wrong St, Springfield", "Cedar Fields - Phase 1 - 7"),
                  event("2 Example St, Springfield", "North Park"),       # from OpenStreetMap
                  event("Memorial Stadium", "Bring water"), event("3 Example St", None)]
        with connect() as conn:
            conn.execute("DELETE FROM settings WHERE key = 'known_places'")
            conn.execute("UPDATE sources SET events_json = ? WHERE id = 1", (json.dumps(events),))
            conn.execute("UPDATE sources SET events_json = 'broken' WHERE id = 2")
            conn.execute("UPDATE sources SET events_json = ?, events_edited = 1 WHERE id = 3",
                         (json.dumps([event("5 Example St", "South Park")]),))
        cache = self.data / "venue_cache.json"
        cache.write_text(json.dumps({"north park": "2 Example St, Springfield"}))
        venues.learn_places()
        self.assertEqual(venues.known_places(), {"Cedar Fields Phase 1": self.ADDRESS})
        found = venues.resolve_locations(["Cedar Fields - Phase One - 9B", "North Park"])
        self.assertEqual(list(found.values()), [self.ADDRESS, "2 Example St, Springfield"])
        # Only once, so what an admin removes stays away
        self.save("")
        venues.learn_places()
        self.assertEqual(venues.known_places(), {})


if __name__ == "__main__":
    unittest.main()
