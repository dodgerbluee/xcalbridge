"""Opens the real app in a browser, against a temporary data folder."""

from __future__ import annotations

import shutil
import socket
import threading
import time
import unittest
from typing import Literal

import uvicorn
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Browser, Page, Playwright, sync_playwright

from tests.base import PASSWORD  # also points the app at its temporary folder

import main
from config import DATA_DIR
from database import update_settings
from services import accounts

PHONE, DESKTOP = {"width": 390, "height": 844}, {"width": 1280, "height": 900}


class BrowserTest(unittest.TestCase):
    playwright: Playwright
    browser: Browser

    @classmethod
    def setUpClass(cls) -> None:
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        cls.browser = cls.playwright.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self) -> None:
        for child in DATA_DIR.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        accounts._secret = b""
        accounts._failures.clear()
        listener = socket.create_server(("127.0.0.1", 0))
        self.site = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(main.app, log_config=None, proxy_headers=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()

        def stop() -> None:
            server.should_exit = True
            thread.join(30)
            listener.close()

        self.addCleanup(stop)
        while not server.started:
            self.assertTrue(thread.is_alive(), "The app did not start")
            time.sleep(.05)
        update_settings({"address_lookup": "0"})  # no test may reach the internet

    def open(self, username: str = "", path: str = "/", size=DESKTOP, theme: Literal["light", "dark"] = "light",
             touch: bool = False) -> Page:
        """A browser of its own, signed in when a username is given."""
        context = self.browser.new_context(base_url=self.site, viewport=size, color_scheme=theme,
                                           has_touch=touch, is_mobile=touch)
        context.set_default_timeout(10_000)
        self.addCleanup(context.close)
        page = context.new_page()
        # Scripts and styles that the app's own rules block show up here
        page.on("pageerror", lambda error: self.fail(str(error)))
        if username:
            page.goto("/sign-in")
            page.get_by_label("Username").fill(username)
            page.get_by_label("Password").fill(PASSWORD)
            page.get_by_role("button", name="Sign in", exact=True).click()
            page.wait_for_url("**/")
        page.goto(path)
        return page

    def add_people(self) -> None:
        """Robin is the admin and Sam is not."""
        accounts.create_user("Robin", "robin", "", PASSWORD, first=True)
        accounts.create_user("Sam", "sam", "", PASSWORD)

    def check_accessibility(self, page: Page, where: str) -> None:
        found = Axe().run(page, options={"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]})
        problems = [f"{problem['id']}: {node['html'][:150]} {node.get('failureSummary', '')}"
                    for problem in found.response["violations"] for node in problem["nodes"]]
        self.assertEqual(problems, [], where)
