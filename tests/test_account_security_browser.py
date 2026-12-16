"""In Chrome on a phone-sized screen: open Account & Security from Settings and change the password."""
from playwright.sync_api import expect, sync_playwright

from tests.test_dashboard_carousel_upload import PASSWORD, _login, live  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

NEW = "brave kettle orbit lantern"


def test_change_password_on_a_phone(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 390, "height": 844})
        page.goto(f"{live['base']}/settings/")
        page.locator("#accountSecurityCard a").click()
        expect(page.locator("#changePasswordForm")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")   # no sideways scroll
        page.fill("#currentPassword", PASSWORD)
        page.fill("#newPassword", NEW)
        page.fill("#confirmPassword", NEW)
        page.locator("#changePasswordForm button[type=submit]").click()
        expect(page.locator("body")).to_contain_text("Password changed")
        assert not errors, errors

        page.context.clear_cookies()
        page.goto(f"{live['base']}/login")
        page.fill('input[name="username"]', "testuser"); page.fill('input[name="password"]', NEW)
        page.click('button[type="submit"]'); page.wait_for_load_state()
        assert "/login" not in page.url
        browser.close()
