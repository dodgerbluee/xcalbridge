from __future__ import annotations

import unittest

from playwright.sync_api import expect

from browser_tests.base import DESKTOP, PHONE, BrowserTest
from database import connect
from services import accounts, invites, logs
from tests.base import CSV, PASSWORD

SCREENS = ("/", "/sources/1/events", "/settings/calendars", "/settings/integrations", "/settings/appearance",
           "/settings/account", "/settings/data", "/admin/users", "/admin/sign-in", "/admin/logs")
# How far from its middle a button can still be pressed, up and down or sideways
REACH = """button => {
    const box = button.getBoundingClientRect(), x = box.x + box.width / 2, y = box.y + box.height / 2;
    const reach = (dx, dy) => {
        let far = 0;
        while (far < 100 && button.contains(document.elementFromPoint(x + dx * (far + 1), y + dy * (far + 1)))) far++;
        return far;
    };
    return Math.min(reach(0, 1) + reach(0, -1), reach(1, 0) + reach(-1, 0)) + 1;
}"""


class PageTests(BrowserTest):
    def setUp(self) -> None:
        super().setUp()
        self.add_people()

    def add_calendar(self, page) -> None:
        page.get_by_role("button", name="Add calendar").click()
        dialog = page.get_by_role("dialog", name="Add calendar")
        dialog.get_by_label("Player").fill("Billy")
        dialog.get_by_label("Sport").fill("Soccer")
        dialog.get_by_label("Season").select_option("Spring")
        dialog.get_by_label("Year").fill("2027")
        dialog.get_by_label("Schedule").select_option("csv_upload")
        dialog.get_by_label("File").set_input_files({"name": "a.csv", "mimeType": "text/csv", "buffer": CSV})
        dialog.get_by_role("button", name="Preview events").click()
        expect(dialog.locator(".preview tbody tr")).to_have_count(2)
        dialog.get_by_role("button", name="Add calendar").click()
        expect(dialog).to_have_count(0)
        expect(page.get_by_text("Synced", exact=True)).to_be_visible(timeout=20_000)

    def test_from_a_schedule_to_a_feed(self):
        for size in (PHONE, DESKTOP):
            with self.subTest(size=size):
                page = self.open("sam", size=size)
                self.add_calendar(page)
                page.get_by_role("link", name="Billy Soccer Spring 27").first.click()
                expect(page.get_by_role("heading", name="Billy Soccer Spring 27")).to_be_visible()
                feed = page.locator("[data-feed]").get_attribute("href")
                self.assertIn("BEGIN:VEVENT", page.request.get(feed).text())
                page.get_by_role("button", name="Edit").click()
                page.get_by_role("button", name="Delete calendar").click()
                page.get_by_role("alertdialog").get_by_role("button", name="Delete calendar").click()
                expect(page.get_by_text("No calendars yet")).to_be_visible()

    def test_every_page_is_accessible_and_fits(self):
        invites.create("For Alex", True, 1)
        self.add_calendar(self.open("robin"))
        for size in (PHONE, DESKTOP):
            for theme in ("light", "dark"):
                page = self.open("robin", size=size, theme=theme)
                for path in SCREENS:
                    with self.subTest(path=path, width=size["width"], theme=theme):
                        page.goto(path)
                        if path == "/admin/logs":
                            page.locator("#logs time").first.wait_for()
                        self.check_accessibility(page, path)
                        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), size["width"])
                page.goto("/")
                page.locator("#menu-button").click()
                self.check_accessibility(page, "the menu")
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Edit").click()
                page.locator(".preview").wait_for()
                self.check_accessibility(page, "the calendar dialog")
                self.check_accessibility(self.open(path="/sign-in", size=size, theme=theme), "/sign-in")

    def test_buttons_are_large_enough_to_press(self):
        self.add_calendar(self.open("robin"))
        for size, touch, least in ((PHONE, True, 44), (DESKTOP, True, 44), (DESKTOP, False, 40)):
            page = self.open("robin", size=size, touch=touch)
            for path, buttons in (("/", ".list .row-control button"), ("/settings/appearance", ".swatch"),
                                  ("/settings/appearance", ".segments input")):
                page.goto(path)
                sizes = [button.evaluate(REACH) for button in page.locator(buttons).all()]
                self.assertGreater(len(sizes), 2)
                self.assertGreaterEqual(min(sizes), least - 1, (path, buttons, size, touch, sizes))

    def test_the_menu_names_the_person_once(self):
        page = self.open("robin")
        page.locator("#menu-button").click()
        expect(page.locator("#menu-items")).to_be_visible()
        self.assertEqual(page.locator("#account-menu").inner_text().count("robin"), 1)

    def test_settings_rows_stay_readable(self):
        page = self.open("robin", "/settings/calendars")
        self.assertLessEqual(page.locator(".rows").bounding_box()["width"], 760)

    def test_logs(self):
        page = self.open("robin", "/admin/logs")
        expect(page.locator("#logs")).to_contain_text("robin signed in")
        logs._buffer.entries.clear()
        for choice, words in (("errors", "No errors"), ("warnings", "No warnings"), ("all", "Nothing")):
            page.get_by_label("Show").select_option(choice)
            expect(page.locator("#logs")).to_have_text(f"{words} since the app started.")
        self.open("sam").request.get("/admin/users")
        expect(page.locator("#logs li").first).to_contain_text("Refused GET /admin/users")
        expect(page.locator("#logs li").first).to_contain_text("· sam")

    def test_setting_up(self):
        with connect() as conn:
            conn.execute("DELETE FROM users")
        accounts.announce_setup_code()
        page = self.open()
        page.wait_for_url("**/setup")
        self.check_accessibility(page, "/setup")
        page.get_by_label("Setup code").fill(accounts._setup_code)
        page.get_by_label("Username").fill("robin")
        page.get_by_label("Password", exact=True).fill(PASSWORD)
        page.get_by_label("Password again").fill(PASSWORD)
        page.get_by_role("button", name="Create account").click()
        expect(page.get_by_text("No calendars yet")).to_be_visible()


class ReferenceTests(BrowserTest):
    def test_the_api_reference_needs_no_internet(self):
        self.add_people()
        page = self.open("robin")
        elsewhere, problems = [], []
        page.on("request", lambda request: request.url.startswith((self.site, "data:", "blob:")) or elsewhere.append(request.url))
        page.on("console", lambda message: message.type == "error" and problems.append(message.text))
        page.goto("/docs")
        page.get_by_role("button", name="GET /api/sources", exact=False).first.click()
        page.get_by_role("button", name="Try it out").click()
        page.get_by_role("button", name="Execute").click()
        expect(page.locator(".live-responses-table tbody .response-col_status").first).to_contain_text("200")
        self.assertEqual((elsewhere, problems), ([], []))


if __name__ == "__main__":
    unittest.main()
