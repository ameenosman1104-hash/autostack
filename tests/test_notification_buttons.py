"""Send buttons are off, with a plain reason, when a message cannot be sent, and the server refuses the same cases on
its own. Nothing real is sent: SMTP and CallMeBot are fakes."""
import pytest
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import get_conn, get_notification_log, save_setting
from tests.test_dashboard_carousel_upload import _login, live, make_admin  # noqa: F401
from tests.test_send_alert_menu import TID, configure, outbox, preview, seed, send  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401


@pytest.fixture
def shop(app, client, auth_headers, outbox):
    configure(); seed()
    return client


def debtor_id(name):
    conn = get_conn(TID)
    row = conn.execute("SELECT id FROM debtors WHERE name=?", (name,)).fetchone(); conn.close()
    return row[0]


# ── The server refuses on its own ──────────────────────────────────────────

def test_no_ready_channel_is_refused_by_the_server(shop, outbox):
    save_setting(TID, "email_password", ""); save_setting(TID, "callmebot_api_key", "")
    p = preview(shop, "low_stock")
    assert not p["can_send"]
    response = send(shop, "low_stock", p["token"])
    assert response.status_code == 400 and "No delivery method is set up" in response.json["error"]
    assert not outbox.emails and not outbox.whatsapp and not get_notification_log(TID)


def test_one_ready_channel_sends_only_that_one(shop, outbox):
    save_setting(TID, "callmebot_api_key", "")
    results = send(shop, "low_stock").json["results"]
    assert [(r["channel"], r["status"]) for r in results] == [("email", "sent"), ("whatsapp", "not_configured")]
    assert len(outbox.emails) == 2 and not outbox.whatsapp


@pytest.mark.parametrize("change, reason", [
    ("UPDATE debtors SET email='' WHERE name='Overdue Owen'", "No email address is saved"),
    (None, "Email password not configured"),
])
def test_a_reminder_without_recipient_or_provider_is_refused(shop, outbox, change, reason):
    if change:
        conn = get_conn(TID); conn.execute(change); conn.commit(); conn.close()
    else:
        save_setting(TID, "email_password", "")
    did = debtor_id("Overdue Owen")
    p = shop.get(f"/debtors/{did}/reminder-preview").json
    assert not p["can_send"] and reason in p["problem"]
    response = shop.post(f"/debtors/{did}/send", json={}).json
    assert response["ok"] is False and reason in response["msg"]
    assert not outbox.emails and not get_notification_log(TID)


def test_open_in_whatsapp_without_a_valid_phone_is_refused(shop):
    did = debtor_id("Recent Rita")                                          # no phone number saved
    assert shop.get(f"/debtors/{did}/reminder-preview").json["whatsapp_link"] is None
    response = shop.post(f"/debtors/{did}/whatsapp-opened")
    assert response.status_code == 400 and "No valid phone number" in response.json["msg"]
    assert not get_notification_log(TID)


# ── In Chrome: the buttons say why they are off ────────────────────────────

@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 800}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_disabled_buttons_explain_why(live, outbox, viewport):
    configure(); seed()
    save_setting(TID, "callmebot_api_key", "")                                # WhatsApp not ready, email ready
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, viewport)
        page.goto(live["base"] + "/")
        modal = page.locator("#alertModal")
        page.click("#alertBtn"); page.locator("#alertMenu .dropdown-item", has_text="Low stock alert").click()
        expect(modal.locator(".alert-readiness")).to_contain_text("Only Email will be sent.")
        expect(modal.locator(".alert-readiness")).to_contain_text("CallMeBot API key")
        expect(modal.locator(".alert-confirm")).to_be_enabled()
        modal.locator(".modal-footer [data-bs-dismiss]").click(); expect(modal).to_be_hidden()
        save_setting(TID, "email_password", "")                               # now nothing is ready
        page.click("#alertBtn"); page.locator("#alertMenu .dropdown-item", has_text="Low stock alert").click()
        expect(modal.locator(".alert-readiness")).to_contain_text("Confirm & Send is off because no delivery method is ready")
        expect(modal.locator(".alert-confirm")).to_be_disabled()
        modal.locator(".modal-footer [data-bs-dismiss]").click(); expect(modal).to_be_hidden()

        page.goto(live["base"] + "/debtors/")
        rm = page.locator("#reminderModal")
        page.locator(f'table button[onclick="sendReminder({debtor_id("Recent Rita")})"]').click()
        expect(rm.locator(".rm-reasons")).to_contain_text("Send reminder is off: Email password not configured")
        expect(rm.locator(".rm-reasons")).to_contain_text("Open in WhatsApp is off: No valid phone number")
        expect(rm.locator(".rm-send")).to_be_disabled()
        wa = rm.locator(".rm-whatsapp")
        expect(wa).to_have_attribute("aria-disabled", "true")
        assert wa.get_attribute("href") is None
        wa.click(force=True)
        assert len(page.context.pages) == 1                                  # nothing opened
        rm.locator(".modal-footer [data-bs-dismiss]").click(); expect(rm).to_be_hidden()

        save_setting(TID, "email_password", "app-password")
        page.locator(f'table button[onclick="sendReminder({debtor_id("Overdue Owen")})"]').click()
        expect(rm.locator(".rm-send")).to_be_enabled()
        expect(rm.locator(".rm-whatsapp")).not_to_have_attribute("aria-disabled", "true")
        expect(rm.locator(".rm-reasons")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
        assert not outbox.emails and not outbox.whatsapp
        assert not errors, errors
        browser.close()
