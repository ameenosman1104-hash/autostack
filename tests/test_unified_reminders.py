"""Unified payment reminders: one stored schedule per debt, shared by every screen and by manual and automatic sending.

Nothing real is sent: SMTP is a fake (tests.test_send_alert_menu.Outbox) and the clock is fixed (Monday 21 Dec 2026,
Johannesburg). Every shop database is a throwaway test database."""
import sqlite3
import threading
from datetime import date, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from app import db_migrations
from app.services import auto_notifications as auto
from app.services import consent, debtor_reminders, reminder_schedule as rs
from app.tenant_db import (_db_path, add_debtor, add_payment, get_conn, get_debtor, get_setting, save_setting,
                           update_debtor, waive_debt)
from tests.test_dashboard_carousel_upload import _login, live, make_admin  # noqa: F401
from tests.test_notifications_phase2 import Clock, clock, emails_to, save_form, shop, tested  # noqa: F401
from tests.test_send_alert_menu import TID, configure, outbox, seed  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

MONDAY = "2026-12-21"


def body(message):
    part = message.get_payload()[0] if message.is_multipart() else message
    return part.get_payload(decode=True).decode()


def customer(name, email):
    conn = get_conn(TID)
    cid = conn.execute("INSERT INTO customers (name, email) VALUES (?,?)", (name, email)).lastrowid
    conn.commit(); conn.close()
    return cid


def debt(name, email, amount, bought, due, method="auto", repeat=14, customer_id=None):
    did = add_debtor(TID, name, "", email, amount, bought, "email", 28, "", customer_id=customer_id,
                     reminder_choice={"first": "date", "first_date": due, "repeat": "custom" if repeat else "once",
                                      "repeat_days": repeat, "method": method})
    return did


def agree(did):
    d = get_debtor(TID, did)
    consent.record(TID, d, "email", "given", d["email"], "owner")


def events(did, kind=None):
    conn = get_conn(TID)
    rows = [dict(r) for r in conn.execute("SELECT * FROM reminder_events WHERE debtor_id=? ORDER BY id", (did,))]
    conn.close()
    return [r for r in rows if kind is None or r["kind"] == kind]


@pytest.fixture
def auto_on(shop, outbox, clock):
    tested(shop, "email")
    save_form(shop, auto_reminders_enabled="1", auto_reminders_time="09:00")
    outbox.emails.clear()
    return shop


# ── Migration: existing debts keep exactly what they had ───────────────────

def _make_legacy(path):
    """Turn the test database back into the previous release's shape: no new columns, table or flag."""
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE debtors DROP COLUMN reminder_method")
    conn.execute("ALTER TABLE debtors DROP COLUMN repeat_days")
    conn.execute("DROP TABLE reminder_events")
    conn.execute("DELETE FROM settings WHERE key IN (?, 'reminder_default_method', 'reminder_repeat_days')",
                 (db_migrations.UNIFIED_REMINDERS_FLAG,))
    conn.execute("DELETE FROM debtors")
    rows = [("Default Dan", "default", None, 28, "2026-11-01", None),        # purchase + shop default (21)
            ("Interval Ivy", "custom_interval", None, 7, "2026-12-01", "2026-12-15"),
            ("Manual Max", "manual", "2027-01-13", 28, "2026-11-20", None),
            ("Undated Una", "default", None, 28, "not-a-date", None)]
    for name, mode, nxt, interval, bought, last in rows:
        conn.execute("""INSERT INTO debtors (name, email, amount_owed, date_of_purchase, notify_method, reminder_mode,
                        next_reminder_date, reminder_interval_days, last_reminded, reminders_paused_until)
                        VALUES (?,?,?,?, 'email', ?,?,?,?, ?)""",
                     (name, name.split()[0].lower() + "@x.test", 800, bought, mode, nxt, interval, last,
                      "2027-02-01" if name == "Manual Max" else None))
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_reminder_days', '21')")
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('auto_reminders_repeat_days', '30')")
    conn.commit(); conn.close()


def _rows(path):
    conn = sqlite3.connect(path); conn.row_factory = sqlite3.Row
    rows = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM debtors")}
    conn.close()
    return rows


def test_migration_freezes_each_existing_schedule_without_changing_it(app, auth_headers):
    path = _db_path(TID)
    get_conn(TID).close()
    _make_legacy(path)
    backups = Path(path).parent / ".backups"
    count = len(list(backups.glob("*"))) if backups.exists() else 0
    get_conn(TID).close()                                        # runs the migration once
    rows = _rows(path)
    # The shop had automatic "remind again after 30 days": an automatic email went once the date had come AND 30 days
    # had passed, so the real cadence was the longer of the two; it is frozen as that, never more frequent.
    assert rows["Default Dan"]["next_reminder_date"] == "2026-11-22" and rows["Default Dan"]["repeat_days"] == 30
    assert rows["Interval Ivy"]["next_reminder_date"] == "2026-12-22" and rows["Interval Ivy"]["repeat_days"] == 30
    assert rows["Manual Max"]["next_reminder_date"] == "2027-01-13" and rows["Manual Max"]["repeat_days"] == 30
    assert rows["Manual Max"]["reminders_paused_until"] == "2027-02-01"           # paused state kept
    assert rows["Undated Una"]["next_reminder_date"] is None                      # nothing invented
    assert all(r["reminder_mode"] == "scheduled" and r["reminder_method"] is None for r in rows.values())
    assert all(r["amount_owed"] == 800 for r in rows.values())                    # financial fields untouched
    assert get_setting(TID, "reminder_default_method", "") == ""                  # settings untouched:
    assert rs.defaults(TID)["method"] == "internal"                               # new debts: Remind me only
    assert len(list(backups.glob("*"))) == count + 1                              # verified backup first
    save_setting(TID, "default_reminder_days", "60")                              # defaults no longer move them
    get_conn(TID).close()                                                         # and running again changes nothing
    assert _rows(path) == rows
    assert rs.method_of(get_debtor(TID, rows["Default Dan"]["id"])) == "both"


def test_legacy_cadence_without_an_automatic_setting_is_the_interval():
    row = {"reminder_mode": "default", "next_reminder_date": None, "reminder_interval_days": 28,
           "date_of_purchase": "2026-09-09", "last_reminded": "2026-10-10"}
    assert db_migrations._legacy_schedule(row, 28, 14) == ("2026-11-04", 28)          # purchase anchor kept
    assert db_migrations._legacy_schedule(row, 28, 14, 14) == ("2026-11-04", 28)      # shorter gap: no change
    manual = dict(row, reminder_mode="manual", next_reminder_date="2027-01-13")
    assert db_migrations._legacy_schedule(manual, 28, 14) == ("2027-01-13", 14)


def test_an_interrupted_migration_changes_nothing_and_can_run_again(app, auth_headers, monkeypatch):
    path = _db_path(TID)
    get_conn(TID).close()
    _make_legacy(path)
    before = _rows(path)
    calls = {"n": 0}
    real = db_migrations._legacy_schedule

    def stop_on_second(*args):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("power cut")
        return real(*args)
    monkeypatch.setattr(db_migrations, "_legacy_schedule", stop_on_second)
    with pytest.raises(RuntimeError):
        get_conn(TID)
    conn = sqlite3.connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(debtors)")}
    conn.close()
    assert "reminder_method" not in cols and _rows(path) == before                # rolled back completely
    monkeypatch.setattr(db_migrations, "_legacy_schedule", real)
    get_conn(TID).close()
    assert _rows(path)["Interval Ivy"]["next_reminder_date"] == "2026-12-22"


def test_a_new_shop_defaults_to_remind_me_only(shop):
    assert rs.defaults(TID)["method"] == "internal" and get_setting(TID, "reminder_default_method", "") == ""
    did = add_debtor(TID, "New Nia", "", "nia@x.test", 100, "2026-12-01", "email", 28, "")
    d = get_debtor(TID, did)
    assert (d["reminder_method"], d["next_reminder_date"], d["repeat_days"]) == ("internal", "2026-12-29", 28)


# ── One shared schedule builder ────────────────────────────────────────────

def test_schedule_choices_are_checked(shop):
    save_setting(TID, "default_reminder_days", "14"); save_setting(TID, "reminder_repeat_days", "0")
    assert rs.build(TID, "2026-12-01") == {"reminder_mode": "scheduled", "next_reminder_date": "2026-12-15",
                                            "repeat_days": 0, "reminder_method": "internal"}
    built = rs.build(TID, "2026-12-01", {"first": "date", "first_date": "2026-12-03", "repeat": "custom",
                                         "repeat_days": "10", "method": "both"})
    assert (built["next_reminder_date"], built["repeat_days"], built["reminder_method"]) == ("2026-12-03", 10, "both")
    for bad, words in [({"first": "date", "first_date": "2026-11-30"}, "before the purchase date"),
                       ({"first": "date", "first_date": ""}, "valid first reminder date"),
                       ({"repeat": "custom", "repeat_days": "0"}, "from 1 to 365"),
                       ({"repeat": "custom", "repeat_days": "366"}, "from 1 to 365"),
                       ({"repeat": "custom", "repeat_days": "2.5"}, "from 1 to 365"),
                       ({"method": "sms"}, "reminder method")]:
        with pytest.raises(rs.ScheduleError, match=words):
            rs.build(TID, "2026-12-01", bad)


def test_settings_defaults_are_validated_and_never_move_existing_debts(shop):
    did = add_debtor(TID, "Kept Kim", "", "kim@x.test", 100, "2026-12-01", "email", 28, "")
    before = get_debtor(TID, did)["next_reminder_date"]
    page = save_form(shop, default_reminder_days="custom", default_reminder_days_custom="45",
                     reminder_repeat_days="0", reminder_default_method="both")
    assert "Settings saved" in page
    assert rs.defaults(TID) == {"first_days": 45, "repeat_days": 0, "method": "both"}
    assert get_debtor(TID, did)["next_reminder_date"] == before
    page = save_form(shop, reminder_default_method="loud")
    assert "Choose a default reminder method" in page and "Nothing was saved" in page
    assert rs.defaults(TID)["method"] == "both"


# ── Every place a credit debt is created ───────────────────────────────────

def _product():
    conn = get_conn(TID)
    pid = conn.execute("""INSERT INTO products (code, name, category, current_stock, reorder_level, selling_price,
                          last_cost_price) VALUES ('P1', 'Tyre', 'Tyres', 10, 1, 1000, 600)""").lastrowid
    conn.commit(); conn.close()
    return pid


def test_a_pos_credit_sale_stores_the_chosen_schedule_and_consent(shop, outbox):
    cid = customer("Credit Cara", "cara@x.test")
    pid = _product()
    sale = {"idempotency_key": "k-1", "items": [{"type": "product", "id": pid, "quantity": 1}], "customer_id": cid,
            "payment_method": "credit", "discount": 0,
            "reminder": {"rem_first": "date", "rem_first_date": "2027-01-04", "rem_repeat": "custom",
                         "rem_repeat_days": "10", "rem_method": "both", "rem_consent": True}}
    response = shop.post("/pos/complete", json=sale)
    assert response.status_code == 200, response.json
    d = get_debtor(TID, response.json["debtor_id"]) if response.json.get("debtor_id") else \
        next(dict(r) for r in get_conn(TID).execute("SELECT * FROM debtors WHERE customer_id=?", (cid,)))
    assert (d["next_reminder_date"], d["repeat_days"], d["reminder_method"]) == ("2027-01-04", 10, "both")
    assert consent.has_consent(TID, d, "email", "cara@x.test")
    assert not outbox.emails                                                      # nothing sent by saving


def test_an_invalid_reminder_choice_stops_the_sale_and_writes_nothing(shop):
    cid = customer("Credit Cara", "cara@x.test")
    pid = _product()
    sale = {"idempotency_key": "k-2", "items": [{"type": "product", "id": pid, "quantity": 1}], "customer_id": cid,
            "payment_method": "credit", "discount": 0, "reminder": {"rem_first": "date", "rem_first_date": "2020-01-01"}}
    response = shop.post("/pos/complete", json=sale)
    assert response.status_code == 400 and "before the purchase date" in response.json["error"]
    conn = get_conn(TID)
    assert conn.execute("SELECT COUNT(*) FROM invoices WHERE idempotency_key='k-2'").fetchone()[0] == 0
    assert conn.execute("SELECT current_stock FROM products WHERE id=?", (pid,)).fetchone()[0] == 10
    conn.close()
    sale["reminder"] = {}                                                         # the same key then works
    assert shop.post("/pos/complete", json=sale).status_code == 200


def test_consent_is_never_assumed_and_a_sale_is_never_blocked_by_email(shop):
    save_setting(TID, "email_password", ""); save_setting(TID, "email_sender", "")    # no way to send email
    cid = customer("Credit Cara", "cara@x.test")
    pid = _product()
    sale = {"idempotency_key": "k-3", "items": [{"type": "product", "id": pid, "quantity": 1}], "customer_id": cid,
            "payment_method": "credit", "discount": 0, "reminder": {"rem_method": "auto"}}
    assert shop.post("/pos/complete", json=sale).status_code == 200
    d = next(dict(r) for r in get_conn(TID).execute("SELECT * FROM debtors WHERE customer_id=?", (cid,)))
    assert d["reminder_method"] == "auto" and not consent.has_consent(TID, d, "email", "cara@x.test")
    info = shop.get(f"/debtors/reminder-consent?customer_id={cid}").json
    assert info["valid_email"] and info["consent"]["status"] == "none" and not info["delivery_ready"]


def test_manual_debtors_and_edits_use_the_same_panel(shop):
    page = shop.get("/debtors/add").get_data(as_text=True)
    assert 'data-reminder-panel' in page and 'name="rem_first"' in page and 'name="rem_consent"' in page
    assert 'name="rem_consent" value="1" data-rp="consent" checked' not in page          # never pre-ticked
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    shop.post("/debtors/add", data={"csrf_token": token, "name": "Form Fred", "email": "fred@x.test",
                                     "amount_owed": "300", "date_of_purchase": "2026-12-01", "notify_method": "email",
                                     "rem_first": "default", "rem_repeat": "once", "rem_method": "internal"})
    did = next(r["id"] for r in get_conn(TID).execute("SELECT id FROM debtors WHERE name='Form Fred'"))
    d = get_debtor(TID, did)
    assert (d["next_reminder_date"], d["repeat_days"], d["reminder_method"]) == ("2026-12-29", 0, "internal")
    assert not consent.current(TID, d)
    shop.post(f"/debtors/{did}/edit", data={"csrf_token": token, "name": "Form Fred", "email": "fred@x.test",
                                             "amount_owed": "300", "date_of_purchase": "2026-11-01",
                                             "notify_method": "email", "rem_next_date": "2027-01-05",
                                             "rem_repeat": "custom", "rem_repeat_days": "9", "rem_method": "auto"})
    d = get_debtor(TID, did)
    assert (d["next_reminder_date"], d["repeat_days"], d["reminder_method"], d["date_of_purchase"]) == \
        ("2027-01-05", 9, "auto", "2026-11-01")


def test_quotation_and_job_conversion_pass_the_choice_to_the_sale():
    import inspect
    from app.services import job_conversion, quotations
    assert "reminder" in inspect.signature(quotations.convert_to_sale).parameters
    assert "reminder" in inspect.signature(job_conversion.convert_job).parameters
    assert "reminder=reminder" in inspect.getsource(quotations.convert_to_sale)
    assert "reminder=reminder if payment_method == \"credit\"" in inspect.getsource(job_conversion.convert_job)


# ── Sending: one email per customer per day, schedules move only on success ─

def test_several_due_debts_of_one_customer_go_in_one_email(auto_on, outbox, clock):
    cid = customer("Combined Cole", "cole@x.test")
    a = debt("Combined Cole", "cole@x.test", 800, "2026-11-01", "2026-12-10", customer_id=cid)
    b = debt("Combined Cole", "cole@x.test", 300, "2026-11-15", "2026-12-21", customer_id=cid)
    later = debt("Combined Cole", "cole@x.test", 999, "2026-12-01", "2027-01-30", customer_id=cid)
    add_payment(TID, a, 200)                                                       # balance R600
    stranger = debt("Shared Inbox Sam", "cole@x.test", 450, "2026-11-01", "2026-12-01")   # same email, other person
    for did in (a, b, later, stranger):
        agree(did)
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    mails = emails_to(outbox, "cole@x.test")
    assert len(mails) == 2                                                         # Cole once, Sam once
    texts = sorted(body(m) for m in mails)
    cole = next(t for t in texts if "R 600.00" in t)
    assert "R 300.00" in cole and "R 900.00" in cole and "R 999.00" not in cole and "R 450.00" not in cole
    sam = next(t for t in texts if "R 450.00" in t)
    assert "R 600.00" not in sam and "R 300.00" not in sam
    assert get_debtor(TID, a)["next_reminder_date"] == "2027-01-04"                # sent day + 14
    assert get_debtor(TID, b)["next_reminder_date"] == "2027-01-04"
    assert get_debtor(TID, later)["next_reminder_date"] == "2027-01-30"            # not included, not moved
    auto.run_reminders(TID)
    assert len(emails_to(outbox, "cole@x.test")) == 2                              # never twice a day


def test_the_manual_preview_lists_every_included_debt(auto_on, outbox, clock):
    cid = customer("Preview Pia", "pia@x.test")
    a = debt("Preview Pia", "pia@x.test", 800, "2026-11-01", "2026-12-28", method="internal", customer_id=cid)
    b = debt("Preview Pia", "pia@x.test", 300, "2026-11-15", "2026-12-20", method="internal", customer_id=cid)
    none = debt("Preview Pia", "pia@x.test", 50, "2026-11-15", "2026-12-20", method="none", customer_id=cid)
    clock.set(MONDAY, "10:00")
    p = auto_on.get(f"/debtors/{a}/reminder-preview").json                       # early, by hand
    assert [d["id"] for d in p["debts"]] == [a, b] and p["total"] == "R 1,100.00"
    assert none not in [d["id"] for d in p["debts"]]
    r = auto_on.post(f"/debtors/{a}/send", json={"token": p["token"]}).json
    assert r["ok"]
    assert get_debtor(TID, a)["next_reminder_date"] == "2027-01-04"
    assert get_debtor(TID, b)["next_reminder_date"] == "2027-01-04"
    assert get_debtor(TID, none)["next_reminder_date"] == "2026-12-20"             # not included, not moved


def test_an_early_manual_reminder_does_not_move_other_not_due_debts(auto_on, outbox, clock):
    cid = customer("Early Eli", "eli@x.test")
    a = debt("Early Eli", "eli@x.test", 800, "2026-11-01", "2027-01-10", method="internal", customer_id=cid)
    b = debt("Early Eli", "eli@x.test", 300, "2026-11-15", "2027-01-20", method="internal", customer_id=cid)
    clock.set(MONDAY, "10:00")
    p = auto_on.get(f"/debtors/{a}/reminder-preview").json
    assert [d["id"] for d in p["debts"]] == [a]
    assert auto_on.post(f"/debtors/{a}/send", json={"token": p["token"]}).json["ok"]
    assert get_debtor(TID, a)["next_reminder_date"] == "2027-01-04"
    assert get_debtor(TID, b)["next_reminder_date"] == "2027-01-20"


def test_failed_and_uncertain_sends_never_move_the_schedule(auto_on, outbox, clock, monkeypatch):
    from app.services import delivery
    did = debt("Fail Fay", "fay@x.test", 500, "2026-11-01", "2026-12-14")
    agree(did)
    result = {"status": delivery.FAILED}
    monkeypatch.setattr(delivery, "smtp_send", lambda *a, **k: delivery.outcome(result["status"], "server said no"))
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert get_debtor(TID, did)["next_reminder_date"] == "2026-12-14"
    assert events(did, "email")[-1]["outcome"] == "failed"
    page = auto_on.get(f"/debtors/{did}/detail").get_data(as_text=True)
    assert "Failed — not sent" in page                                              # visible to the owner
    result["status"] = delivery.UNCERTAIN
    clock.set("2026-12-22", "09:05")
    auto.run_reminders(TID)
    assert get_debtor(TID, did)["next_reminder_date"] == "2026-12-14"
    clock.set("2026-12-23", "09:05")
    result["status"] = delivery.ACCEPTED
    auto.run_reminders(TID)                                                        # unsure: not resent by itself
    assert len([e for e in events(did, "email")]) == 2
    assert "may have been sent" in auto.reminder_problem(TID, get_debtor(TID, did), date(2026, 12, 23))


def test_remind_once_only_stops_after_success(auto_on, outbox, clock):
    did = debt("Once Ona", "ona@x.test", 500, "2026-11-01", "2026-12-21", repeat=0)
    agree(did)
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert len(emails_to(outbox, "ona@x.test")) == 1 and get_debtor(TID, did)["next_reminder_date"] is None
    for day in ("2026-12-22", "2027-01-05", "2027-02-01"):
        clock.set(day, "09:05"); auto.run_reminders(TID)
    assert len(emails_to(outbox, "ona@x.test")) == 1


def test_sunday_keeps_the_date_and_monday_sends_and_counts_from_monday(auto_on, outbox, clock):
    did = debt("Sunday Sue", "sue@x.test", 500, "2026-11-01", "2026-12-27")      # a Sunday
    agree(did)
    clock.set("2026-12-27", "09:05")
    auto.run_due(TID)
    assert not outbox.emails and get_debtor(TID, did)["next_reminder_date"] == "2026-12-27"
    clock.set("2026-12-28", "09:05")
    auto.run_due(TID)
    assert len(emails_to(outbox, "sue@x.test")) == 1
    assert get_debtor(TID, did)["next_reminder_date"] == "2027-01-11"              # Monday + 14


def test_outside_hours_and_global_off_send_nothing_and_keep_the_date(auto_on, outbox, clock):
    did = debt("Late Lee", "lee@x.test", 500, "2026-11-01", "2026-12-21")
    agree(did)
    clock.set(MONDAY, "18:30")
    auto.run_due(TID)
    assert not outbox.emails and get_debtor(TID, did)["next_reminder_date"] == "2026-12-21"
    save_setting(TID, "auto_reminders_enabled", "0")
    clock.set("2026-12-22", "09:05")
    auto.run_due(TID)
    assert not outbox.emails
    assert debtor_reminders.due_for_owner(TID, "2026-12-22")[0]["automatic"]["ready"] is False


def test_methods_decide_who_is_emailed(auto_on, outbox, clock):
    ids = {m: debt(f"{m.title()} Person", f"{m}@x.test", 100, "2026-11-01", "2026-12-15", method=m)
           for m in ("internal", "auto", "both", "none")}
    for did in ids.values():
        agree(did)
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert sorted(to for to, _ in outbox.emails) == ["auto@x.test", "both@x.test"]
    due = {r["id"] for r in debtor_reminders.due_for_owner(TID, MONDAY)} & set(ids.values())
    assert due == {ids["internal"]}                     # 'both' moved on after its email; 'none' never shown


def test_excluded_debts_and_balances(auto_on, outbox, clock):
    paused = debt("Paused Pat", "pat@x.test", 500, "2026-11-01", "2026-12-15")
    waived = debt("Waived Wyn", "wyn@x.test", 500, "2026-11-01", "2026-12-15")
    part = debt("Part Pam", "pam@x.test", 500, "2026-11-01", "2026-12-15")
    for did in (paused, waived, part):
        agree(did)
    auto_on.post(f"/debtors/{paused}/pause-reminders", data={"pause_kind": "indefinite"})
    waive_debt(TID, waived, 500, "bad_debt", "Customer left town", "owner", "waiver-key-41")
    waive_debt(TID, part, 150, "discount", "Loyal customer", "owner", "waiver-key-42")
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert [to for to, _ in outbox.emails] == ["pam@x.test"] and "R 350.00" in body(outbox.emails[0][1])
    assert get_debtor(TID, paused)["reminders_paused_until"] == "9999-12-31"
    assert paused not in {r["id"] for r in debtor_reminders.due_for_owner(TID, MONDAY)}


def test_withdrawn_consent_and_a_changed_email_stop_emails_at_once(auto_on, outbox, clock):
    a = debt("Withdraw Will", "will@x.test", 100, "2026-11-01", "2026-12-15")
    b = debt("Moved Mo", "mo@x.test", 100, "2026-11-01", "2026-12-15")
    agree(a); agree(b)
    auto_on.post(f"/debtors/{a}/consent", json={"action": "withdraw"})
    update_debtor(TID, b, email="mo-new@x.test")
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert not outbox.emails
    assert get_debtor(TID, a)["next_reminder_date"] == "2026-12-15"                # consent never moves dates


def test_manual_and_automatic_at_the_same_moment_send_once(auto_on, outbox, clock):
    did = debt("Race Ray", "ray@x.test", 100, "2026-11-01", "2026-12-15")
    agree(did)
    clock.set(MONDAY, "09:05")
    token = debtor_reminders.preview(TID, did)["token"]
    start = threading.Barrier(2)

    def automatic():
        start.wait(); auto.run_reminders(TID)

    def manual():
        start.wait(); debtor_reminders.send(TID, did, token=token)
    workers = [threading.Thread(target=automatic), threading.Thread(target=manual)]
    [w.start() for w in workers]; [w.join() for w in workers]
    assert len(emails_to(outbox, "ray@x.test")) == 1
    assert get_debtor(TID, did)["next_reminder_date"] == "2027-01-04"


# ── Remind me only, Mark as Reminded, Both ─────────────────────────────────

def test_mark_as_reminded_advances_remind_me_only(shop, outbox, clock):
    did = debt("Inside Ida", "ida@x.test", 100, "2026-11-01", "2026-12-15", method="internal", repeat=10)
    clock.set(MONDAY, "11:00")
    page = shop.get("/debtors/").get_data(as_text=True)
    assert 'id="remindersDue"' in page and "Mark as Reminded" in page and "Reschedule" in page
    assert "Payment reminders due" in shop.get("/").get_data(as_text=True)
    r = shop.post(f"/debtors/{did}/mark-reminded", json={}).json
    assert r["ok"] and r["advanced"] and get_debtor(TID, did)["next_reminder_date"] == "2026-12-31"
    assert events(did, "marked") and not outbox.emails
    assert did not in {x["id"] for x in debtor_reminders.due_for_owner(TID, MONDAY)}


def test_acknowledging_a_both_debt_does_not_skip_the_customer_email(auto_on, outbox, clock):
    did = debt("Both Bea", "bea@x.test", 100, "2026-11-01", "2026-12-21", method="both")
    agree(did)
    clock.set(MONDAY, "08:30")
    assert did in {x["id"] for x in debtor_reminders.due_for_owner(TID, MONDAY)}
    r = auto_on.post(f"/debtors/{did}/mark-reminded", json={}).json
    assert r["ok"] and not r["advanced"] and "still due" in r["msg"]
    assert get_debtor(TID, did)["next_reminder_date"] == "2026-12-21"
    assert did not in {x["id"] for x in debtor_reminders.due_for_owner(TID, MONDAY)}
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert len(emails_to(outbox, "bea@x.test")) == 1 and get_debtor(TID, did)["next_reminder_date"] == "2027-01-04"


def test_a_both_debt_that_cannot_be_emailed_is_marked_as_reminded_normally(shop, outbox, clock):
    did = debt("Both Bo", "bo@x.test", 100, "2026-11-01", "2026-12-21", method="both")     # no consent, auto off
    clock.set(MONDAY, "10:00")
    row = next(x for x in debtor_reminders.due_for_owner(TID, MONDAY) if x["id"] == did)
    assert row["automatic"]["ready"] is False
    r = shop.post(f"/debtors/{did}/mark-reminded", json={}).json
    assert r["advanced"] and get_debtor(TID, did)["next_reminder_date"] == "2027-01-04"


def test_debt_detail_reschedules_pauses_and_keeps_history(shop, clock):
    did = debt("Detail Dee", "dee@x.test", 100, "2026-11-01", "2026-12-15", method="internal")
    page = shop.get(f"/debtors/{did}/detail").get_data(as_text=True)
    assert 'id="paymentReminders"' in page and "Remind me only" in page
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    r = shop.post(f"/debtors/{did}/reminders", json={"rem_next_date": "2027-02-01", "rem_repeat": "once",
                                                     "rem_method": "both"}, headers={"X-CSRFToken": token})
    assert r.json["ok"]
    d = get_debtor(TID, did)
    assert (d["next_reminder_date"], d["repeat_days"], d["reminder_method"], d["date_of_purchase"]) == \
        ("2027-02-01", 0, "both", "2026-11-01")
    assert events(did, "schedule")
    bad = shop.post(f"/debtors/{did}/reminders", json={"rem_next_date": "2026-10-01"}, headers={"X-CSRFToken": token})
    assert bad.status_code == 400 and get_debtor(TID, did)["next_reminder_date"] == "2027-02-01"
    shop.post(f"/debtors/{did}/pause-reminders", data={"pause_kind": "indefinite", "csrf_token": token})
    assert "until you resume them" in shop.get(f"/debtors/{did}/detail").get_data(as_text=True)
    shop.post(f"/debtors/{did}/resume-reminders", data={"csrf_token": token})
    assert get_debtor(TID, did)["reminders_paused_until"] is None


# ── Wording ────────────────────────────────────────────────────────────────

def test_a_blank_business_name_is_left_out_not_invented(shop):
    from app.services.debt_notifier import _build_message
    save_setting(TID, "business_name", "")
    did = debt("Osman Test", "osman@x.test", 800, "2026-11-23", "2026-12-21")
    text = _build_message(TID, get_debtor(TID, did))
    assert "outstanding balance of R 800.00." in text and "with ." not in text and "Our Business" not in text
    assert text.rstrip().endswith("Thank you")
    assert debtor_reminders.preview(TID, did)["subject"] == "Payment Reminder"
    save_setting(TID, "business_name", "Test Tyres")
    assert "outstanding balance of R 800.00 with Test Tyres." in _build_message(TID, get_debtor(TID, did))


def test_the_old_batch_route_and_interval_helpers_are_gone(shop):
    import app.tenant_db as db
    assert shop.post("/settings/send-reminders").status_code == 404
    assert shop.post("/debtors/1/set-next-reminder").status_code == 404
    assert not hasattr(db, "set_custom_interval_reminder") and not hasattr(db, "set_default_reminder_mode")


# ── In Chrome, desktop and phone ───────────────────────────────────────────

@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 800}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_the_reminder_panel_in_a_browser(live, outbox, viewport):
    configure(); seed()
    cid = customer("Panel Pete", "pete@x.test")
    _product()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, viewport)
        page.goto(live["base"] + "/settings/")
        expect(page.locator("#reminderDefaults")).to_be_visible()
        page.locator("#defaultRepeat").select_option("custom")
        expect(page.locator("#defaultRepeatCustom")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1

        page.goto(live["base"] + "/debtors/add")
        panel = page.locator("[data-reminder-panel]")
        page.fill("#debtorPurchaseDate", "2026-12-01")
        panel.locator('[data-rp="first"]').select_option("date")
        panel.locator('[data-rp="first_date"]').fill("2026-11-01")
        expect(panel.locator(".rp-error")).to_contain_text("before the purchase date")
        panel.locator('[data-rp="first_date"]').fill("2026-12-27")
        panel.locator('[data-rp="method"]').select_option("auto")
        expect(panel.locator('[data-rp="preview"]')).to_contain_text("next sending day, Monday 28 Dec 2026")
        page.fill("#debtorEmail", "new@x.test")
        expect(panel.locator('[data-rp="consent_label"]')).to_be_visible()
        assert not panel.locator('[data-rp="consent"]').is_checked()
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1

        page.goto(live["base"] + "/pos/")
        expect(page.locator("#posReminder")).to_be_hidden()
        page.locator('.payment-method button[data-method="credit"]').click()
        expect(page.locator("#posReminder [data-reminder-panel]")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
        assert not errors, errors
        browser.close()


# ── Deployment day: records written by the previous release ────────────────

def _old_record(did, day, status):
    conn = get_conn(TID)
    conn.execute("""CREATE TABLE IF NOT EXISTS alert_dispatch (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL, alert_type TEXT, channel TEXT NOT NULL, status TEXT NOT NULL,
                    message TEXT, created_at TEXT, updated_at TEXT, UNIQUE(fingerprint, channel))""")
    conn.execute("""INSERT INTO alert_dispatch (fingerprint, alert_type, channel, status, created_at, updated_at)
                    VALUES (?, 'debtor_reminder', 'email', ?, datetime('now'), datetime('now'))""",
                 (f"debtor:{did}:{day}", status))
    conn.commit(); conn.close()


def test_an_old_release_send_today_blocks_the_whole_customer_email(auto_on, outbox, clock):
    cid = customer("Old Olga", "olga@x.test")
    a = debt("Old Olga", "olga@x.test", 800, "2026-11-01", "2026-12-10", customer_id=cid)
    b = debt("Old Olga", "olga@x.test", 300, "2026-11-15", "2026-12-21", customer_id=cid)
    agree(a); agree(b)
    _old_record(a, MONDAY, "sent")                     # the old release emailed debt a this morning
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert not emails_to(outbox, "olga@x.test")
    assert debtor_reminders.preview(TID, b)["today"] == "already_sent"
    assert debtor_reminders.send(TID, b)["status"] == "already_sent"
    assert get_debtor(TID, b)["next_reminder_date"] == "2026-12-21"


def test_an_old_release_unsure_send_today_needs_the_owner_to_confirm(auto_on, outbox, clock):
    did = debt("Unsure Ursula", "urs@x.test", 400, "2026-11-01", "2026-12-15")
    agree(did)
    _old_record(did, MONDAY, "uncertain")
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert not outbox.emails                                                      # never automatic
    p = debtor_reminders.preview(TID, did)
    assert p["today"] == "uncertain"
    assert debtor_reminders.send(TID, did, token=p["token"])["status"] == "already_uncertain"
    assert debtor_reminders.send(TID, did, token=p["token"], confirm_resend=True)["ok"]   # owner checked
    assert len(emails_to(outbox, "urs@x.test")) == 1


def test_an_old_release_unsure_send_on_an_earlier_day_still_blocks_automatic_resends(auto_on, outbox, clock):
    did = debt("Earlier Eve", "eve@x.test", 400, "2026-11-01", "2026-12-15", repeat=14)
    agree(did)
    _old_record(did, "2026-12-14", "sending")                                    # stopped part-way, never finished
    clock.set(MONDAY, "09:05")
    auto.run_reminders(TID)
    assert not outbox.emails
    assert "2026-12-14 may have been sent" in auto.reminder_problem(TID, get_debtor(TID, did), date(2026, 12, 21))
    assert auto.reminder_problem(TID, get_debtor(TID, did), date(2026, 12, 28)) is None   # after its repeat
