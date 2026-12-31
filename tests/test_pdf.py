"""Tests for PDF / i9 Sports schedule parsing."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from services.enrich import enrich_events
from services.pdf import parse_schedule_text
from services.parser import auto_detect_columns, dataframe_to_events

# Realistic Tesseract output from the i9 Sports image PDF (upscaled, PSM 6)
I9_OCR = """
©0 Jordan Example
'&PORTS 2031 Fall Soccer
bh SO S14
| Date Arrive/Practice GameTime Gamelnfo Driving Directions Practice Area Field Opponent Home/Away Jersey Color Snacks
04/12/2031 11:55 AM 12:40PM Opening Day Maple Grove Church NA Field 1 SO S13 Away Blue
04/19/2031 8:30 AM 9:15 AM Maple Grove Church NA Field 2 SO S12 Away Blue
Photo Day
04/26/2031 8:30 AM 9:15 AM Maple Grove Church NA Field 2 SO S11 Home Red
05/03/2031 8:30 AM 9:15 AM Maple Grove Church NA Field 2 SO S13 Home Red
05/10/2031 No Game
05/17/2031 11:55 AM 12:40 PM Maple Grove Church NA Field 1 SO S12 Home Red
05/24/2031 TBD TBD TBD Maple Grove Church TBD TBD TBD TBD TBD
05/31/2031 TBD TBD TBD Maple Grove Church TBD TBD TBD TBD TBD
NOTE: In the event that games cannot be played 06/07/2031,06/14/2031 may be used for rescheduling.
Team: SO S14 Program Location: Maple Grove Church
Weather Hotline: 555-010-0100
"""


class I9ScheduleParseTests(unittest.TestCase):
    def setUp(self):
        self.df = parse_schedule_text(I9_OCR)

    def test_skips_no_game(self):
        dates = list(self.df["Date"])
        self.assertNotIn("05/10/2031", dates)
        self.assertEqual(len(self.df), 7)

    def test_game_time_not_arrive_time(self):
        first = self.df.iloc[0]
        self.assertEqual(first["Time"], "12:40 PM")
        self.assertIn("11:55 AM", first["Description"])

    def test_home_away_and_opponent(self):
        first = self.df.iloc[0]
        self.assertEqual(first["Home Team"], "SO S13")
        self.assertEqual(first["Away Team"], "SO S14")
        home_row = self.df[self.df["Date"] == "04/26/2031"].iloc[0]
        self.assertEqual(home_row["Home Team"], "SO S14")
        self.assertEqual(home_row["Away Team"], "SO S11")

    def test_photo_day_attaches_to_previous(self):
        row = self.df[self.df["Date"] == "04/19/2031"].iloc[0]
        self.assertIn("Photo Day", row["Game Info"])

    def test_field_in_location(self):
        first = self.df.iloc[0]
        self.assertIn("Field 1", first["Location"])
        self.assertIn("Maple Grove Church", first["Location"])

    def test_opening_day_and_jersey(self):
        first = self.df.iloc[0]
        self.assertIn("Opening Day", first["Description"])
        self.assertIn("Wear Blue", first["Description"])

    def test_dollar_sign_ocr_fixed(self):
        text = I9_OCR.replace("SO S13", "SO $13")
        df = parse_schedule_text(text)
        self.assertEqual(df.iloc[0]["Away Team"], "SO S14")
        self.assertEqual(df.iloc[0]["Home Team"], "SO S13")

    def test_pipeline_event_titles(self):
        mapping = auto_detect_columns(list(self.df.columns))
        events = dataframe_to_events(self.df, mapping)
        with mock.patch("services.venues.known_places", return_value={"Maple Grove Church": "100 Example Ave, Springfield"}):
            events = enrich_events(
                events, kid_name="Jordan", sport="Soccer", duration_minutes=60,
            )
        names = [e.event_name for e in events]
        self.assertTrue(any("Jordan Soccer Field 1 @ SO S13" == n for n in names))
        self.assertTrue(any("Field 2 vs SO S11" in n for n in names))
        self.assertTrue(all("05-10" not in (e.date or "") for e in events))
        first = next(e for e in events if e.date == "2031-04-12")
        self.assertEqual(first.location, "100 Example Ave, Springfield")
        self.assertEqual(first.start_time, "12:40")
        self.assertEqual(first.end_time, "13:40")


class LivePdfTests(unittest.TestCase):
    """Optional: parse a real i9 PDF, named in I9_PDF, when Tesseract is installed."""

    PDF = Path(os.getenv("I9_PDF", "i9-schedule.pdf"))

    def test_real_pdf(self):
        if not self.PDF.exists():
            self.skipTest("i9 PDF not on disk")
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
        except Exception:
            self.skipTest("Tesseract not installed")
        from services.pdf import pdf_to_dataframe
        df = pdf_to_dataframe(self.PDF.read_bytes())
        self.assertGreaterEqual(len(df), 6)
        self.assertIn("Date", df.columns)
        self.assertRegex(str(df["Date"].iloc[0]), r"\d+/\d+/\d+")


if __name__ == "__main__":
    unittest.main()
