"""Tests for PDF / i9 Sports schedule parsing."""

from __future__ import annotations

import unittest
from pathlib import Path

from services.enrich import enrich_events
from services.pdf import parse_schedule_text
from services.parser import auto_detect_columns, dataframe_to_events
from services.venues import match_known_venue

# Realistic Tesseract output from the i9 Sports image PDF (upscaled, PSM 6)
I9_OCR = """
©0 Gregory Sanders
'&PORTS 2026 Fall Soccer
bh SO S04
| Date Arrive/Practice GameTime Gamelnfo Driving Directions Practice Area Field Opponent Home/Away Jersey Color Snacks
09/12/2026 11:45 AM 12:25PM Opening Day High Pointe Church NA Field 1 SO S03 Away Blue
09/19/2026 10:05 AM 10:45 AM High Pointe Church NA Field 2 SO S02 Away Blue
Photo Day
09/26/2026 10:05 AM 10:45 AM High Pointe Church NA Field 2 SO S01 Home Red
10/03/2026 10:05 AM 10:45 AM High Pointe Church NA Field 2 SO S03 Home Red
10/10/2026 No Game
10/17/2026 11:45 AM 12:25 PM High Pointe Church NA Field 1 SO S02 Home Red
10/24/2026 TBD TBD TBD High Pointe Church TBD TBD TBD TBD TBD
10/31/2026 TBD TBD TBD High Pointe Church TBD TBD TBD TBD TBD
NOTE: In the event that games cannot be played 11/07/2026,11/14/2026 may be used for rescheduling.
Team: SO S04 Program Location: High Pointe Church
Weather Hotline: 469-301-6161
"""


class I9ScheduleParseTests(unittest.TestCase):
    def setUp(self):
        self.df = parse_schedule_text(I9_OCR)

    def test_skips_no_game(self):
        dates = list(self.df["Date"])
        self.assertNotIn("10/10/2026", dates)
        self.assertEqual(len(self.df), 7)

    def test_game_time_not_arrive_time(self):
        first = self.df.iloc[0]
        self.assertEqual(first["Time"], "12:25 PM")
        self.assertIn("11:45 AM", first["Description"])

    def test_home_away_and_opponent(self):
        first = self.df.iloc[0]
        self.assertEqual(first["Home Team"], "SO S03")
        self.assertEqual(first["Away Team"], "SO S04")
        home_row = self.df[self.df["Date"] == "09/26/2026"].iloc[0]
        self.assertEqual(home_row["Home Team"], "SO S04")
        self.assertEqual(home_row["Away Team"], "SO S01")

    def test_photo_day_attaches_to_previous(self):
        row = self.df[self.df["Date"] == "09/19/2026"].iloc[0]
        self.assertIn("Photo Day", row["Game Info"])

    def test_field_in_location(self):
        first = self.df.iloc[0]
        self.assertIn("Field 1", first["Location"])
        self.assertIn("High Pointe Church", first["Location"])

    def test_opening_day_and_jersey(self):
        first = self.df.iloc[0]
        self.assertIn("Opening Day", first["Description"])
        self.assertIn("Wear Blue", first["Description"])

    def test_dollar_sign_ocr_fixed(self):
        text = I9_OCR.replace("SO S03", "SO $03")
        df = parse_schedule_text(text)
        self.assertEqual(df.iloc[0]["Away Team"], "SO S04")
        self.assertEqual(df.iloc[0]["Home Team"], "SO S03")

    def test_pipeline_event_titles(self):
        mapping = auto_detect_columns(list(self.df.columns))
        events = dataframe_to_events(self.df, mapping)
        events = enrich_events(
            events, kid_name="Gregory", sport="Soccer", duration_minutes=60,
        )
        names = [e.event_name for e in events]
        self.assertTrue(any("Gregory Soccer Field 1 @ SO S03" == n for n in names))
        self.assertTrue(any("Field 2 vs SO S01" in n for n in names))
        self.assertTrue(all("10/10" not in (e.date or "") for e in events))
        first = next(e for e in events if e.date == "2026-09-12")
        self.assertEqual(first.location, "3464 N Central Expy, McKinney, TX 75071")
        self.assertEqual(first.start_time, "12:25")
        self.assertEqual(first.end_time, "13:25")


class HighPointeVenueTests(unittest.TestCase):
    def test_alias(self):
        self.assertEqual(
            match_known_venue("High Pointe Church Field 1"),
            "3464 N Central Expy, McKinney, TX 75071",
        )


class LivePdfTests(unittest.TestCase):
    """Optional: parse the real i9 PDF when Tesseract and the file are present."""

    PDF = Path("/Users/dodgerbluee/Downloads/i9SportsScheduleForSO S04.pdf")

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
        self.assertTrue(df["Date"].astype(str).str.contains("09/12/2026").any())


if __name__ == "__main__":
    unittest.main()
