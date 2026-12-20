"""Build a representative shop database with the PREVIOUS live release (468d3cf) and record what that release
calculates, so the unified-reminders migration can be checked against the real old structure and rules.

Usage (from any folder):  python make_live_468d3cf_db.py <checkout of 468d3cf> <output folder>

Everything is local and fake: test addresses, a test encryption key, no network. Output:
  <out>/tenants/10.db   the shop database exactly as the old release leaves it
  <out>/expected.json   old next reminder dates, old automatic cadence, alert schedules and email readiness
"""
import json
import os
import shutil
import sys
from datetime import date, datetime, timedelta, timezone

OLD, OUT = sys.argv[1], sys.argv[2]
shutil.rmtree(OUT, ignore_errors=True)
os.makedirs(OUT)
os.environ["AUTOSTACK_DATA_DIR"] = OUT
os.environ["AUTOSTACK_ENV"] = "test"
os.environ["AUTOSTACK_ENCRYPTION_KEY"] = "KyF101S-5mRvIoDSIRCMNmMnoMCju9J3Kufin7i8pVU="   # test-only key
sys.path.insert(0, OLD)

from app.services import shop_time  # noqa: E402

TODAY = date(2026, 12, 21)                                    # Monday, the day of the planned live test
NOW = datetime(2026, 12, 21, 7, 30, tzinfo=timezone(timedelta(hours=2)))
shop_time.utc_now = lambda: NOW.astimezone(timezone.utc)

import app.tenant_db as db  # noqa: E402
from app.services import auto_notifications as auto, consent, delivery  # noqa: E402
from app import gmail_oauth  # noqa: E402

assert not hasattr(db, "reminder_events"), "run this with the OLD release"
TID = 10
db.init_tenant_db(TID)
for key, value in {"business_name": "Osman Tyres", "default_reminder_days": "21", "notification_method": "email",
                   "email_sender": "shop@shop.test", "email_password": "test-app-password",
                   "email_recipients": "owner@shop.test", "auto_reminders_enabled": "1",
                   "auto_reminders_time": "10:00", "auto_reminders_repeat_days": "14",
                   "auto_reminders_daily_limit": "20", "auto_alert_low_stock_enabled": "1",
                   "auto_alert_low_stock_frequency": "weekly", "auto_alert_low_stock_weekday": "1",
                   "auto_alert_low_stock_time": "07:30", "auto_alert_daily_sales_enabled": "1",
                   "auto_alert_daily_sales_frequency": "daily", "auto_alert_daily_sales_time": "19:00"}.items():
    db.save_setting(TID, key, value)
gmail_oauth.save_gmail_token(TID, "shop@gmail.test", "test-access", "test-refresh", 3600)
auto.record_successful_test(TID, "email")                     # the shop passed its test with these details

conn = db.get_conn(TID)
cust = {}
for name, mail in [("Combined Cole", "cole@x.test"), ("Shared Sam", "cole@x.test"), ("Osman Test", "osman@x.test")]:
    cust[name] = conn.execute("INSERT INTO customers (name, email) VALUES (?,?)", (name, mail)).lastrowid
conn.commit(); conn.close()


def add(name, email, amount, bought, customer=None, notify="email", **extra):
    did = db.add_debtor(TID, name, "+27 82 000 0000", email, amount, bought, notify, 14, "", customer_id=customer)
    if extra:
        db.update_debtor(TID, did, **extra)
    return did


ids = {
    "default_due": add("Combined Cole", "cole@x.test", 800, "2026-11-20", cust["Combined Cole"]),
    "default_second": add("Combined Cole", "cole@x.test", 300, "2026-11-25", cust["Combined Cole"]),
    "shared_email": add("Shared Sam", "cole@x.test", 450, "2026-11-01", cust["Shared Sam"]),
    "manual_osman": add("Osman Test", "osman@x.test", 800, "2026-11-23", cust["Osman Test"],
                        reminder_mode="manual", next_reminder_date="2027-01-13"),
    "custom_7": add("Interval Ivy", "ivy@x.test", 600, "2026-10-01"),
    "custom_42": add("Long Lou", "lou@x.test", 600, "2026-10-01"),
    "reminded_before": add("Rolled Rae", "rae@x.test", 500, "2026-09-01", last_reminded="2026-10-20"),
    "paused": add("Paused Pat", "pat@x.test", 500, "2026-10-01", reminders_paused_until="2027-01-31"),
    "part_paid": add("Part Pam", "pam@x.test", 1000, "2026-10-15"),
    "waived_part": add("Waived Wes", "wes@x.test", 1000, "2026-10-15"),
    "written_off": add("Gone Gus", "gus@x.test", 400, "2026-08-01"),
    "cancelled": add("Twice Tim", "tim@x.test", 400, "2026-10-01"),
    "paid": add("Paid Paul", "paul@x.test", 300, "2026-10-01"),
    "whatsapp": add("Phone Phil", "", 700, "2026-10-01", notify="whatsapp"),
    "bad_date": add("Undated Una", "una@x.test", 200, "2026-10-01"),
    "sent_today": add("Today Tess", "tess@x.test", 250, "2026-10-01"),
    "unsure_before": add("Unsure Uma", "uma@x.test", 250, "2026-10-01"),
}
db.set_custom_interval_reminder(TID, ids["custom_7"], 7)
db.set_custom_interval_reminder(TID, ids["custom_42"], 42)
db.add_payment(TID, ids["part_paid"], 400, recorded_by="owner")
db.waive_debt(TID, ids["waived_part"], 250, "discount", "Loyal customer", "owner", "waiver-key-50")
db.waive_debt(TID, ids["written_off"], 400, "bad_debt", "Customer left town", "owner", "waiver-key-51")
db.cancel_debtor(TID, ids["cancelled"], "Entered twice", "owner")
db.add_payment(TID, ids["paid"], 300, recorded_by="owner")
conn = db.get_conn(TID)
conn.execute("UPDATE debtors SET date_of_purchase='not-a-date' WHERE id=?", (ids["bad_date"],))
conn.commit(); conn.close()
for key in ("default_due", "default_second", "shared_email", "manual_osman", "custom_7", "custom_42",
            "reminded_before", "paused", "part_paid", "waived_part", "sent_today", "unsure_before"):
    d = db.get_debtor(TID, ids[key])
    consent.record(TID, d, "email", "given", d["email"], "owner")
for key in ids:
    try:
        db.calculate_next_reminder(TID, ids[key])
    except Exception:
        pass

# Reminders the old release recorded: one accepted today (before the update), one unsure on 10 December.
from app.services import shop_alerts  # noqa: E402
claimed, _ = shop_alerts._claim(TID, f"debtor:{ids['sent_today']}:2026-12-21", "debtor_reminder", ["email"],
                                window=None, allow_after_uncertain=False)
shop_alerts._finish(TID, claimed["email"], delivery.ACCEPTED, "Accepted by the email service.")
db.update_debtor(TID, ids["sent_today"], last_reminded="2026-12-21")
db.calculate_next_reminder(TID, ids["sent_today"])
claimed, _ = shop_alerts._claim(TID, f"debtor:{ids['unsure_before']}:2026-12-10", "debtor_reminder", ["email"],
                                window=None, allow_after_uncertain=False)
shop_alerts._finish(TID, claimed["email"], delivery.UNCERTAIN, "Connection lost while sending.")
conn = db.get_conn(TID)
conn.execute("""INSERT INTO scheduled_sends (job, slot, status, claimed_at_utc, detail)
                VALUES (?, '2026-12-10', 'uncertain', '2026-12-10 08:00:00', 'lost')""",
             (f"reminder:{ids['unsure_before']}",))
conn.commit(); conn.close()

# ── What the old release calculates ────────────────────────────────────────
default_days = db.get_setting(TID, "default_reminder_days", "28")
gap = auto.reminder_schedule(TID)["repeat_days"]
expected = {"ids": ids, "debts": {}, "auto_gap": gap}
for key, did in ids.items():
    d = db.get_debtor(TID, did)
    try:
        nxt = db.reminder_date(d, default_days)
    except Exception:
        nxt = None
    row = {"next": nxt, "status": d["status"], "is_paid": d["is_paid"], "amount_owed": d["amount_owed"],
           "total_paid": d.get("total_paid_to_date"), "total_waived": d.get("total_waived"),
           "paused": d["reminders_paused_until"], "purchase": d["date_of_purchase"], "method": d["notify_method"],
           "eligible_today": auto.reminder_problem(TID, d, TODAY, gap) is None}
    # Old cadence: after a successful automatic email on the due date, the first later day the old release would
    # email again, and the next date it would show the owner.
    if nxt and d["status"] not in ("CANCELLED", "WRITTEN_OFF") and not d["is_paid"]:
        due = date.fromisoformat(nxt)
        after = dict(d, last_reminded=nxt)
        shown = db.reminder_date(after, default_days)
        row["owner_cadence"] = (date.fromisoformat(shown) - due).days if shown and shown > nxt else None
        cadence = None
        for n in range(1, 400):
            day = due + timedelta(days=n)
            if d["reminders_paused_until"] and str(d["reminders_paused_until"]) >= day.isoformat():
                continue
            if auto.reminder_problem(TID, after, day, gap) is None:
                cadence = n
                break
        row["auto_cadence"] = cadence
    expected["debts"][key] = row
expected["alerts"] = {k: auto.alert_schedule(TID, k) for k in auto.ALERT_KINDS}
expected["alert_problem"] = auto.alert_requirement(TID)
expected["reminder_problem"] = auto.reminder_requirement(TID)
expected["email_problem"] = delivery.email_sender_problem(TID)
expected["gmail_address"] = delivery.gmail_address(TID)
expected["reminder_settings"] = auto.reminder_schedule(TID)
conn = db.get_conn(TID)
expected["settings"] = {k: v for k, v in conn.execute("SELECT key, value FROM settings")}
expected["schema_version"] = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
conn.close()
with open(os.path.join(OUT, "expected.json"), "w") as f:
    json.dump(expected, f, indent=1, sort_keys=True, default=str)
print("built", os.path.join(OUT, "tenants", "10.db"))
