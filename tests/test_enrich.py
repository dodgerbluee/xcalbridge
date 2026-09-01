"""Tests for field extraction, titles, duration, and venue aliases."""

from __future__ import annotations

import unittest

from models import EventData, build_calendar_name
from services.enrich import apply_default_end, extract_field, format_event_title, enrich_events
from services.parser import _parse_date, _parse_time
from services.venues import match_known_venue


class FieldExtractionTests(unittest.TestCase):
    def test_ruschhaupt_pitch_code(self):
        self.assertEqual(
            extract_field("Al Ruschhaupt - Phase 1 - 5A - 20x30"),
            "5A",
        )
        self.assertEqual(
            extract_field("Al Ruschhaupt - Phase 1 - 5C - 20x30"),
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
            format_event_title("Natalie", "Soccer", "5A", "vs Mighty T-Rexes"),
            "Natalie Soccer Field 5A vs Mighty T-Rexes",
        )

    def test_already_prefixed_field(self):
        self.assertEqual(
            format_event_title("Greg", "Soccer", "Field 12", "@ Lions"),
            "Greg Soccer Field 12 @ Lions",
        )

    def test_partial(self):
        self.assertEqual(format_event_title(None, None, None, "Practice"), "Practice")
        self.assertEqual(format_event_title("Nat", None, None, "Practice"), "Nat Practice")


class DurationTests(unittest.TestCase):
    def test_ninety_minutes(self):
        self.assertEqual(apply_default_end("11:00", 90), "12:30")
        self.assertEqual(apply_default_end("18:00", 90), "19:30")

    def test_wraps_midnight(self):
        self.assertEqual(apply_default_end("23:30", 60), "00:30")


class VenueAliasTests(unittest.TestCase):
    def test_phase_one(self):
        self.assertEqual(
            match_known_venue("Al Ruschhaupt - Phase 1 - 5A - 20x30"),
            "1986 Park View Ave, McKinney, TX 75072",
        )
        self.assertEqual(
            match_known_venue("Al Ruschhaupt Phase One"),
            "1986 Park View Ave, McKinney, TX 75072",
        )

    def test_phase_two(self):
        self.assertEqual(
            match_known_venue("Al Ruschhaupt - Phase 2 - 7A"),
            "2701 N Brook Dr, McKinney, TX 75070",
        )
        self.assertEqual(
            match_known_venue("Al Ruschhaupt Phase Two Field 3"),
            "2701 N Brook Dr, McKinney, TX 75070",
        )

    def test_unknown(self):
        self.assertIsNone(match_known_venue("Some Random Gym"))


class DateTimeParseTests(unittest.TestCase):
    def test_weekday_date(self):
        self.assertEqual(_parse_date("Saturday, February 28, 2026"), "2026-02-28")
        self.assertEqual(_parse_date("Thursday, March  5, 2026"), "2026-03-05")

    def test_time_with_zone(self):
        self.assertEqual(_parse_time("11:00 CST"), "11:00")
        self.assertEqual(_parse_time("18:00 CDT"), "18:00")


class EnrichPipelineTests(unittest.TestCase):
    def test_enriches_ruschhaupt_row(self):
        events = enrich_events(
            [EventData(
                event_name="vs Mighty T-Rexes",
                date="2026-03-05",
                start_time="18:00",
                location="Al Ruschhaupt - Phase 1 - 5C - 20x30",
            )],
            kid_name="Natalie",
            sport="Soccer",
            duration_minutes=90,
        )
        ev = events[0]
        self.assertEqual(ev.event_name, "Natalie Soccer Field 5C vs Mighty T-Rexes")
        self.assertEqual(ev.location, "1986 Park View Ave, McKinney, TX 75072")
        self.assertEqual(ev.end_time, "19:30")
        self.assertIn("Al Ruschhaupt", ev.description or "")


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
        self.assertEqual(build_calendar_name("Natalie", "Soccer", None, 2026), "Natalie Soccer 26")


if __name__ == "__main__":
    unittest.main()
