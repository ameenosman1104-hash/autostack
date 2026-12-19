"""Send Alert menu: seven alert types, a preview of exactly what goes to whom and how, explicit confirmation, one
send per channel even under double clicks or concurrent requests, retries that resend only failed channels, and
financial reports only to the business's own recipients. No real email or WhatsApp is ever sent: SMTP and the
CallMeBot request are replaced by fakes."""
import email
import threading
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import get_conn, get_notification_log, get_setting, save_setting
from tests.test_dashboard_carousel_upload import _login, add_other_shop, live, make_admin  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

TID, OTHER = 10, 20
API_KEY = "7654321"
TODAY = date.today()


# ── Fakes: nothing leaves the machine ───────────────────────────────────────

class Outbox:
    def __init__(self):
        self.emails, self.whatsapp = [], []
        self.smtp_error = None
        self.whatsapp_reply = (200, "Message queued. You will receive it in a few seconds.")
        self.whatsapp_error = None
        self.lock = threading.Lock()


@pytest.fixture
def outbox(monkeypatch):
    box = Outbox()

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            if box.smtp_error:
                raise box.smtp_error

        def starttls(self, *args, **kwargs): pass
        def ehlo(self, *args, **kwargs): pass
        def login(self, user, password): pass
        def quit(self): pass

        def sendmail(self, sender, to, raw):
            with box.lock:
                box.emails.append((to, email.message_from_string(raw)))

    class Reply:
        def __init__(self, status, text):
            self.status_code, self.text = status, text

    def fake_get(url, params=None, timeout=None):
        if box.whatsapp_error:
            raise box.whatsapp_error
        with box.lock:
            box.whatsapp.append((url, dict(params or {})))
        return Reply(*box.whatsapp_reply)

    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr("requests.get", fake_get)
    return box


def configure(method="both", recipients="owner@shop.test, manager@shop.test", phone="+27 61 234 5678", key=API_KEY,
              tid=TID):
    for k, v in {"notification_method": method, "email_sender": "alerts@shop.test", "email_password": "app-password",
                 "email_recipients": recipients, "whatsapp_number": phone, "callmebot_api_key": key,
                 "business_name": "Test Tyres"}.items():
        save_setting(tid, k, v)


def seed(tid=TID, prefix=""):
    conn = get_conn(tid)
    products = [("LOW1", "Dunlop 195/65R15", "Tyres", 2, 5, 800), ("OUT1", "Bridgestone 205/55R16", "Tyres", 0, 4, 950),
                ("SRV1", "Wheel Alignment", "Services", 0, 1, 0), ("SRV2", "Balancing", "service", 0, 2, 0),
                ("OK1", "Valve caps", "Accessories", 50, 5, 3)]
    for code, name, cat, stock, reorder, cost in products:
        conn.execute("""INSERT INTO products (code, name, category, current_stock, reorder_level, previous_cost_price,
                        last_cost_price) VALUES (?,?,?,?,?,?,?)""", (prefix + code, prefix + name, cat, stock, reorder, cost, cost))
    debtors = [(prefix + "Overdue Owen", "owen@customer.test", "+27 82 111 2222", 1500, 0, (TODAY - timedelta(days=60)).isoformat(), 0),
               (prefix + "Recent Rita", "rita@customer.test", "", 500, 100, TODAY.isoformat(), 0),
               (prefix + "Paid Paul", "paul@customer.test", "", 900, 900, (TODAY - timedelta(days=90)).isoformat(), 1)]
    for name, mail, phone, owed, paid, bought, is_paid in debtors:
        conn.execute("""INSERT INTO debtors (name, email, phone, amount_owed, total_paid_to_date, date_of_purchase, is_paid)
                        VALUES (?,?,?,?,?,?,?)""", (name, mail, phone, owed, paid, bought, is_paid))
    sales = [("cash", 300, TODAY, "completed"), ("card", 700, TODAY, "completed"),
             ("cash", 5000, TODAY - timedelta(days=1), "completed"), ("cash", 999, TODAY, "voided")]
    for n, (method, total, day, status) in enumerate(sales):
        conn.execute("""INSERT INTO invoices (invoice_number, idempotency_key, sale_date, status, total, payment_method)
                        VALUES (?,?,?,?,?,?)""", (f"{prefix}INV{n}", f"{prefix}k{n}", f"{day.isoformat()} 10:00:00", status, total, method))
    conn.commit(); conn.close()


def preview(client, kind):
    response = client.get(f"/notifications/alerts/preview?type={kind}")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def send(client, kind, token=None):
    token = token or preview(client, kind)["token"]
    return client.post("/notifications/alerts/send", json={"type": kind, "token": token})


@pytest.fixture
def shop(app, client, auth_headers, outbox):
    configure(); seed()
    return client


# ── Content: only the selected alert ───────────────────────────────────────

STOCK_WORDS = ["Dunlop", "Bridgestone"]
FINANCE_WORDS = ["Overdue Owen", "Recent Rita", "SALES", "R 1,000.00"]


@pytest.mark.parametrize("kind, present, absent", [
    ("low_stock", ["LOW STOCK", "Dunlop 195/65R15 [LOW1] - Stock: 2, Min: 5"], ["Bridgestone", "PURCHASE ORDER"] + FINANCE_WORDS),
    ("out_of_stock", ["OUT OF STOCK", "Bridgestone 205/55R16 [OUT1] - Stock: 0"], ["Dunlop", "LOW STOCK"] + FINANCE_WORDS),
    ("purchase_order", ["SUGGESTED PURCHASE ORDER", "Dunlop 195/65R15 [LOW1] - Order 8, est. R 6,400.00",
                        "Bridgestone 205/55R16 [OUT1] - Order 8, est. R 7,600.00", "Estimated total: R 14,000.00"],
     ["Overdue Owen", "SALES"]),
    ("debtors", ["OUTSTANDING DEBTORS", "2 debtor(s) owe R 1,900.00", "Overdue Owen - R 1,500.00", "Recent Rita - R 400.00"],
     STOCK_WORDS + ["Paid Paul", "SALES"]),
    ("overdue", ["OVERDUE PAYMENTS", "1 overdue payment(s) totalling R 1,500.00", "Overdue Owen - R 1,500.00"],
     STOCK_WORDS + ["Recent Rita", "Paid Paul", "SALES"]),
    ("daily_sales", ["DAILY SALES SUMMARY", "Completed sales: 2", "Total: R 1,000.00", "card: 1 sale(s), R 700.00",
                     "cash: 1 sale(s), R 300.00"], STOCK_WORDS + ["Overdue Owen", "5,000", "999"]),
    ("all", ["LOW STOCK", "OUT OF STOCK", "SUGGESTED PURCHASE ORDER", "OUTSTANDING DEBTORS", "OVERDUE PAYMENTS",
             "DAILY SALES SUMMARY"], ["Paid Paul"]),
])
def test_each_alert_contains_only_its_own_information(shop, kind, present, absent):
    p = preview(shop, kind)
    assert p["can_send"] and not p["empty"]
    for text in present:
        assert text in p["message"], (text, p["message"])
    for text in absent + ["Wheel Alignment", "Balancing"]:          # services hold no stock
        assert text not in p["message"], (text, p["message"])
    assert p["message"].splitlines()[0] == p["label"].upper() + " - Test Tyres"


def test_preview_shows_real_recipients_method_and_attachment(shop):
    p = preview(shop, "low_stock")
    assert p["label"] == "Low stock alert" and p["method"] == "both"
    assert [(c["channel"], c["recipients"], c["ready"]) for c in p["channels"]] == [
        ("email", ["owner@shop.test", "manager@shop.test"], True), ("whatsapp", ["+27612345678"], True)]
    assert p["attachment"] == "PDF list of 1 stock item(s), attached to the email"
    assert preview(shop, "debtors")["attachment"] is None and preview(shop, "daily_sales")["attachment"] is None
    assert API_KEY not in str(p)


def test_nothing_to_report_sends_nothing(app, client, auth_headers, outbox):
    configure()
    for kind in ["low_stock", "out_of_stock", "debtors", "overdue", "purchase_order", "all"]:
        p = preview(client, kind)
        assert p["empty"] and not p["can_send"] and "Nothing to send" in p["empty_reason"]
        response = send(client, kind)
        assert response.status_code == 400 and "Nothing to send" in response.json["error"]
    daily = preview(client, "daily_sales")                             # a quiet day is still a summary
    assert daily["can_send"] and "No completed sales yet today." in daily["message"]
    assert not outbox.emails and not outbox.whatsapp


def test_unknown_alert_type_is_refused(shop):
    assert shop.get("/notifications/alerts/preview?type=everything").status_code == 400
    assert shop.post("/notifications/alerts/send", json={"type": "bogus", "token": "x"}).status_code == 400


# ── Delivery ───────────────────────────────────────────────────────────────

def test_email_and_whatsapp_send_exactly_the_preview(shop, outbox):
    p = preview(shop, "low_stock")
    response = send(shop, "low_stock", p["token"])
    assert response.status_code == 200
    assert [(r["channel"], r["status"]) for r in response.json["results"]] == [("email", "sent"), ("whatsapp", "sent")]
    assert sorted(to for to, _ in outbox.emails) == ["manager@shop.test", "owner@shop.test"]
    to, message = outbox.emails[0]
    from email.header import decode_header, make_header
    assert str(make_header(decode_header(message["Subject"]))) == "Low stock alert — Test Tyres"
    parts = message.get_payload()
    body = parts[0].get_payload(decode=True).decode()
    strip = lambda text: [line for line in text.splitlines() if not line.startswith("Generated:")]
    assert strip(body) == strip(p["message"])
    assert parts[1].get_content_type() == "application/pdf" and parts[1].get_payload(decode=True).startswith(b"%PDF")
    url, params = outbox.whatsapp[0]
    assert url == "https://api.callmebot.com/whatsapp.php"
    assert params["phone"] == "27612345678" and params["apikey"] == API_KEY and strip(params["text"]) == strip(p["message"])
    log = get_notification_log(TID)
    assert {(row["notification_type"], row["status"]) for row in log} == {
        ("Low stock alert (Email)", "SUCCESS"), ("Low stock alert (WhatsApp)", "SUCCESS")}
    assert next(r for r in log if "Email" in r["notification_type"])["recipient"] == "owner@shop.test, manager@shop.test"
    assert API_KEY not in str(log)


def test_financial_reports_are_text_only(shop, outbox):
    send(shop, "debtors")
    _, message = outbox.emails[0]
    assert len(message.get_payload()) == 1 and "Overdue Owen" in message.get_payload()[0].get_payload(decode=True).decode()


@pytest.mark.parametrize("reply, expected", [
    ((200, "<p>APIKey is invalid. You need to get a new one</p>"), "CallMeBot rejected the API key"),
    ((200, "<b>Error</b>: phone number not allowed"), "CallMeBot did not accept the message"),
    ((500, "Server error"), "HTTP 500"),
    ((200, ""), "no reply"),
])
def test_whatsapp_counts_as_sent_only_when_callmebot_accepts(shop, outbox, reply, expected):
    outbox.whatsapp_reply = reply
    response = send(shop, "out_of_stock")
    whatsapp = next(r for r in response.json["results"] if r["channel"] == "whatsapp")
    assert whatsapp["status"] == "failed" and not whatsapp["ok"] and expected in whatsapp["message"]
    status = next(r["status"] for r in get_notification_log(TID) if "WhatsApp" in r["notification_type"])
    assert status.startswith("FAILED") and API_KEY not in status


def test_whatsapp_never_reveals_the_api_key(shop, outbox):
    outbox.whatsapp_reply = (200, f"Error: apikey {API_KEY} is not valid for this phone")
    response = send(shop, "out_of_stock")
    assert API_KEY not in response.get_data(as_text=True) and API_KEY not in str(get_notification_log(TID))


@pytest.mark.parametrize("settings, problem", [
    ({"whatsapp_number": ""}, "add your WhatsApp number"),
    ({"whatsapp_number": "12"}, "not a valid number"),
    ({"callmebot_api_key": ""}, "add the CallMeBot API key"),
])
def test_whatsapp_not_set_up_is_explained_and_not_attempted(shop, outbox, settings, problem):
    for key, value in settings.items():
        save_setting(TID, key, value)
    p = preview(shop, "low_stock")
    whatsapp = next(c for c in p["channels"] if c["channel"] == "whatsapp")
    assert not whatsapp["ready"] and problem in whatsapp["problem"]
    results = send(shop, "low_stock", p["token"]).json["results"]
    assert [r["status"] for r in results] == ["sent", "not_configured"] and not outbox.whatsapp


def test_email_failure_is_reported_and_retry_resends_only_failed_channels(shop, outbox):
    from smtplib import SMTPAuthenticationError
    outbox.smtp_error = SMTPAuthenticationError(535, b"bad")
    p = preview(shop, "overdue")
    first = send(shop, "overdue", p["token"]).json["results"]
    assert [(r["channel"], r["status"]) for r in first] == [("email", "failed"), ("whatsapp", "sent")]
    assert "Gmail auth failed" in first[0]["message"] and len(outbox.whatsapp) == 1
    outbox.smtp_error = None
    retry = send(shop, "overdue", p["token"]).json["results"]
    assert [(r["channel"], r["status"]) for r in retry] == [("email", "sent"), ("whatsapp", "already_sent")]
    assert len(outbox.whatsapp) == 1 and len(outbox.emails) == 2
    statuses = [(r["notification_type"], r["status"][:7]) for r in get_notification_log(TID)]
    assert sorted(statuses) == sorted([("Overdue payments alert (Email)", "FAILED:"),
                                       ("Overdue payments alert (WhatsApp)", "SUCCESS"),
                                       ("Overdue payments alert (Email)", "SUCCESS")])


def test_whatsapp_network_failure_can_be_retried(shop, outbox):
    outbox.whatsapp_error = ConnectionError("down")
    token = preview(shop, "daily_sales")["token"]
    first = send(shop, "daily_sales", token).json["results"]
    assert first[1]["status"] == "failed" and "could not reach CallMeBot" in first[1]["message"]
    outbox.whatsapp_error = None
    retry = send(shop, "daily_sales", token).json["results"]
    assert [r["status"] for r in retry] == ["already_sent", "sent"] and len(outbox.emails) == 2


# ── Duplicates ─────────────────────────────────────────────────────────────

def test_a_second_confirm_does_not_send_again(shop, outbox):
    token = preview(shop, "debtors")["token"]
    send(shop, "debtors", token)
    again = send(shop, "debtors", token).json["results"]
    assert [r["status"] for r in again] == ["already_sent", "already_sent"] and all(r["ok"] for r in again)
    assert len(outbox.emails) == 2 and len(outbox.whatsapp) == 1                 # two recipients, one send each


def test_concurrent_confirms_send_once(app, shop, outbox):
    token = preview(shop, "low_stock")["token"]
    statuses, barrier = [], threading.Barrier(6)

    def confirm():
        c = app.test_client()
        with c.session_transaction() as session:
            session["_user_id"] = str(TID); session["_fresh"] = True
        barrier.wait()
        statuses.extend(r["status"] for r in send(c, "low_stock", token).json["results"])
    threads = [threading.Thread(target=confirm) for _ in range(6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(outbox.emails) == 2 and len(outbox.whatsapp) == 1
    assert statuses.count("sent") == 2 and set(statuses) <= {"sent", "in_progress", "already_sent"}


def test_a_changed_alert_is_shown_again_instead_of_sent(shop, outbox):
    token = preview(shop, "low_stock")["token"]
    conn = get_conn(TID)
    conn.execute("UPDATE products SET current_stock=1 WHERE code='LOW1'"); conn.commit(); conn.close()
    response = send(shop, "low_stock", token)
    assert response.status_code == 409 and response.json["changed"]
    assert "Stock: 1, Min: 5" in response.json["preview"]["message"] and not outbox.emails and not outbox.whatsapp


def test_a_different_alert_is_not_a_duplicate(shop, outbox):
    send(shop, "low_stock"); send(shop, "out_of_stock")
    assert len(outbox.whatsapp) == 2


# ── Recipients, permissions and shop isolation ─────────────────────────────

def test_financial_reports_never_go_to_customers_or_debtors(shop, outbox):
    configure(recipients="owner@shop.test, owen@customer.test", phone="+27 82 111 2222")   # debtor's email and phone
    p = preview(shop, "debtors")
    email_c, whatsapp_c = p["channels"]
    assert email_c["recipients"] == ["owner@shop.test"] and email_c["blocked"] == ["owen@customer.test"]
    assert "belongs to a customer or debtor" in email_c["warning"]
    assert not whatsapp_c["ready"] and "belongs to a customer or debtor" in whatsapp_c["problem"]
    send(shop, "debtors", p["token"])
    assert [to for to, _ in outbox.emails] == ["owner@shop.test"] and not outbox.whatsapp
    stock = preview(shop, "low_stock")                                  # stock alerts are not financial reports
    assert stock["channels"][0]["recipients"] == ["owner@shop.test", "owen@customer.test"]


def test_customer_contacts_are_checked_too(shop):
    conn = get_conn(TID)
    conn.execute("INSERT INTO customers (name, email, phone) VALUES ('Walk-in', 'manager@shop.test', '')"); conn.commit(); conn.close()
    assert preview(shop, "daily_sales")["channels"][0]["blocked"] == ["manager@shop.test"]


def test_each_shop_sees_and_sends_only_its_own_data(shop, outbox):
    # make_admin() sets a new password hash, which signs out sessions started earlier (password-change protection),
    # so the shop becomes an admin before its first signed-in request.
    make_admin()
    add_other_shop()
    configure(tid=OTHER, recipients="other@othershop.test", phone="+27 71 999 8888"); seed(OTHER, prefix="Z-")
    p = preview(shop, "all")
    assert "Z-" not in p["message"] and "other@othershop.test" not in str(p["channels"])
    send(shop, "all", p["token"])                                        # what is sent is this shop's only
    assert sorted(to for to, _ in outbox.emails) == ["manager@shop.test", "owner@shop.test"]
    assert all("Z-" not in m.get_payload()[0].get_payload(decode=True).decode() for _, m in outbox.emails)
    assert [params["phone"] for _, params in outbox.whatsapp] == ["27612345678"]
    assert all("Z-" not in params["text"] for _, params in outbox.whatsapp)
    with shop.session_transaction() as session:
        session["impersonate_id"] = OTHER                                # admin working in the other shop
    other = preview(shop, "debtors")
    assert "Z-Overdue Owen" in other["message"] and "Recent Rita - " not in other["message"].replace("Z-Recent Rita", "")


def test_signed_out_and_missing_csrf_are_refused(app, client, auth_headers, outbox):
    configure(); seed()
    with client.session_transaction() as session:
        session.clear()
    assert client.get("/notifications/alerts/preview?type=low_stock").status_code == 302
    assert client.post("/notifications/alerts/send", json={"type": "low_stock", "token": "x"}).status_code == 302
    signed_in = app.test_client()
    with signed_in.session_transaction() as session:
        session["_user_id"] = str(TID); session["_fresh"] = True
    token = preview(signed_in, "low_stock")["token"]
    app.config.update(WTF_CSRF_ENABLED=True)
    assert signed_in.post("/notifications/alerts/send", json={"type": "low_stock", "token": token}).status_code == 400
    assert not outbox.emails and not outbox.whatsapp


def test_callmebot_api_key_is_kept_secret_in_settings(shop):
    page = shop.get("/settings/").get_data(as_text=True)
    assert API_KEY not in page and "Saved — leave blank to keep it" in page
    shop.post("/settings/", data={"callmebot_api_key": "", "default_reminder_days": "28"})
    assert get_setting(TID, "callmebot_api_key") == API_KEY                      # blank keeps the saved key
    shop.post("/settings/", data={"callmebot_api_key": "1112223", "default_reminder_days": "28"})
    assert get_setting(TID, "callmebot_api_key") == "1112223"
    conn = get_conn(TID)
    stored = conn.execute("SELECT value FROM settings WHERE key='callmebot_api_key'").fetchone()[0]; conn.close()
    assert stored.startswith("enc:")                                              # encrypted at rest, as before
    shop.post("/settings/", data={"clear_callmebot_api_key": "1", "default_reminder_days": "28"})
    assert get_setting(TID, "callmebot_api_key", "") == ""


def test_individual_debtor_reminders_still_use_the_debtor_contact(shop, outbox):
    conn = get_conn(TID)
    did = conn.execute("SELECT id FROM debtors WHERE name='Overdue Owen'").fetchone()[0]; conn.close()
    response = shop.post(f"/debtors/{did}/send")
    assert response.json["ok"], response.json
    assert [to for to, _ in outbox.emails] == ["owen@customer.test"]
    body = outbox.emails[0][1].get_payload()[0].get_payload(decode=True).decode() if outbox.emails[0][1].is_multipart() \
        else outbox.emails[0][1].get_payload(decode=True).decode()
    assert "Recent Rita" not in body and "OUTSTANDING DEBTORS" not in body


# ── In Chrome ──────────────────────────────────────────────────────────────

def _choose(page, label):
    page.click("#alertBtn")
    page.locator("#alertMenu .dropdown-item", has_text=label).click()
    expect(page.locator("#alertModal .alert-preview")).to_be_visible()


def test_menu_preview_confirm_and_retry_on_desktop(live, outbox):
    configure(); seed()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 1366, "height": 768})
        page.goto(live["base"] + "/inventory/")
        page.click("#alertBtn")
        items = page.locator("#alertMenu .dropdown-item")
        expect(items).to_have_count(7)
        assert items.all_inner_texts() == ["Low stock alert", "Out of stock alert", "Outstanding debtors report",
                                          "Overdue payments alert", "Suggested purchase order", "Daily sales summary",
                                          "All applicable alerts"]
        page.keyboard.press("Escape")
        _choose(page, "Low stock alert")
        modal = page.locator("#alertModal")
        expect(modal.locator(".alert-f-label")).to_have_text("Low stock alert")
        expect(modal.locator(".alert-f-method")).to_have_text("Email and WhatsApp")
        expect(modal.locator('[data-channel="email"] .ch-to')).to_have_text("To: owner@shop.test, manager@shop.test")
        expect(modal.locator('[data-channel="whatsapp"] .ch-to')).to_have_text("To: +27612345678")
        expect(modal.locator(".alert-attachment")).to_contain_text("PDF list of 1 stock item(s)")
        expect(modal.locator(".alert-message")).to_contain_text("Dunlop 195/65R15")
        assert "Overdue Owen" not in modal.locator(".alert-message").inner_text()
        assert not outbox.emails                                         # nothing sent before confirming
        # A double click sends once.
        modal.locator(".alert-confirm").dblclick()
        expect(modal.locator(".alert-outcome")).to_have_text("Sent successfully.")
        expect(modal.locator(".alert-confirm")).to_be_disabled()
        assert len(outbox.emails) == 2 and len(outbox.whatsapp) == 1
        modal.locator(".modal-footer [data-bs-dismiss]").click(); expect(modal).to_be_hidden()
        # A WhatsApp failure is shown, and the retry resends WhatsApp only.
        outbox.whatsapp_reply = (200, "APIKey is invalid")
        _choose(page, "Outstanding debtors report")
        modal.locator(".alert-confirm").click()
        expect(modal.locator('[data-channel="whatsapp"] .ch-result')).to_contain_text("CallMeBot rejected the API key")
        expect(modal.locator(".alert-confirm")).to_have_text("Retry failed")
        outbox.whatsapp_reply = (200, "Message queued")
        modal.locator(".alert-confirm").click()
        expect(modal.locator(".alert-outcome")).to_have_text("Sent successfully.")
        expect(modal.locator('[data-channel="email"] .ch-result')).to_contain_text("not sent again")
        assert len(outbox.emails) == 4 and len(outbox.whatsapp) == 3
        modal.locator(".modal-footer [data-bs-dismiss]").click(); expect(modal).to_be_hidden()
        # A failed request (here: the server is unreachable) leaves the button usable.
        page.route("**/notifications/alerts/send", lambda route: route.abort())
        _choose(page, "Daily sales summary")
        modal.locator(".alert-confirm").click()
        expect(modal.locator(".alert-outcome")).to_contain_text("you can try again")
        expect(modal.locator(".alert-confirm")).to_be_enabled()
        page.unroute("**/notifications/alerts/send")
        modal.locator(".alert-confirm").click()
        expect(modal.locator(".alert-outcome")).to_have_text("Sent successfully.")
        assert not errors, errors
        browser.close()


def test_menu_and_preview_work_on_a_phone(live, outbox):
    configure(method="email"); seed()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 390, "height": 844})
        page.goto(live["base"] + "/")
        page.click("#alertBtn")
        menu = page.locator("#alertMenu .dropdown-menu")
        expect(menu).to_be_visible()
        box = menu.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 390 and box["y"] + box["height"] <= 844
        page.locator("#alertMenu .dropdown-item", has_text="All applicable alerts").click()
        modal = page.locator("#alertModal")
        expect(modal.locator(".alert-f-method")).to_have_text("Email")
        expect(modal.locator(".alert-channel")).to_have_count(1)
        expect(modal.locator(".alert-confirm")).to_be_visible()
        page.wait_for_function("!document.querySelector('#alertModal').classList.contains('fade') || "
                               "getComputedStyle(document.querySelector('#alertModal')).opacity === '1'")
        dialog = modal.locator(".modal-dialog").bounding_box()
        assert dialog["width"] >= 389                                    # full screen on a phone
        confirm = modal.locator(".alert-confirm")
        cbox = confirm.bounding_box()
        assert cbox["y"] + cbox["height"] <= 844                         # reachable without scrolling the page
        confirm.click()
        expect(modal.locator(".alert-outcome")).to_have_text("Sent successfully.")
        assert len(outbox.emails) == 2 and not outbox.whatsapp
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        assert not errors, errors
        browser.close()
