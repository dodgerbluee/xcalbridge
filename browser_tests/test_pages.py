from __future__ import annotations

import unittest

from playwright.sync_api import expect

from browser_tests.base import BrowserTest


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
