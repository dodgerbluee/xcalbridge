from __future__ import annotations

import re
import unittest

from playwright.sync_api import Page, expect

from browser_tests.base import DESKTOP, PHONE, BrowserTest
from browser_tests.test_pages import REACH
from database import connect
from services import accounts, sso
from tests.base import PASSWORD
from tests.idp import SECRET, start_idp


class SingleSignOnTests(BrowserTest):
    """Home login and Work login are connected to Robin and Sam, Club login to nobody. Casey has no password."""

    def setUp(self) -> None:
        super().setUp()
        sso._found.clear()
        self.add_people()
        accounts.create_user("Casey", "casey", "", PASSWORD)
        robin = accounts.get_user(1)
        assert robin is not None
        for name in ("Home login", "Work login", "Club login"):
            idp = start_idp(self)
            sso.save(sso.check(None, self.site, name, idp.issuer, "calendars", SECRET, sso.NEW_SCOPES, True,
                               name == "Home login"), robin)
        self.last_issuer = idp.issuer
        with connect() as conn:
            for user_id, provider_id, when in ((1, 1, None), (1, 2, "2026-12-30T17:27:00+00:00"), (2, 1, None), (2, 2, None),
                                               (3, 1, None)):
                conn.execute("INSERT INTO connections SELECT id, ?, issuer, ?, ?, ? FROM providers WHERE id = ?",
                             (user_id, f"old-{user_id}", when, when, provider_id))
            conn.execute("UPDATE users SET password_hash = '' WHERE id = 3")

    def check(self, page: Page, where: str, popup: str = "") -> None:
        if popup:
            page.get_by_role("dialog", name=popup).or_(page.get_by_role("alertdialog", name=popup)).wait_for()
        self.check_accessibility(page, where)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), page.evaluate("innerWidth"), where)
        for dialog in page.get_by_role("dialog").all():
            self.assertEqual(dialog.evaluate("box => [...box.querySelectorAll('.dialog, .dialog-body')]"
                                             ".filter(part => part.scrollWidth > part.clientWidth).length"), 0, where)

    def test_every_screen_is_accessible_and_fits(self):
        for size in (PHONE, DESKTOP):
            for theme in ("light", "dark"):
                with self.subTest(width=size["width"], theme=theme):
                    self.visit(self.open("robin", "/admin/sign-in", size=size, theme=theme))
                    self.check(self.open(path="/sign-in", size=size, theme=theme), "sign-in")

    def visit(self, page: Page) -> None:
        self.check(page, "Admin, Sign-in")
        page.get_by_role("button", name="Add provider").click()
        self.check(page, "add a provider", "Add provider")
        self.assertEqual(page.locator(".dialog-body").evaluate("body => body.scrollTop"), 0)
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Edit Work login").click()
        page.get_by_label("Client ID").fill("other")
        expect(page.get_by_label("Your current password")).to_be_visible()
        self.check(page, "change a provider", "Edit Work login")
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Discard changes").click()
        page.get_by_role("button", name="Edit the address of this app").click()
        self.check(page, "the address of the app", "Address of this app")
        page.keyboard.press("Escape")
        page.get_by_role("button", name="Remove Home login").click()
        expect(page.get_by_role("dialog")).to_contain_text("3 people are connected.")
        self.check(page, "remove a provider", "Remove Home login?")

        page.goto("/admin/users")
        for person in ("sam", "casey"):
            page.locator(".person", has_text=person).click()
            expect(page.get_by_role("table", name="Single sign-on")).to_be_visible()
            self.check(page, f"change {person}")
            if person == "sam":
                page.get_by_role("button", name="Disconnect Home login").click()
                self.check(page, "disconnect someone", "Disconnect Home login for Sam?")
                page.keyboard.press("Escape")
            page.keyboard.press("Escape")
            expect(page.get_by_role("dialog")).to_have_count(0)

        page.goto("/settings/account")
        self.check(page, "Settings, Account")
        for button in ("Connect Club login", "Disconnect Home login"):
            page.get_by_role("button", name=button).click()
            self.check(page, button, button)
            page.keyboard.press("Escape")

    def test_buttons_are_large_enough_to_press(self):
        for size, touch, least in ((PHONE, True, 44), (DESKTOP, False, 40)):
            page = self.open("robin", "/admin/sign-in", size=size, touch=touch)
            sizes = []
            for path, buttons in (("/admin/sign-in", ".row-control button"), ("/settings/account", ".connections button")):
                page.goto(path)
                for button in page.locator(buttons).all():
                    button.scroll_into_view_if_needed()
                    sizes.append(button.evaluate(REACH))
            self.assertGreaterEqual(min(sizes), least - 1, (size, sizes))

    def test_the_callback_address_can_be_copied(self):
        page = self.open("robin", "/admin/sign-in")
        page.get_by_role("button", name="Add provider").click()
        page.evaluate("navigator.clipboard.writeText = async text => { window.copied = text; }")
        dialog = page.get_by_role("dialog", name="Add provider")
        button = dialog.get_by_role("button", name="Copy callback address")
        button.click()
        expect(button).to_have_text("Copied")
        self.assertEqual(page.evaluate("copied"), self.site + sso.CALLBACK)
        expect(button).to_have_text("Copy")
        page.evaluate("navigator.clipboard.writeText = () => Promise.reject(); document.execCommand = () => false")
        button.click()
        expect(dialog.get_by_text("Could not copy. Select the address and copy it yourself.")).to_be_visible()

    def test_testing_and_turning_on(self):
        page = self.open("robin", "/admin/sign-in")
        page.get_by_role("button", name="Test Home login").click()
        expect(page.get_by_text("Home login works")).to_be_visible()
        page.get_by_role("button", name="Edit Club login").click()
        dialog = page.get_by_role("dialog", name="Edit Club login")
        for secret, result in (("wrong", "does not accept this client ID and secret"), ("", "It works")):
            dialog.get_by_label("Client secret").fill(secret)
            dialog.get_by_role("button", name="Test").click()
            expect(dialog.locator(".test-result")).to_contain_text(result)
        expect(dialog.locator(".test-result .badge.good")).to_have_text("It works")
        switch, password = dialog.get_by_role("switch", name=re.compile("^On")), dialog.get_by_label("Your current password")
        expect(password).to_be_hidden()
        switch.uncheck()
        dialog.get_by_role("button", name="Save provider").click()
        expect(dialog).to_have_count(0)
        page.get_by_role("button", name="Edit Club login").click()
        before = switch.bounding_box()
        switch.check()
        expect(password).to_be_visible()
        self.assertEqual(switch.bounding_box(), before)
        self.assertGreater(password.bounding_box()["y"], before["y"])
        expect(dialog.get_by_text("Needed to turn a provider on")).to_be_visible()
        password.fill(PASSWORD)
        dialog.get_by_role("button", name="Save provider").click()
        expect(dialog).to_have_count(0)
        self.assertTrue(all(provider.enabled for provider in sso.list_providers()))

    def test_disconnecting_someone_keeps_what_was_typed(self):
        page = self.open("robin", "/admin/users")
        page.locator(".person", has_text="sam").click()
        page.get_by_label("Name", exact=True).fill("Samuel")
        for left, name in ((1, "Home login"), (0, "Work login")):
            page.get_by_role("button", name=f"Disconnect {name}").click()
            page.get_by_role("alertdialog").get_by_role("button", name="Disconnect").click()
            expect(page.get_by_text(f"{name} is disconnected for sam")).to_be_visible()
            expect(page.get_by_role("button", name="Disconnect")).to_have_count(left)
        expect(page.get_by_label("Name", exact=True)).to_have_value("Samuel")
        self.assertEqual(sso.connections(2), [])

    def test_connecting_and_signing_in(self):
        page = self.open("robin", "/settings/account")
        page.get_by_role("button", name="Connect Club login").click()
        page.get_by_label("Current password").fill(PASSWORD)
        page.get_by_role("button", name="Continue").click()
        expect(page.get_by_role("button", name="Disconnect Club login")).to_be_visible()
        other = self.open(path="/sign-in")
        other.get_by_role("button", name="Sign in with Club login").click()
        expect(other.locator("#menu-button")).to_contain_text("robin")
        # Disconnected, the same person is asked for the password of the account
        page.get_by_role("button", name="Disconnect Club login").click()
        page.get_by_label("Current password").fill(PASSWORD)
        page.get_by_role("dialog").get_by_role("button", name="Disconnect").click()
        expect(page.get_by_role("button", name="Connect Club login")).to_be_visible()
        other = self.open(path="/sign-in")
        other.get_by_role("button", name="Sign in with Club login").click()
        expect(other.get_by_role("heading", name="Connect your account")).to_be_visible()
        self.check(other, "connect your account")
        other.get_by_label("Password").fill(PASSWORD)
        other.get_by_role("button", name="Connect").click()
        expect(other.locator("#menu-button")).to_contain_text("robin")

    def test_adding_and_removing(self):
        page = self.open("robin", "/admin/sign-in")
        page.get_by_role("button", name="Add provider").click()
        dialog = page.get_by_role("dialog", name="Add provider")
        for label, value in (("Address", self.last_issuer), ("Client ID", "calendars"), ("Client secret", SECRET),
                             ("Name on the button", "Work login"), ("Your current password", PASSWORD)):
            dialog.get_by_label(label, exact=True).fill(value)
        dialog.get_by_role("button", name="Add provider").click()
        expect(dialog.get_by_text("Another provider has that name.")).to_be_visible()
        dialog.get_by_label("Name on the button").fill("Second login")
        dialog.get_by_role("button", name="Add provider").click()
        page.get_by_role("button", name="Remove Second login").click()
        question = page.get_by_role("dialog", name="Remove Second login?")
        expect(question).to_contain_text("Nobody is connected to it. To pause it, turn it off in Edit.")
        question.get_by_role("button", name="Remove provider").click()
        expect(page.get_by_role("button", name="Remove Second login")).to_have_count(0)


if __name__ == "__main__":
    unittest.main()
