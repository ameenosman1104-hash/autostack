"""Notifications phase 1: editable alert wording that always keeps the figures, one shared sender (Gmail or SMTP)
with clear accepted / failed / not-sure results, safe test messages, debtor reminder previews with once-a-day
protection and "Open in WhatsApp", a clearer Notification Log, shop-time dates and the retired old alert button.
Nothing real is sent: SMTP, Gmail and CallMeBot are replaced by fakes."""
import smtplib
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest
from playwright.sync_api import expect, sync_playwright

from app.services import alert_templates, delivery, shop_time
from app.tenant_db import (add_payment, get_conn, get_debtor, get_notification_log, get_setting, save_setting,
                           waive_debt)
from tests.test_dashboard_carousel_upload import _login, add_other_shop, live, make_admin  # noqa: F401
from tests.test_send_alert_menu import OTHER, TID, configure, outbox, preview, seed, send  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401


@pytest.fixture
def shop(app, client, auth_headers, outbox):
    configure(); seed()
    return client


def debtor_id(name, tid=TID):
    conn = get_conn(tid)
    row = conn.execute("SELECT id FROM debtors WHERE name=?", (name,)).fetchone(); conn.close()
    return row[0]


def body(message):
    part = message.get_payload()[0] if message.is_multipart() else message
    return part.get_payload(decode=True).decode()


def log_rows(kind_contains=""):
    return [r for r in get_notification_log(TID) if kind_contains in r["notification_type"]]


# ── Alert wording ───────────────────────────────────────────────────────────

def test_saved_wording_is_used_and_all_alerts_combine_it(shop):
    response = shop.post("/settings/", data={
        "default_reminder_days": "28",
        "alert_template_debtors": "Money owed to {business}: {total} by {count} people\n{list}",
        "alert_template_low_stock": "Please reorder:\n{list}"})
    assert response.status_code == 302
    message = preview(shop, "debtors")["message"]
    assert "Money owed to Test Tyres: R 1,900.00 by 2 people" in message and "Overdue Owen - R 1,500.00" in message
    combined = preview(shop, "all")["message"]
    assert "Please reorder:" in combined and "Money owed to Test Tyres" in combined and "OUT OF STOCK:" in combined


@pytest.mark.parametrize("field, text, words", [
    ("alert_template_overdue", "Overdue: {list}", "must include {total}"),
    ("alert_template_daily_sales", "Sales today {total}", "must include {count} and {list}"),
    ("alert_template_purchase_order", "x" * 1001 + "{list}{total}", "too long"),
])
def test_wording_without_the_figures_is_refused_and_nothing_is_saved(shop, field, text, words):
    page = shop.post("/settings/", data={"default_reminder_days": "28", "business_name": "Renamed", field: text},
                     follow_redirects=True).get_data(as_text=True)
    assert words in page and "Nothing was saved" in page
    assert get_setting(TID, field, "") == "" and get_setting(TID, "business_name") == "Test Tyres"


def test_old_low_stock_message_is_kept_and_used(shop):
    save_setting(TID, "notification_message", "Stock running low at the shop: {product_list}")
    assert "Stock running low at the shop:" in preview(shop, "low_stock")["message"]
    page = shop.get("/settings/").get_data(as_text=True)
    assert "Stock running low at the shop: {list}" in page and 'name="notification_message"' not in page
    shop.post("/settings/", data={"default_reminder_days": "28", "business_name": "Test Tyres"})
    assert get_setting(TID, "notification_message") == "Stock running low at the shop: {product_list}"


def test_a_saved_template_missing_figures_still_sends_them(shop):
    save_setting(TID, "alert_template_overdue", "Some customers are late.")       # saved before the check existed
    message = preview(shop, "overdue")["message"]
    assert "Some customers are late." in message and "Overdue Owen - R 1,500.00" in message
    assert "Total: R 1,500.00" in message


def test_names_that_look_like_placeholders_are_not_replaced(app, auth_headers):
    save_setting(TID, "business_name", "Shop")
    text = alert_templates.render(TID, "debtors", {"list": ["  - Mr {total} - R 5.00"], "total": "R 5.00", "count": 1})
    assert "Mr {total}" in text


# ── One sender, clear results ───────────────────────────────────────────────

def test_a_broken_connection_is_not_sure_and_is_not_sent_again(shop, outbox, monkeypatch):
    calls = []

    def drop(self, sender, to, raw):
        calls.append(to)
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    save_setting(TID, "notification_method", "email")
    monkeypatch.setattr(smtplib.SMTP, "sendmail", drop)                       # smtplib.SMTP is the fake here
    token = preview(shop, "debtors")["token"]
    first = send(shop, "debtors", token).json["results"][0]
    assert first["status"] == "uncertain" and not first["ok"] and "Check before sending again" in first["message"]
    again = send(shop, "debtors", token).json["results"][0]
    assert again["status"] == "already_uncertain" and len(calls) == 1
    row = log_rows("Outstanding debtors")[0]
    assert row["outcome"] == "uncertain" and "connection lost" in row["detail"]


def test_whatsapp_timeout_is_not_sure_and_is_not_sent_again(shop, outbox):
    import requests
    save_setting(TID, "notification_method", "callmebot")
    outbox.whatsapp_error = requests.exceptions.ReadTimeout("slow")
    token = preview(shop, "low_stock")["token"]
    assert send(shop, "low_stock", token).json["results"][0]["status"] == "uncertain"
    outbox.whatsapp_error = None
    assert send(shop, "low_stock", token).json["results"][0]["status"] == "already_uncertain"
    assert not outbox.whatsapp


@pytest.fixture
def gmail(shop, monkeypatch):
    conn = get_conn(TID)
    conn.execute("INSERT INTO gmail_oauth_tokens (authorized_email, access_token) VALUES ('shop@gmail.test', 'x')")
    conn.commit(); conn.close()
    sent = {"raw": [], "error": None}
    monkeypatch.setattr(delivery, "_gmail_credentials", lambda tid: (object(), None))

    def fake_raw(creds, raw):
        if sent["error"]:
            raise sent["error"]
        sent["raw"].append(raw)
    monkeypatch.setattr(delivery, "gmail_send_raw", fake_raw)
    return sent


def test_business_alerts_use_connected_gmail_instead_of_smtp(shop, gmail, outbox):
    save_setting(TID, "email_password", "")                                   # SMTP not needed with Gmail
    p = preview(shop, "low_stock")
    email = next(c for c in p["channels"] if c["channel"] == "email")
    assert email["ready"] and email["provider"] == "Gmail (shop@gmail.test)"
    result = send(shop, "low_stock", p["token"]).json["results"][0]
    assert result["status"] == "sent" and "Accepted by Gmail" in result["message"]
    assert len(gmail["raw"]) == 2 and not outbox.emails
    assert log_rows("Low stock alert (Email)")[0]["provider"] == "Gmail (shop@gmail.test)"


class GmailHttpError(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.resp = type("Resp", (), {"status": status})()


@pytest.mark.parametrize("status, outcome", [(403, "failed"), (503, "uncertain")])
def test_gmail_refusals_fail_and_server_errors_are_not_sure(shop, gmail, status, outcome):
    gmail["error"] = GmailHttpError(status)
    result = send(shop, "out_of_stock").json["results"][0]
    assert result["status"] == outcome


def test_debtor_reminders_use_connected_gmail_too(shop, gmail):
    did = debtor_id("Overdue Owen")
    assert shop.post(f"/debtors/{did}/send").json["ok"]
    assert len(gmail["raw"]) == 1


# ── Test messages ──────────────────────────────────────────────────────────

def test_test_messages_go_only_to_the_shops_own_details_once_a_minute(shop, outbox):
    response = shop.post("/settings/test-message", json={"channel": "email"})
    assert response.json["ok"] and response.json["status"] == "accepted"
    assert sorted(to for to, _ in outbox.emails) == ["manager@shop.test", "owner@shop.test"]
    assert "test message from AutoStack" in body(outbox.emails[0][1])
    again = shop.post("/settings/test-message", json={"channel": "email"})
    assert again.status_code == 400 and "Wait a minute" in again.json["msg"] and len(outbox.emails) == 2
    whatsapp = shop.post("/settings/test-message", json={"channel": "whatsapp"})
    assert whatsapp.json["ok"] and outbox.whatsapp[0][1]["phone"] == "27612345678"
    rows = log_rows("Test message")
    assert {r["source"] for r in rows} == {"test"} and {r["channel"] for r in rows} == {"email", "whatsapp"}


def test_a_test_message_that_cannot_be_sent_explains_why(shop, outbox):
    save_setting(TID, "callmebot_api_key", "")
    response = shop.post("/settings/test-message", json={"channel": "whatsapp"})
    assert response.status_code == 400 and "CallMeBot API key" in response.json["msg"] and not outbox.whatsapp
    assert shop.post("/settings/test-message", json={"channel": "sms"}).status_code == 400


# ── Debtor reminders ────────────────────────────────────────────────────────

def test_preview_shows_what_is_still_owed_after_payments_and_discounts(shop):
    did = debtor_id("Overdue Owen")
    add_payment(TID, did, 200)
    waive_debt(TID, did, 300, "discount", "Loyal customer", "owner", "waiver-key-1")
    p = shop.get(f"/debtors/{did}/reminder-preview").json
    assert p["amount"] == "R 1,000.00" and "R 1,000.00" in p["message"] and p["recipient"] == "owen@customer.test"
    assert p["channel"] == "email" and p["can_send"] and p["token"]
    assert p["whatsapp_link"].startswith("https://wa.me/27821112222?text=") and "R 1,000.00" in unquote(p["whatsapp_link"])
    assert "OUTSTANDING DEBTORS" not in p["message"] and "Recent Rita" not in p["message"]


def test_a_reminder_is_sent_once_per_day_and_logged(shop, outbox):
    did = debtor_id("Overdue Owen")
    token = shop.get(f"/debtors/{did}/reminder-preview").json["token"]
    first = shop.post(f"/debtors/{did}/send", json={"token": token}).json
    assert first["ok"] and first["status"] == "accepted" and "Delivery is not confirmed" in first["msg"]
    second = shop.post(f"/debtors/{did}/send", json={"token": token}).json
    assert not second["ok"] and second["status"] == "already_sent" and "already sent" in second["msg"]
    assert [to for to, _ in outbox.emails] == ["owen@customer.test"]
    assert shop.get(f"/debtors/{did}/reminder-preview").json["today"] == "already_sent"
    assert get_debtor(TID, did)["last_reminded"] == shop_time.business_date_for()
    row = log_rows("Payment reminder")[0]
    assert (row["recipient"], row["channel"], row["outcome"], row["source"]) == \
        ("owen@customer.test", "email", "accepted", "manual")


def test_a_changed_reminder_is_shown_again_instead_of_sent(shop, outbox):
    did = debtor_id("Overdue Owen")
    token = shop.get(f"/debtors/{did}/reminder-preview").json["token"]
    add_payment(TID, did, 500)
    response = shop.post(f"/debtors/{did}/send", json={"token": token})
    assert response.status_code == 409 and "R 1,000.00" in response.json["preview"]["message"] and not outbox.emails


def test_a_not_sure_reminder_needs_confirmation_before_sending_again(shop, outbox, monkeypatch):
    did = debtor_id("Overdue Owen")
    calls = []
    real = delivery.smtp_send

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            return delivery.outcome(delivery.UNCERTAIN, "Not sure if it reached owen@customer.test.")
        return real(*args, **kwargs)
    monkeypatch.setattr(delivery, "smtp_send", flaky)
    assert shop.post(f"/debtors/{did}/send", json={}).json["status"] == "uncertain"
    blocked = shop.post(f"/debtors/{did}/send", json={}).json
    assert blocked["status"] == "already_uncertain" and len(calls) == 1
    assert shop.post(f"/debtors/{did}/send", json={"confirm_resend": "yes"}).json["status"] == "already_uncertain"
    assert shop.post(f"/debtors/{did}/send", json={"confirm_resend": True}).json["ok"] and len(calls) == 2


@pytest.mark.parametrize("close", ["paid", "cancelled", "written_off"])
def test_closed_debts_get_no_reminder(shop, outbox, close):
    did = debtor_id("Overdue Owen")
    if close == "paid":
        add_payment(TID, did, 1500)
    elif close == "cancelled":
        from app.tenant_db import cancel_debtor
        cancel_debtor(TID, did, "Entered twice", "owner")
    else:
        waive_debt(TID, did, 1500, "bad_debt", "Customer left town", "owner", "waiver-key-2")
    p = shop.get(f"/debtors/{did}/reminder-preview").json
    assert p["refusal"] and not p["can_send"] and not p["whatsapp_link"]
    response = shop.post(f"/debtors/{did}/send", json={}).json
    assert response["ok"] is False and "no reminder is sent" in response["msg"]
    assert shop.post(f"/debtors/{did}/whatsapp-opened").status_code == 400
    assert not outbox.emails and not log_rows("Payment reminder")


def test_open_in_whatsapp_is_logged_as_opened_not_sent(shop, outbox):
    did = debtor_id("Overdue Owen")
    response = shop.post(f"/debtors/{did}/whatsapp-opened").json
    assert response["ok"] and "not sent" in response["msg"]
    row = log_rows("Payment reminder")[0]
    assert (row["outcome"], row["channel"], row["recipient"]) == ("opened", "whatsapp_link", "+27821112222")
    assert get_debtor(TID, did)["last_reminded"] in (None, "") and not outbox.whatsapp and not outbox.emails


def test_another_shops_debtor_cannot_be_previewed_or_sent(shop, outbox):
    add_other_shop(); configure(tid=OTHER); seed(OTHER, prefix="Z-")
    conn = get_conn(OTHER)
    conn.execute("INSERT INTO debtors (name, email, amount_owed, date_of_purchase) VALUES ('Z-Extra', 'z@x.test', 50, "
                 "'2026-01-01')")
    other_id = conn.execute("SELECT MAX(id) FROM debtors").fetchone()[0]; conn.commit(); conn.close()
    assert shop.get(f"/debtors/{other_id}/reminder-preview").status_code == 404
    assert shop.post(f"/debtors/{other_id}/send", json={}).status_code == 404
    assert shop.post(f"/debtors/{other_id}/whatsapp-opened").status_code == 404
    assert not outbox.emails


# ── Notification Log, shop time and the old button ─────────────────────────

def test_the_log_shows_recipient_channel_source_status_and_reason(shop, outbox):
    from smtplib import SMTPAuthenticationError
    outbox.smtp_error = SMTPAuthenticationError(535, b"bad")
    send(shop, "overdue")
    conn = get_conn(TID)
    conn.execute("INSERT INTO notification_log (notification_type, recipient, message, status, created_at) VALUES "
                 "('inventory_alert', '', '3 items', 'FAILED: Sender email not configured', '2026-12-16 22:30:00')")
    conn.execute("INSERT INTO notification_log (notification_type, recipient, message, status) VALUES "
                 "('debtor_import', 'added=1', 'Import', 'success')")
    conn.commit(); conn.close()
    page = shop.get("/notifications/").get_data(as_text=True)
    row = page.split("Overdue payments alert (Email)")[1].split("</tr>")[0]
    assert "owner@shop.test, manager@shop.test" in row and "Email" in row and "Manual" in row
    assert "Failed" in row and "Gmail auth failed" in row                    # the reason is on the page, not hidden
    assert "Accepted" in page.split("Overdue payments alert (WhatsApp)")[1].split("</tr>")[0]
    old = page.split("Low stock alert (old button)")[0].rsplit("<tr", 1)[1] + page.split("Low stock alert (old button)")[1].split("</tr>")[0]
    assert "Not recorded" in old and "Sender email not configured" in old and "17 Dec 2026, 00:30" in old
    assert "added=1" not in page                                             # import history is shown elsewhere
    assert "do not tell AutoStack" in page


def test_the_old_alert_button_is_retired_and_sends_nothing(shop, outbox):
    response = shop.post("/notifications/send-alert")
    assert response.status_code == 410 and "Use Send Alert" in response.json["msg"]
    assert not outbox.emails and not outbox.whatsapp and not get_notification_log(TID)


def test_daily_sales_and_overdue_use_the_shops_date(shop, monkeypatch):
    late = datetime(2026, 12, 17, 23, 30, tzinfo=timezone.utc)                # 01:30 on 18 December in Johannesburg
    monkeypatch.setattr(shop_time, "utc_now", lambda: late)
    conn = get_conn(TID)
    conn.execute("DELETE FROM invoices")
    conn.execute("""INSERT INTO invoices (invoice_number, idempotency_key, sale_date, business_date, status, total,
                    payment_method) VALUES ('A', 'a', '2026-12-17 23:20:00', '2026-12-18', 'completed', 250, 'cash'),
                    ('B', 'b', '2026-12-17 20:00:00', '2026-12-17', 'completed', 900, 'cash')""")
    conn.commit(); conn.close()
    message = preview(shop, "daily_sales")["message"]
    assert "Date: 18 Dec 2026" in message and "Completed sales: 1" in message and "Total: R 250.00" in message
    assert "Generated: 18 Dec 2026, 01:30 AM" in message
    from app.tenant_db import next_reminder, update_debtor
    did = debtor_id("Recent Rita")
    update_debtor(TID, did, reminder_mode="manual", next_reminder_date="2026-12-17")
    assert next_reminder(get_debtor(TID, did), TID)[1] == "overdue"            # it is already the 18th in the shop


# ── In Chrome, desktop and phone ───────────────────────────────────────────

@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 800}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_settings_reminder_preview_and_log_in_a_browser(live, outbox, viewport):
    configure(); seed()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, viewport)
        page.goto(live["base"] + "/settings/")
        expect(page.locator("#businessNotifications")).to_be_visible()
        expect(page.locator("#paymentReminders")).to_be_visible()
        expect(page.locator(".alert-template")).to_have_count(6)
        page.locator('.test-row[data-test-channel="email"] .test-send').click()
        expect(page.locator('.test-row[data-test-channel="email"] .test-result')).to_contain_text("Sent.")
        assert len(outbox.emails) == 2
        box = page.locator("#tpl-overdue")
        box.fill("Late payers")
        page.locator('.alert-template[data-kind="overdue"] .tpl-reset').click()
        assert box.input_value() == alert_templates.TEMPLATES["overdue"]["default"]
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1

        did = debtor_id("Overdue Owen")
        page.goto(live["base"] + "/debtors/")
        page.locator(f'table button[onclick="sendReminder({did})"]').click()
        modal = page.locator("#reminderModal")
        expect(modal.locator(".rm-to")).to_have_text("owen@customer.test")
        expect(modal.locator(".rm-message")).to_contain_text("R 1,500.00")
        expect(modal.locator(".rm-whatsapp")).to_be_visible()
        assert modal.locator(".rm-whatsapp").get_attribute("href").startswith("https://wa.me/27821112222")
        assert len(outbox.emails) == 2                                         # nothing sent by the preview
        modal.locator(".rm-send").dblclick()
        expect(modal.locator(".rm-outcome")).to_contain_text("Sent.")
        expect(modal.locator(".rm-send")).to_be_disabled()
        assert [to for to, _ in outbox.emails].count("owen@customer.test") == 1
        send_box = modal.locator(".rm-send").bounding_box()
        assert send_box["y"] + send_box["height"] <= viewport["height"]

        outbox.smtp_error = smtplib.SMTPAuthenticationError(535, b"bad")
        page.goto(live["base"] + "/settings/")
        page.locator('.test-row[data-test-channel="whatsapp"] .test-send').click()
        expect(page.locator('.test-row[data-test-channel="whatsapp"] .test-result')).to_contain_text("Sent.")
        page.goto(live["base"] + "/notifications/")
        expect(page.locator("#notificationLog")).to_contain_text("Payment reminder — Overdue Owen")
        expect(page.locator("#notificationLog")).to_contain_text("Test message (WhatsApp)")
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
        assert not errors, errors
        browser.close()


# ── Final checks before release ─────────────────────────────────────────────

def test_a_shop_that_is_not_admin_cannot_switch_to_another_shop(shop, outbox):
    add_other_shop(); configure(tid=OTHER, recipients="other@othershop.test"); seed(OTHER, prefix="Z-")
    with shop.session_transaction() as session:
        session["impersonate_id"] = OTHER                                # ignored: this shop is not an admin
    p = preview(shop, "all")
    assert "Z-" not in p["message"] and "other@othershop.test" not in str(p["channels"])
    send(shop, "all", p["token"])
    assert "other@othershop.test" not in [to for to, _ in outbox.emails]
    assert all("Z-" not in m.get_payload()[0].get_payload(decode=True).decode() for _, m in outbox.emails)


def whatsapp_customer():
    conn = get_conn(TID)
    conn.execute("UPDATE debtors SET notify_method='whatsapp' WHERE name='Overdue Owen'")
    conn.commit(); conn.close()
    return debtor_id("Overdue Owen")


def test_whatsapp_customers_are_never_sent_reminders_automatically(shop, outbox):
    did = whatsapp_customer()
    p = shop.get(f"/debtors/{did}/reminder-preview").json
    assert p["channel"] == "whatsapp" and not p["can_send"] and "Open in WhatsApp" in p["problem"]
    assert p["whatsapp_link"].startswith("https://wa.me/27821112222")
    response = shop.post(f"/debtors/{did}/send", json={}).json
    assert response["ok"] is False and "Open in WhatsApp" in response["msg"]
    from app.services.debt_notifier import send_reminder
    ok, msg = send_reminder(TID, get_debtor(TID, did))                       # the older sending path refuses too
    assert ok is False and "Open in WhatsApp" in msg
    assert not outbox.whatsapp and not outbox.emails
    assert get_debtor(TID, did)["notify_method"] == "whatsapp"               # the customer's preference is kept
    assert shop.post(f"/debtors/{did}/whatsapp-opened").json["ok"]


def run_automatic(today):
    """The automatic reminder path for every eligible debt (the old batch route was retired; this is its replacement)."""
    from app.services import auto_notifications as auto, debtor_reminders
    results = []
    for _, debtor in auto.eligible_groups(TID, today):
        results.append(debtor_reminders.send_automatic(TID, debtor["id"]))
    return results


def test_automatic_reminders_use_the_same_safeguards(shop, outbox, monkeypatch):
    from datetime import date
    from app.services import consent, debtor_reminders
    conn = get_conn(TID)
    rows = [("Cancelled Carl", "carl@customer.test", "", "email"), ("Waived Wendy", "wendy@customer.test", "", "email"),
            ("No Email Nick", "", "", "email"), ("Whatsapp Wanda", "", "+27 83 555 0000", "whatsapp")]
    for name, mail, phone, method in rows:
        conn.execute("""INSERT INTO debtors (name, email, phone, amount_owed, date_of_purchase, notify_method)
                        VALUES (?,?,?,?,?,?)""", (name, mail, phone, 400, "2026-01-05", method))
    conn.commit(); conn.close()
    from app.tenant_db import cancel_debtor
    cancel_debtor(TID, debtor_id("Cancelled Carl"), "Entered twice", "owner")
    waive_debt(TID, debtor_id("Waived Wendy"), 400, "bad_debt", "Customer left town", "owner", "waiver-key-3")
    for name in ("Overdue Owen", "Cancelled Carl", "Waived Wendy"):        # even with agreement on record
        debtor = get_debtor(TID, debtor_id(name))
        consent.record(TID, debtor, "email", "given", debtor["email"], "owner")
    from app.services.debtor_reminders import _shop_today
    today = date.fromisoformat(_shop_today(TID))
    first = run_automatic(today)
    assert [to for to, _ in outbox.emails] == ["owen@customer.test"]          # only the open, due, emailable debt
    assert [r["status"] for r in first] == ["accepted"] and not outbox.whatsapp
    again = run_automatic(today)                                             # same day: nothing sent twice
    assert again == [] and len(outbox.emails) == 1
    manual = shop.post(f"/debtors/{debtor_id('Overdue Owen')}/send", json={"bulk": True}).json
    assert manual["status"] == "already_sent" and len(outbox.emails) == 1    # manual sending is guarded too
    rows = log_rows("Payment reminder")
    assert [(r["recipient"], r["source"], r["outcome"]) for r in rows] == [("owen@customer.test", "automatic", "accepted")]


def test_log_migration_keeps_every_record_and_can_run_again(app, auth_headers):
    import sqlite3
    from app.db_migrations import migrate_tenant_db
    from app.tenant_db import _db_path, log_notification
    conn = get_conn(TID); conn.close()
    path = _db_path(TID)
    raw = sqlite3.connect(path)                                              # make it look like a live database today
    raw.executescript("""
        CREATE TABLE old_log (id INTEGER PRIMARY KEY AUTOINCREMENT, notification_type TEXT, recipient TEXT,
                              message TEXT, status TEXT, created_at TEXT DEFAULT (datetime('now')));
        DROP TABLE notification_log;
        ALTER TABLE old_log RENAME TO notification_log;
        INSERT INTO notification_log (notification_type, recipient, message, status, created_at) VALUES
          ('inventory_alert', '', '3 items', 'FAILED: Sender email not configured', '2026-11-01 08:00:00'),
          ('Low stock alert (Email)', 'owner@shop.test', 'Low stock', 'SUCCESS', '2026-11-02 08:00:00'),
          ('debtor_import', 'added=1', 'Import', 'success', '2026-11-03 08:00:00');""")
    raw.commit()
    before = raw.execute("SELECT * FROM notification_log ORDER BY id").fetchall()
    raw.close()
    assert migrate_tenant_db(TID, path) is not None                          # upgraded, with a backup first
    assert migrate_tenant_db(TID, path) is None                              # already done: nothing changes
    raw = sqlite3.connect(path)
    columns = [r[1] for r in raw.execute("PRAGMA table_info(notification_log)")]
    after = raw.execute("SELECT id, notification_type, recipient, message, status, created_at FROM notification_log "
                        "ORDER BY id").fetchall()
    new_values = raw.execute("SELECT channel, source, outcome, detail, provider FROM notification_log").fetchall()
    raw.close()
    assert after == before                                                   # every old record exactly as it was
    assert set(new_values) == {(None, None, None, None, None)}
    assert columns == ["id", "notification_type", "recipient", "message", "status", "created_at",
                       "channel", "source", "outcome", "detail", "provider"]
    log_notification(TID, "Test message (Email)", "owner@shop.test", "x", "SUCCESS", channel="email",
                     source="test", outcome="accepted")
    assert len(get_notification_log(TID)) == 3                               # 2 old notifications + the new one
