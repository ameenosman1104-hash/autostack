"""Notifications phase 2: scheduled business alerts and automatic debtor reminders.

Off by default; switching on needs a passed test; Johannesburg time; one send per slot across processes and restarts;
missed slots are skipped, never caught up; nothing unsure or failed is retried; customer reminders are email only,
opt-in, Monday to Saturday 08:00-18:00 and limited per day. Nothing real is sent: SMTP and CallMeBot are fakes, and the
clock is fixed."""
import smtplib
import threading
from datetime import datetime, timedelta, timezone

import pytest
from playwright.sync_api import expect, sync_playwright

from app.services import auto_notifications as auto
from app.services import consent, shop_time
from app.tenant_db import (add_payment, cancel_debtor, get_conn, get_debtor, get_notification_log, get_setting,
                           save_setting, update_debtor, waive_debt)
from tests.test_dashboard_carousel_upload import _login, live, make_admin  # noqa: F401
from tests.test_send_alert_menu import TID, configure, outbox, preview, seed, send  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

SAST = timezone(timedelta(hours=2))


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 21, 6, 0, tzinfo=SAST)          # Monday 21 December, 06:00 in Johannesburg

    def set(self, day, hhmm):
        hour, minute = (int(x) for x in hhmm.split(":"))
        self.now = datetime.fromisoformat(day).replace(hour=hour, minute=minute, tzinfo=SAST)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(shop_time, "utc_now", lambda: c.now.astimezone(timezone.utc))
    return c


@pytest.fixture
def shop(app, client, auth_headers, outbox, clock):
    configure(); seed()
    return client


def tested(client, *channels):
    for channel in channels:
        assert client.post("/settings/test-message", json={"channel": channel}).json["ok"]


def save_form(client, **fields):
    data = {"default_reminder_days": "28", "auto_settings_present": "1", "auto_reminders_time": "09:00",
            "auto_reminders_repeat_days": "14", "auto_reminders_daily_limit": "20"}
    for kind in auto.ALERT_KINDS:
        freq, day, at = auto.ALERT_DEFAULTS[kind]
        data.update({f"auto_alert_{kind}_frequency": freq, f"auto_alert_{kind}_weekday": str(day),
                     f"auto_alert_{kind}_time": at})
    data.update(fields)
    return client.post("/settings/", data=data, follow_redirects=True).get_data(as_text=True)


def subject(message):
    from email.header import decode_header, make_header
    return str(make_header(decode_header(message["Subject"])))


def low_stock_mails(outbox):
    return [m for _, m in outbox.emails if subject(m).startswith("Low stock alert")]


def emails_to(outbox, address):
    return [m for to, m in outbox.emails if to == address]


def runs(job):
    conn = get_conn(TID)
    rows = [dict(r) for r in conn.execute("SELECT * FROM scheduled_sends WHERE job=? ORDER BY slot", (job,))]
    conn.close()
    return rows


def debtor_id(name):
    conn = get_conn(TID)
    row = conn.execute("SELECT id FROM debtors WHERE name=?", (name,)).fetchone(); conn.close()
    return row[0]


# ── Off by default, and switching on needs a passed test ───────────────────

def test_everything_is_off_by_default_and_nothing_runs(shop, outbox, clock):
    clock.set("2026-12-21", "08:05")
    for kind in auto.ALERT_KINDS:
        assert not auto.alert_schedule(TID, kind)["enabled"]
    assert not auto.reminder_schedule(TID)["enabled"] and not auto.has_anything_enabled(TID)
    auto.run_due(TID)
    assert not outbox.emails and not outbox.whatsapp and not runs("alert:low_stock")


def test_switching_on_needs_a_passed_test_with_the_saved_details(shop, outbox, clock):
    page = save_form(shop, auto_alert_low_stock_enabled="1", auto_reminders_enabled="1")
    assert "Automatic business alerts were not switched on" in page
    assert "Automatic debtor reminders were not switched on" in page
    assert get_setting(TID, "auto_alert_low_stock_enabled") == "0" and get_setting(TID, "auto_reminders_enabled") == "0"
    tested(shop, "email", "whatsapp")
    save_form(shop, auto_alert_low_stock_enabled="1", auto_reminders_enabled="1")
    assert get_setting(TID, "auto_alert_low_stock_enabled") == "1" and get_setting(TID, "auto_reminders_enabled") == "1"
    # Changed recipients need a new test: automatic sending stops, with a reason, and manual sending still works.
    save_setting(TID, "email_recipients", "new-owner@shop.test")
    clock.set("2026-12-21", "08:05")
    auto.run_due(TID)
    assert not outbox.emails[2:] and runs("alert:low_stock")[0]["status"] == "skipped"
    assert "test" in runs("alert:low_stock")[0]["detail"]
    assert send(shop, "low_stock").json["results"][0]["status"] == "sent"


@pytest.mark.parametrize("fields, words", [
    ({"auto_reminders_time": "07:30"}, "between 08:00 and 18:00"),
    ({"auto_reminders_time": "18:30"}, "between 08:00 and 18:00"),
    ({"auto_reminders_daily_limit": "0"}, "from 1 to 100"),
    ({"auto_reminders_daily_limit": "101"}, "from 1 to 100"),
    ({"auto_reminders_repeat_days": "3"}, "every 7, 14 or 30 days"),
    ({"auto_alert_low_stock_time": "05:00"}, "between 06:00 and 20:00"),
    ({"auto_alert_debtors_weekday": "9"}, "Choose a weekday"),
])
def test_wrong_schedule_values_are_refused_and_nothing_is_saved(shop, fields, words):
    page = save_form(shop, business_name="Renamed", **fields)
    assert words in page and "Nothing was saved" in page and get_setting(TID, "business_name") == "Test Tyres"


# ── Business alerts on schedule ────────────────────────────────────────────

@pytest.fixture
def scheduled(shop, outbox):
    tested(shop, "email", "whatsapp")
    save_form(shop, auto_alert_low_stock_enabled="1", auto_alert_debtors_enabled="1")
    outbox.emails.clear(); outbox.whatsapp.clear()
    return shop


def test_an_alert_goes_once_at_its_time_in_johannesburg(scheduled, outbox, clock):
    clock.set("2026-12-21", "07:59")
    auto.run_due(TID)
    assert not outbox.emails
    clock.set("2026-12-21", "08:01")
    auto.run_due(TID); auto.run_due(TID)
    low = low_stock_mails(outbox)
    assert len(low) == 2 and len(outbox.whatsapp) == 2                     # low stock + weekly debtors (Monday)
    row = next(r for r in get_notification_log(TID) if r["notification_type"] == "Low stock alert (Email)")
    assert row["source"] == "automatic" and runs("alert:low_stock")[0]["status"] == "sent"


def test_two_processes_at_the_same_moment_send_once(scheduled, outbox, clock):
    clock.set("2026-12-21", "08:01")
    start = threading.Barrier(2)

    def process():
        start.wait()
        auto.run_alerts(TID)
    workers = [threading.Thread(target=process) for _ in range(2)]
    [w.start() for w in workers]; [w.join() for w in workers]
    assert len(low_stock_mails(outbox)) == 2   # 2 recipients, once
    assert len(runs("alert:low_stock")) == 1


def test_a_restart_during_sending_is_not_sure_and_never_resent(scheduled, outbox, clock):
    clock.set("2026-12-21", "08:01")
    assert auto.claim(TID, "alert:low_stock", "2026-12-21")              # the process stopped after claiming
    auto.run_due(TID)                                                    # a fresh process after the restart
    assert not low_stock_mails(outbox)
    view = auto.settings_view(TID)
    assert next(a for a in view["alerts"] if a["kind"] == "low_stock")["last"]["status"] == "Not sure (stopped while sending)"


def test_a_missed_slot_is_skipped_not_caught_up(scheduled, outbox, clock):
    clock.set("2026-12-21", "10:01")                                     # AutoStack was down from 08:00 to 10:01
    auto.run_due(TID)
    assert not outbox.emails and runs("alert:low_stock")[0]["status"] == "missed"
    clock.set("2026-12-22", "08:01")
    auto.run_due(TID)
    assert len(low_stock_mails(outbox)) == 2   # one day's alert only


def test_weekly_alerts_only_go_on_their_day(scheduled, outbox, clock):
    clock.set("2026-12-22", "08:01")                                     # Tuesday
    auto.run_due(TID)
    assert not [m for _, m in outbox.emails if subject(m).startswith("Outstanding debtors")]
    assert not runs("alert:debtors")


def test_an_alert_with_nothing_to_report_is_not_sent(shop, outbox, clock):
    tested(shop, "email", "whatsapp")
    save_form(shop, auto_alert_overdue_enabled="1")
    conn = get_conn(TID); conn.execute("UPDATE debtors SET is_paid=1"); conn.commit(); conn.close()
    outbox.emails.clear(); outbox.whatsapp.clear()
    clock.set("2026-12-21", "08:01")
    auto.run_due(TID)
    assert not outbox.emails and runs("alert:overdue")[0]["status"] == "nothing"


def test_a_manual_send_earlier_in_the_day_stops_the_automatic_one(scheduled, outbox, clock):
    clock.set("2026-12-21", "07:00")
    send(scheduled, "low_stock")
    clock.set("2026-12-21", "08:01")
    auto.run_alerts(TID)
    assert len(low_stock_mails(outbox)) == 2   # the manual one only
    assert runs("alert:low_stock")[0]["status"] == "skipped"


def test_the_same_alert_is_not_sent_again_by_hand_on_the_same_day(scheduled, outbox, clock):
    clock.set("2026-12-21", "08:01")
    auto.run_alerts(TID)
    clock.set("2026-12-21", "15:00")                                     # well after the old 15-minute window
    results = send(scheduled, "low_stock").json["results"]
    assert {r["status"] for r in results} == {"already_sent"}
    clock.set("2026-12-22", "07:00")                                     # a new day: a manual send works
    assert {r["status"] for r in send(scheduled, "low_stock").json["results"]} == {"sent"}


def test_unsure_and_failed_alerts_are_never_retried(scheduled, outbox, clock, monkeypatch):
    calls = []

    def drop(self, sender, to, raw):
        calls.append(to)
        raise smtplib.SMTPServerDisconnected("gone")
    monkeypatch.setattr(smtplib.SMTP, "sendmail", drop)
    save_setting(TID, "notification_method", "email")
    save_setting(TID, "auto_alert_debtors_enabled", "0")
    clock.set("2026-12-21", "08:01")
    auto.run_alerts(TID)
    assert runs("alert:low_stock")[0]["status"] == "uncertain" and len(calls) == 1
    clock.set("2026-12-21", "09:00")
    auto.run_alerts(TID)
    assert len(calls) == 1                                               # not retried
    outbox.smtp_error = smtplib.SMTPAuthenticationError(535, b"bad")
    clock.set("2026-12-22", "08:01")
    auto.run_alerts(TID); clock.set("2026-12-22", "08:30"); auto.run_alerts(TID)
    assert runs("alert:low_stock")[1]["status"] == "failed"
    assert len([r for r in get_notification_log(TID) if r["notification_type"] == "Low stock alert (Email)"
                and r["outcome"] == "failed"]) == 1                      # tried once only


# ── Customer reminders ─────────────────────────────────────────────────────

def agree(client, name):
    return client.post(f"/debtors/{debtor_id(name)}/consent", json={"action": "agree"}).json


@pytest.fixture
def reminders(shop, outbox):
    tested(shop, "email")
    save_form(shop, auto_reminders_enabled="1", auto_reminders_time="09:00")
    outbox.emails.clear()
    return shop


def test_nobody_is_opted_in_until_the_shop_records_agreement(reminders, outbox, clock):
    clock.set("2026-12-21", "09:05")
    auto.run_due(TID)
    assert not emails_to(outbox, "owen@customer.test")
    assert runs("reminders")[0]["status"] == "done"


def test_agreed_customers_get_one_reminder_for_what_is_still_owed(reminders, outbox, clock):
    did = debtor_id("Overdue Owen")
    add_payment(TID, did, 200)
    waive_debt(TID, did, 300, "discount", "Loyal customer", "owner", "waiver-key-9")
    result = agree(reminders, "Overdue Owen")
    assert result["ok"] and result["consent"]["status"] == "given"
    clock.set("2026-12-21", "09:05")
    auto.run_due(TID); auto.run_due(TID)
    mails = emails_to(outbox, "owen@customer.test")
    assert len(mails) == 1 and "R 1,000.00" in mails[0].get_payload()[0].get_payload(decode=True).decode()
    row = next(r for r in get_notification_log(TID) if r["notification_type"].startswith("Payment reminder"))
    assert row["source"] == "automatic" and row["outcome"] == "accepted"
    assert get_debtor(TID, did)["last_reminded"] == "2026-12-21"


def test_withdrawn_or_out_of_date_consent_stops_reminders(reminders, outbox, clock):
    did = debtor_id("Overdue Owen")
    agree(reminders, "Overdue Owen")
    reminders.post(f"/debtors/{did}/consent", json={"action": "withdraw"})
    clock.set("2026-12-21", "09:05")
    auto.run_due(TID)
    assert not emails_to(outbox, "owen@customer.test")
    conn = get_conn(TID)
    history = [r["status"] for r in conn.execute("SELECT status FROM contact_consent ORDER BY id")]
    conn.close()
    assert history == ["given", "withdrawn"]                             # both kept, with when and by whom
    agree(reminders, "Overdue Owen")
    update_debtor(TID, did, email="owen.new@customer.test")              # a new address needs new agreement
    assert consent.describe(TID, get_debtor(TID, did), "owen.new@customer.test")["status"] == "old_address"
    clock.set("2026-12-22", "09:05")
    auto.run_due(TID)
    assert not outbox.emails


@pytest.mark.parametrize("change", ["paid", "cancelled", "written_off", "paused", "whatsapp"])
def test_closed_paused_and_non_email_debts_are_left_out(reminders, outbox, clock, change):
    did = debtor_id("Overdue Owen")
    agree(reminders, "Overdue Owen")
    if change == "paid":
        add_payment(TID, did, 1500)
    elif change == "cancelled":
        cancel_debtor(TID, did, "Entered twice", "owner")
    elif change == "written_off":
        waive_debt(TID, did, 1500, "bad_debt", "Customer left town", "owner", "waiver-key-8")
    elif change == "paused":
        update_debtor(TID, did, reminders_paused_until="2026-12-31")
    else:
        update_debtor(TID, did, notify_method="whatsapp")
    clock.set("2026-12-21", "09:05")
    auto.run_due(TID)
    assert not outbox.emails and not outbox.whatsapp


def test_consent_is_checked_again_right_before_sending(reminders, outbox, clock):
    did = debtor_id("Overdue Owen")
    agree(reminders, "Overdue Owen")
    clock.set("2026-12-21", "09:05")
    from app.services import debtor_reminders
    real = auto.eligible_reminders

    def chosen_then_withdrawn(tid, today=None):
        result = real(tid, today)
        reminders.post(f"/debtors/{did}/consent", json={"action": "withdraw"})   # withdrawn after choosing
        return result
    auto.eligible_reminders = chosen_then_withdrawn
    try:
        auto.run_reminders(TID)
    finally:
        auto.eligible_reminders = real
    assert not outbox.emails and runs(f"reminder:{did}")[0]["status"] == "skipped"
    assert debtor_reminders.preview(TID, did)["consent"]["status"] == "withdrawn"


def test_only_monday_to_saturday_and_never_after_six(reminders, outbox, clock):
    agree(reminders, "Overdue Owen")
    clock.set("2026-12-27", "09:05")                                     # Sunday
    auto.run_due(TID)
    assert not outbox.emails and not runs("reminders")
    save_setting(TID, "auto_reminders_time", "17:30")
    clock.set("2026-12-28", "18:05")                                     # Monday, but after 18:00
    auto.run_due(TID)
    assert not outbox.emails and runs("reminders")[0]["status"] == "missed"


def add_customers(n):
    conn = get_conn(TID)
    for i in range(n):
        conn.execute("""INSERT INTO debtors (name, email, amount_owed, date_of_purchase, notify_method)
                        VALUES (?,?,?,?, 'email')""", (f"Cust {i}", f"c{i}@customer.test", 100 + i,
                                                       (datetime(2026, 6, 1) + timedelta(days=i)).date().isoformat()))
    conn.commit(); conn.close()


def test_the_daily_limit_holds_across_processes_oldest_first(reminders, outbox, clock):
    add_customers(5)
    for i in range(5):
        agree(reminders, f"Cust {i}")
    save_setting(TID, "auto_reminders_daily_limit", "3")
    clock.set("2026-12-21", "09:05")
    eligible, _ = auto.eligible_reminders(TID)
    start = threading.Barrier(4)
    results = []

    def process(debtor):
        start.wait()
        results.append(auto.claim_reminder(TID, debtor["id"], "2026-12-21", 3))
    workers = [threading.Thread(target=process, args=(d,)) for d in eligible[:4]]
    [w.start() for w in workers]; [w.join() for w in workers]
    assert sorted(results) == ["claimed", "claimed", "claimed", "limit"]
    conn = get_conn(TID); conn.execute("DELETE FROM scheduled_sends"); conn.commit(); conn.close()

    auto.run_reminders(TID)
    assert sorted(to for to, _ in outbox.emails) == ["c0@customer.test", "c1@customer.test", "c2@customer.test"]
    assert "Daily limit of 3 reached" in runs("reminders")[0]["detail"]
    clock.set("2026-12-22", "09:05")
    auto.run_reminders(TID)
    assert sorted(to for to, _ in outbox.emails)[3:] == ["c3@customer.test", "c4@customer.test"]


def test_a_manual_reminder_today_is_not_repeated_automatically(reminders, outbox, clock):
    did = debtor_id("Overdue Owen")
    agree(reminders, "Overdue Owen")
    clock.set("2026-12-21", "08:30")
    assert reminders.post(f"/debtors/{did}/send", json={}).json["ok"]
    clock.set("2026-12-21", "09:05")
    auto.run_due(TID)
    assert len(emails_to(outbox, "owen@customer.test")) == 1


def test_an_unsure_reminder_is_not_resent_automatically(reminders, outbox, clock, monkeypatch):
    from app.services import delivery
    did = debtor_id("Overdue Owen")
    agree(reminders, "Overdue Owen")
    real, unsure = delivery.smtp_send, {"on": True}
    monkeypatch.setattr(delivery, "smtp_send", lambda *a, **k: delivery.outcome(delivery.UNCERTAIN, "lost")
                        if unsure["on"] else real(*a, **k))
    clock.set("2026-12-21", "09:05")
    auto.run_reminders(TID)
    assert runs(f"reminder:{did}")[0]["status"] == "uncertain"
    unsure["on"] = False
    for day in ("2026-12-22", "2026-12-23"):
        clock.set(day, "09:05")
        auto.run_reminders(TID)
    assert not emails_to(outbox, "owen@customer.test")                   # counted as reminded on the 21st
    assert auto.reminder_problem(TID, get_debtor(TID, did), datetime(2026, 12, 23).date(), 14).startswith(
        "Reminded on 2026-12-21")


def test_settings_show_the_first_day_count_and_backlog(reminders, clock):
    add_customers(4)
    for i in range(4):
        agree(reminders, f"Cust {i}")
    save_setting(TID, "auto_reminders_daily_limit", "3")
    page = reminders.get("/settings/").get_data(as_text=True)
    forecast = page.split('id="autoReminderForecast"')[1].split("</div>\n      </div>")[0]
    assert "4 customer(s) are due a reminder today" in forecast
    assert "3 would be sent on the first day" in forecast and "1 would wait" in forecast
    assert "2 not agreed" in forecast                                     # Overdue Owen and Recent Rita


# ── The background thread and the database ─────────────────────────────────

def test_the_scheduler_runs_in_its_own_thread(monkeypatch):
    import importlib.util
    from app.services import auto_sync as patched                       # the test setup disables the real one
    spec = importlib.util.spec_from_file_location("app.services.auto_sync_copy", patched.__file__)
    auto_sync = importlib.util.module_from_spec(spec)
    auto_sync.__package__ = "app.services"
    spec.loader.exec_module(auto_sync)
    started = []

    class FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            self.name = name

        def start(self):
            started.append(self.name)
    monkeypatch.setattr("threading.Thread", FakeThread)
    auto_sync.start_background_sync(object())
    assert started == [None, "autostack-notifications"]                 # imports and notifications apart


def test_one_shop_failing_does_not_stop_the_others(app, auth_headers, monkeypatch):
    seen = []
    monkeypatch.setattr(auto, "has_anything_enabled", lambda tid: True)

    def run(tid, now=None):
        seen.append(tid)
        raise RuntimeError("boom")
    monkeypatch.setattr(auto, "run_due", run)
    from app.main_db import get_conn as main_conn
    conn = main_conn(); active = [r[0] for r in conn.execute("SELECT id FROM tenants WHERE is_active=1")]; conn.close()
    auto.run_all_shops(app)
    assert seen == active and len(active) >= 2                           # every shop was still tried


def test_the_new_tables_are_added_safely_and_once(app, auth_headers):
    import sqlite3
    from app.db_migrations import migrate_tenant_db
    from app.tenant_db import _db_path
    save_setting(TID, "business_name", "Keep Me")
    get_conn(TID).close()
    path = _db_path(TID)
    raw = sqlite3.connect(path)
    raw.executescript("DROP TABLE scheduled_sends; DROP TABLE contact_consent;")
    raw.commit(); raw.close()
    assert migrate_tenant_db(TID, path) is not None
    assert migrate_tenant_db(TID, path) is None
    assert get_setting(TID, "business_name") == "Keep Me"
    raw = sqlite3.connect(path)
    names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    raw.close()
    assert {"scheduled_sends", "contact_consent"} <= names


# ── In Chrome ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 800}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_settings_and_consent_in_a_browser(live, outbox, viewport):
    configure(); seed()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, viewport)
        page.goto(live["base"] + "/settings/")
        expect(page.locator("#automaticNotifications .auto-row")).to_have_count(6)
        expect(page.locator("#autoAlertProblem")).to_contain_text("Send a successful test")
        row = page.locator('.auto-row[data-kind="low_stock"]')
        expect(row.locator(".auto-weekday-box")).to_be_hidden()
        row.locator(".auto-frequency").select_option("weekly")
        expect(row.locator(".auto-weekday-box")).to_be_visible()
        expect(page.locator("#autoReminderForecast")).to_contain_text("customer(s) are due a reminder today")
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1

        did = debtor_id("Overdue Owen")
        page.goto(live["base"] + "/debtors/")
        page.locator(f'button[onclick="sendReminder({did})"]').click()
        rm = page.locator("#reminderModal")
        expect(rm.locator(".rm-consent-text")).to_contain_text("Not agreed")
        page.once("dialog", lambda d: d.accept())
        rm.locator(".rm-consent-agree").click()
        expect(rm.locator(".rm-consent-text")).to_contain_text("Agreed on")
        expect(rm.locator(".rm-consent-withdraw")).to_be_visible()
        rm.locator(".rm-consent-withdraw").click()
        expect(rm.locator(".rm-consent-text")).to_contain_text("Withdrawn on")
        assert not outbox.emails and not outbox.whatsapp
        assert not errors, errors
        browser.close()


