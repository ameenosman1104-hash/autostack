"""End to end on a representative shop database built by the previous live release (468d3cf).

tests/fixtures/make_live_468d3cf_db.py ran the old code to create tests/fixtures/live_468d3cf/tenants/10.db and to
record what the old release calculates (expected.json). This test copies that database into a throwaway folder,
starts the new app on it (which runs the migration), and checks dates, cadence, money, consent, alert schedules and
email readiness against the old release, then walks through the new reminder workflows.

Mocked delivery only: the real Gmail code path runs up to the final API call, which is replaced; SMTP is blocked."""
import base64
import email
import json
import shutil
import smtplib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "live_468d3cf"
TEST_KEY = "KyF101S-5mRvIoDSIRCMNmMnoMCju9J3Kufin7i8pVU="          # test-only key used to build the fixture
SAST = timezone(timedelta(hours=2))
TID = 10


@pytest.fixture
def expected():
    return json.loads((FIXTURE / "expected.json").read_text())


@pytest.fixture
def clock(monkeypatch):
    from app.services import shop_time

    class Clock:
        now = datetime(2026, 12, 21, 7, 30, tzinfo=SAST)

        def set(self, day, hhmm):
            h, m = (int(x) for x in hhmm.split(":"))
            self.now = datetime.fromisoformat(day).replace(hour=h, minute=m, tzinfo=SAST)
    c = Clock()
    monkeypatch.setattr(shop_time, "utc_now", lambda: c.now.astimezone(timezone.utc))
    return c


@pytest.fixture
def sent(monkeypatch):
    from app.services import delivery
    box = []

    def no_smtp(*a, **k):
        raise AssertionError("SMTP must not be used in this test")
    monkeypatch.setattr(smtplib, "SMTP", no_smtp)
    monkeypatch.setattr(delivery, "_gmail_credentials", lambda tid: (object(), None))
    monkeypatch.setattr(delivery, "gmail_send_raw",
                        lambda creds, raw: box.append(email.message_from_bytes(base64.urlsafe_b64decode(raw))))
    return box


@pytest.fixture
def shop(tmp_path, monkeypatch, clock, sent):
    shutil.copytree(FIXTURE / "tenants", tmp_path / "tenants")
    monkeypatch.setenv("AUTOSTACK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOSTACK_ENV", "test")
    monkeypatch.setenv("AUTOSTACK_ENCRYPTION_KEY", TEST_KEY)
    monkeypatch.delenv("RENDER", raising=False)
    import app.main_db as main_db
    monkeypatch.setattr(main_db, "MAIN_DB", str(tmp_path / "main.db"))
    monkeypatch.setattr("app.services.auto_sync.start_background_sync", lambda app: None)
    from app import create_app
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    conn = main_db.get_conn()
    conn.execute("INSERT INTO tenants (id, business_name, username, password_hash) VALUES (?, 'Osman Tyres', 'owner', 'x')",
                 (TID,))
    conn.commit(); conn.close()
    client = app.test_client()
    with client.session_transaction() as s:
        s["_user_id"] = str(TID); s["_fresh"] = True
    return {"client": client, "path": tmp_path / "tenants" / f"{TID}.db", "dir": tmp_path}


def text(message):
    part = message.get_payload()[0] if message.is_multipart() else message
    return part.get_payload(decode=True).decode()


def to(message):
    return message["To"]


def test_migration_preserves_dates_cadence_money_consent_alerts_and_gmail(shop, expected):
    from app import db_migrations
    from app.services import auto_notifications as auto, consent, delivery, reminder_schedule as rs
    from app.tenant_db import get_conn, get_debtor, save_setting
    assert not (shop["dir"] / "tenants" / ".backups").exists()
    conn = get_conn(TID)                                                # first connection runs the migration
    settings = {k: v for k, v in conn.execute("SELECT key, value FROM settings")}
    conn.close()
    assert list((shop["dir"] / "tenants" / ".backups").glob("*")), "a verified backup is taken first"
    gap = expected["auto_gap"]
    for key, old in expected["debts"].items():
        d = get_debtor(TID, expected["ids"][key])
        assert d["reminder_method"] is None and rs.method_of(d) == "both", key       # "as before"
        assert rs.next_of(TID, d) == old["next"], key                                # same next date
        for field, col in [("amount_owed", "amount_owed"), ("total_paid", "total_paid_to_date"),
                           ("total_waived", "total_waived"), ("status", "status"), ("is_paid", "is_paid"),
                           ("paused", "reminders_paused_until"), ("purchase", "date_of_purchase"),
                           ("method", "notify_method")]:
            assert d[col] == old[field], (key, field)                                # nothing else touched
        # Automatic eligibility today is exactly what the old release decided.
        assert (auto.reminder_problem(TID, d, date(2026, 12, 21)) is None) == old["eligible_today"], key
        # Cadence: never more frequent than before; automatic emails exactly as frequent as before.
        if old.get("auto_cadence") is None and old.get("owner_cadence") is None:
            continue
        repeat = rs.repeat_of(TID, d)
        natural = max(old["owner_cadence"] or 0, gap)
        assert repeat == natural, (key, repeat, natural)
        if old["auto_cadence"] and key not in ("paused", "unsure_before"):   # those include the pause / unsure wait
            assert repeat == old["auto_cadence"], (key, repeat, old["auto_cadence"])
        assert repeat >= (old["owner_cadence"] or 0), key
    for key in ("default_due", "manual_osman", "custom_7"):
        d = get_debtor(TID, expected["ids"][key])
        assert consent.has_consent(TID, d, "email", d["email"]), key                 # consent kept
    # Settings: nothing changed or added except the migration's own completion flag.
    added = {k: v for k, v in settings.items() if k not in expected["settings"]}
    assert added == {db_migrations.UNIFIED_REMINDERS_FLAG: "1"}
    assert {k: settings[k] for k in expected["settings"]} == expected["settings"]
    assert rs.defaults(TID)["method"] == "internal"                                    # new debts: Remind me only
    # Business alert schedules and Gmail readiness are exactly as before.
    assert {k: auto.alert_schedule(TID, k) for k in auto.ALERT_KINDS} == expected["alerts"]
    assert auto.alert_requirement(TID) == expected["alert_problem"] is None
    assert auto.reminder_requirement(TID) == expected["reminder_problem"] is None
    assert delivery.email_sender_problem(TID) == expected["email_problem"] is None
    assert delivery.gmail_address(TID) == expected["gmail_address"]
    old_cfg = {k: v for k, v in expected["reminder_settings"].items() if k != "repeat_days"}
    assert auto.reminder_schedule(TID) == old_cfg
    # Running again changes nothing; changing the defaults moves no existing debt.
    snapshot = shop["path"].read_bytes()
    get_conn(TID).close()
    assert shop["path"].read_bytes() == snapshot
    before = {k: get_debtor(TID, i)["next_reminder_date"] for k, i in expected["ids"].items()}
    page = shop["client"].post("/settings/", data={"default_reminder_days": "60", "reminder_repeat_days": "0",
                                                   "reminder_default_method": "both"}, follow_redirects=True)
    assert "Settings saved" in page.get_data(as_text=True)
    assert {k: get_debtor(TID, i)["next_reminder_date"] for k, i in expected["ids"].items()} == before
    assert {k: rs.repeat_of(TID, get_debtor(TID, i)) for k, i in expected["ids"].items()
            if expected["debts"][k].get("owner_cadence")} == \
        {k: max(expected["debts"][k]["owner_cadence"], gap) for k in expected["ids"]
         if expected["debts"][k].get("owner_cadence")}


def test_the_full_reminder_workflow_on_the_migrated_shop(shop, expected, clock, sent):
    from app.services import auto_notifications as auto, consent, debtor_reminders
    from app.tenant_db import get_conn, get_debtor
    client, ids = shop["client"], expected["ids"]
    conn = get_conn(TID)
    pid = conn.execute("""INSERT INTO products (code, name, category, current_stock, reorder_level, selling_price,
                          last_cost_price) VALUES ('T1', 'Tyre 195/65R15', 'Tyres', 20, 2, 1200, 700)""").lastrowid
    new_cust = conn.execute("INSERT INTO customers (name, email) VALUES ('New Nandi', 'nandi@x.test')").lastrowid
    conn.commit(); conn.close()

    def credit_sale(key, customer, reminder):
        r = client.post("/pos/complete", json={"idempotency_key": key, "customer_id": customer, "discount": 0,
                                               "items": [{"type": "product", "id": pid, "quantity": 1}],
                                               "payment_method": "credit", "reminder": reminder})
        assert r.status_code == 200, r.json
        conn = get_conn(TID)
        did = conn.execute("SELECT id FROM debtors WHERE customer_id=? ORDER BY id DESC LIMIT 1", (customer,)).fetchone()[0]
        conn.close()
        return get_debtor(TID, did)

    # 1. POS credit sale with the business defaults: Remind me only, 21 days, repeat 21, no consent assumed.
    d = credit_sale("e2e-1", new_cust, {})
    assert (d["reminder_method"], d["next_reminder_date"], d["repeat_days"]) == ("internal", "2027-01-11", 21)
    assert not consent.current(TID, d)
    # 2+3+4. Credit sale with a specific first date, a custom repeat and the customer's consent.
    d = credit_sale("e2e-2", new_cust, {"rem_first": "date", "rem_first_date": "2027-01-04", "rem_repeat": "custom",
                                        "rem_repeat_days": "10", "rem_method": "auto", "rem_consent": True})
    assert (d["reminder_method"], d["next_reminder_date"], d["repeat_days"]) == ("auto", "2027-01-04", 10)
    assert consent.has_consent(TID, d, "email", "nandi@x.test")
    # 5. Reschedule an existing (migrated) debt without touching its purchase date: Osman's test for today.
    osman = ids["manual_osman"]
    r = client.post(f"/debtors/{osman}/reminders", json={"rem_next_date": "2026-12-21"})
    assert r.json["ok"]
    d = get_debtor(TID, osman)
    assert (d["next_reminder_date"], d["date_of_purchase"], d["reminder_method"]) == ("2026-12-21", "2026-11-23", None)
    # Deployment day: Tess was emailed by the old release this morning. Rescheduled to today, she is not emailed
    # again, by hand or automatically.
    client.post(f"/debtors/{ids['sent_today']}/reminders", json={"rem_next_date": "2026-12-21"})
    assert debtor_reminders.preview(TID, ids["sent_today"])["today"] == "already_sent"
    assert client.post(f"/debtors/{ids['sent_today']}/send", json={}).json["status"] == "already_sent"
    # 6. Automatic run at 10:05 (the shop's time): one email per customer, combined where it should be.
    clock.set("2026-12-21", "10:05")
    auto.run_due(TID)
    by_to = {}
    for m in sent:
        by_to.setdefault(to(m), []).append(text(m))
    assert set(by_to) == {"cole@x.test", "osman@x.test", "ivy@x.test", "lou@x.test", "rae@x.test", "pam@x.test",
                          "wes@x.test"}
    assert "tess@x.test" not in by_to and "uma@x.test" not in by_to                  # sent / unsure earlier
    cole = next(t for t in by_to["cole@x.test"] if "R 800.00" in t)
    assert "R 300.00" in cole and "R 1,100.00" in cole and "R 450.00" not in cole      # Cole's two debts
    sam = next(t for t in by_to["cole@x.test"] if "R 450.00" in t)
    assert "R 800.00" not in sam and "Shared Sam" in sam                               # same inbox, separate email
    assert len(by_to["cole@x.test"]) == 2
    assert "R 600.00" in by_to["pam@x.test"][0] and "R 750.00" in by_to["wes@x.test"][0]   # payments and waivers
    assert "with Osman Tyres" in by_to["osman@x.test"][0]
    nxt = {k: get_debtor(TID, ids[k])["next_reminder_date"] for k in ids}
    assert nxt["default_due"] == nxt["default_second"] == "2027-01-11"                 # 21 Dec + 21
    assert nxt["custom_7"] == "2027-01-04" and nxt["manual_osman"] == "2027-01-04"     # + 14 (old automatic gap)
    assert nxt["custom_42"] == "2027-02-01"                                            # + 42
    assert nxt["sent_today"] == "2026-12-21" and nxt["unsure_before"] == expected["debts"]["unsure_before"]["next"]
    count = len(sent)
    clock.set("2026-12-21", "11:00"); auto.run_due(TID); auto.run_reminders(TID)
    assert len(sent) == count                                                          # nothing twice
    # Owner's list: Remind me only debts and those that cannot be emailed, with Mark as Reminded working.
    due = {r["id"]: r for r in debtor_reminders.due_for_owner(TID, "2026-12-21")}
    assert ids["unsure_before"] in due and ids["whatsapp"] in due and ids["paused"] not in due
    r = client.post(f"/debtors/{ids['whatsapp']}/mark-reminded", json={}).json
    assert r["advanced"] and get_debtor(TID, ids["whatsapp"])["next_reminder_date"] == "2027-01-11"
    # Business alerts still on their own schedule; Gmail readiness unchanged.
    assert {k: auto.alert_schedule(TID, k) for k in auto.ALERT_KINDS} == expected["alerts"]
    from app.services import delivery
    assert delivery.email_sender_problem(TID) is None and delivery.gmail_address(TID) == "shop@gmail.test"
