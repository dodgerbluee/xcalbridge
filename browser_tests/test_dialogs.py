from __future__ import annotations

import unittest

from playwright.sync_api import expect

from browser_tests.base import BrowserTest
from services import invites


class DialogTests(BrowserTest):
    def setUp(self) -> None:
        super().setUp()
        self.add_people()

    def test_known_places_are_not_lost_without_asking(self):
        page = self.open("robin", "/settings/calendars")
        row = page.locator(".row", has_text="Known places")
        places = page.get_by_label("One place per line")
        row.get_by_role("button", name="Edit").click()
        for leave in (lambda: page.keyboard.press("Escape"), lambda: page.get_by_role("button", name="Cancel").click(),
                      lambda: page.get_by_role("button", name="Close").click(), lambda: page.mouse.click(3, 3)):
            places.fill("North Park = 1 Example Ave")
            leave()
            question = page.get_by_role("alertdialog", name="Discard changes?")
            question.get_by_role("button", name="Keep editing").click()
            expect(places).to_have_value("North Park = 1 Example Ave")
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Discard changes").click()
        expect(places).to_have_count(0)
        # Nothing was typed, so there is nothing to ask
        row.get_by_role("button", name="Edit").click()
        page.keyboard.press("Escape")
        expect(places).to_have_count(0)

    def test_a_question_can_be_closed(self):
        invites.create("For Alex", False, 1)
        page = self.open("robin", "/admin/users")
        page.get_by_role("button", name="Revoke").click()
        question = page.get_by_role("alertdialog", name="Revoke this invite?")
        question.get_by_role("button", name="Close").click()
        expect(question).to_have_count(0)
        expect(page.get_by_role("button", name="Revoke")).to_be_focused()
        self.assertEqual(len(invites.list_open()), 1)


if __name__ == "__main__":
    unittest.main()
