"""Tests for field extraction, titles, duration, and venue aliases."""

from __future__ import annotations

import unittest
from unittest import mock

from models import EventData, build_calendar_name
from services.enrich import apply_default_end, extract_field, format_event_title, enrich_events
from services.parser import _parse_date, _parse_time
from services.venues import match_known_venue


class FieldExtractionTests(unittest.TestCase):
    def test_cedar_fields_pitch_code(self):
        self.assertEqual(
            extract_field("Cedar Fields - Phase 1 - 5A - 20x30"),
            "5A",
        )
        self.assertEqual(
            extract_field("Cedar Fields - Phase 1 - 5C - 20x30"),
            "5C",
        )

    def test_labeled_field(self):
        self.assertEqual(extract_field("Veterans Park Field 12"), "12")
        self.assertEqual(extract_field("Northside Fld 3B"), "3B")
        self.assertEqual(extract_field("Complex, Field #7"), "7")

    def test_no_field(self):
        self.assertIsNone(extract_field("Memorial Stadium"))
        self.assertIsNone(extract_field(None))
        self.assertIsNone(extract_field(""))


class TitleTests(unittest.TestCase):
    def test_full_title(self):
        self.assertEqual(
            format_event_title("Taylor", "Soccer", "5A", "vs River Otters"),
            "Taylor Soccer Field 5A vs River Otters",
        )

    def test_already_prefixed_field(self):
        self.assertEqual(
            format_event_title("Alex", "Soccer", "Field 12", "@ Lions"),
            "Alex Soccer Field 12 @ Lions",
        )

    def test_partial(self):
        self.assertEqual(format_event_title(None, None, None, "Practice"), "Practice")
        self.assertEqual(format_event_title("Tay", None, None, "Practice"), "Tay Practice")


class DurationTests(unittest.TestCase):
    def test_ninety_minutes(self):
        self.assertEqual(apply_default_end("11:00", 90), "12:30")
        self.assertEqual(apply_default_end("18:00", 90), "19:30")

    def test_wraps_midnight(self):
        self.assertEqual(apply_default_end("23:30", 60), "00:30")


PLACES = {"Cedar Fields Phase One": "1 Example Ave, Springfield", "Cedar Fields Phase 2": "2 Example Dr, Springfield",
          "Cedar Fields": "3 Example Rd, Springfield", "North Park": "4 Example St, Springfield"}


class KnownPlaceTests(unittest.TestCase):
    def test_the_same_place_written_differently(self):
        for address, locations in {
            "1 Example Ave, Springfield": ["Cedar Fields - Phase 1 - 5A - 20x30", "CEDAR  FIELDS PHASE ONE", "CedarFields Phase1 Field 3"],
            "2 Example Dr, Springfield": ["Cedar Fields - Phase 2 - 7A", "Cedar Fields Phase Two Field 3", "Cedar Fields Phase II"],
            "3 Example Rd, Springfield": ["Cedar Fields", "Cedar Fields Phase 12", "Cedar Fields Phase 3"],
            # As a scan may be read
            "4 Example St, Springfield": ["North Pork Field 2", "Northt Park"],
        }.items():
            for location in locations:
                self.assertEqual(match_known_venue(location, PLACES), address, location)

    def test_other_places(self):
        for location in ("Some Random Gym", "South Park", "Park North", "Cedar", "North", "", "Northern Park"):
            self.assertIsNone(match_known_venue(location, PLACES), location)


class DateTimeParseTests(unittest.TestCase):
    def test_weekday_date(self):
        self.assertEqual(_parse_date("Saturday, April 12, 2031"), "2031-04-12")
        self.assertEqual(_parse_date("Thursday, May  1, 2031"), "2031-05-01")

    def test_time_with_zone(self):
        self.assertEqual(_parse_time("11:00 CST"), "11:00")
        self.assertEqual(_parse_time("18:00 CDT"), "18:00")

    def test_morning_and_afternoon(self):
        for text, expected in {"6:30 PM": "18:30", "6:30PM": "18:30", "6:30 pm": "18:30", "6:30 PM EDT": "18:30", "6 PM": "18:00",
                               "6:30 AM": "06:30", "12:15 AM": "00:15", "12:15 PM": "12:15", "11:00 CST": "11:00"}.items():
            self.assertEqual(_parse_time(text), expected, text)


class EnrichPipelineTests(unittest.TestCase):
    def test_enriches_cedar_fields_row(self):
        with mock.patch("services.venues.known_places", return_value=PLACES):
            events = enrich_events([EventData(
                event_name="vs River Otters",
                date="2031-05-01",
                start_time="18:00",
                location="Cedar Fields - Phase 1 - 5C - 20x30",
            )],
                kid_name="Taylor", sport="Soccer", duration_minutes=90)
        ev = events[0]
        self.assertEqual(ev.event_name, "Taylor Soccer Field 5C vs River Otters")
        self.assertEqual(ev.location, "1 Example Ave, Springfield")
        self.assertEqual(ev.end_time, "19:30")
        self.assertIn("Cedar Fields", ev.description or "")


class CalendarNameTests(unittest.TestCase):
    def test_two_digit_year(self):
        self.assertEqual(
            build_calendar_name("Billy", "Football", "Spring", 2026),
            "Billy Football Spring 26",
        )
        self.assertEqual(
            build_calendar_name("Billy", "Football", "Spring", 26),
            "Billy Football Spring 26",
        )

    def test_skips_blanks(self):
        self.assertEqual(build_calendar_name("Taylor", "Soccer", None, 2026), "Taylor Soccer 26")


if __name__ == "__main__":
    unittest.main()
