"""Debt waivers: part or all of an outstanding debt can be forgiven (a voluntary discount or a bad debt), with the
user's password, a waiver type, a reason and explicit confirmation. A waiver is never a payment: it does not touch
payments, the cash-up, invoices or stock, and it is kept permanently.
"""
import os
import sqlite3
import threading
from uuid import uuid4

import pytest

from app.tenant_db import (DebtWaiverRefused, add_debtor, add_payment, customer_total_outstanding, get_conn,
                           get_debtor, get_debtors_needing_reminders, get_stats, outstanding_balance, update_debtor,
                           waive_debt)
from tests.test_debtor_deletion_safety import (PASSWORD, _update_from_file, _wizard_import, client,  # noqa: F401
                                               credit_sale_debtor, everything, rows, shop)


def waive(client, did, amount, waiver_type="discount", **form):
    data = {"amount": str(amount), "waiver_type": waiver_type, "reason": "Goodwill for a loyal customer",
            "password": PASSWORD, "confirm": "1", "request_key": uuid4().hex}
    data.update(form)
    return client.post(f"/debtors/{did}/waive", data={k: v for k, v in data.items() if v is not None},
                       follow_redirects=True)


def waivers(tid):
    return rows(tid, "SELECT * FROM debt_waivers ORDER BY id")


def snapshot(tid):
    """Everything a waiver must leave alone: payments, invoices, invoice lines, stock and the cash-up."""
    from app.services import cashup
    from app.services.shop_time import business_date_for
    return {"payments": rows(tid, "SELECT * FROM payment_history ORDER BY id"),
            "invoices": rows(tid, "SELECT * FROM invoices ORDER BY id"),
            "lines": rows(tid, "SELECT * FROM invoice_items ORDER BY id"),
            "stock": rows(tid, "SELECT id, current_stock FROM products ORDER BY id"),
            "stock_history": rows(tid, "SELECT * FROM stock_history ORDER BY id"),
            "cashup": cashup.day_summary(tid, business_date_for())}


# ── The worked example ─────────────────────────────────────────────────────

def test_example_2000_debt_500_paid_1500_waived(shop, client):
    tid = shop["tid"]
    did = add_debtor(tid, "Example Customer", "", "", 2000, "2026-11-01", "email", 28, "")
    add_payment(tid, did, 500, payment_method="cash")
    before = snapshot(tid)
    owed_before = get_stats(tid)["total_owed"]

    page = waive(client, did, "1500.00").get_data(as_text=True)
    assert "R 1500.00 waived (voluntary discount)" in page and "closed as waived" in page

    d = get_debtor(tid, did)
    assert (d["amount_owed"], d["total_paid_to_date"], d["total_waived"]) == (2000, 500, 1500)
    assert outstanding_balance(d) == 0 and d["status"] == "WRITTEN_OFF" and d["is_paid"] == 1
    assert snapshot(tid) == before                                   # money received stays R500; no cash-up change
    assert get_stats(tid)["total_owed"] == pytest.approx(owed_before - 1500)
    [w] = waivers(tid)
    assert (w["amount"], w["waiver_type"], w["waived_by"], w["balance_before"], w["balance_after"]) == \
        (1500, "discount", shop["username"], 1500, 0)
    assert w["reason"] == "Goodwill for a loyal customer" and w["business_date"] and w["waived_at_utc"]

    detail = client.get(f"/debtors/{did}/detail").get_data(as_text=True)
    figures = detail.split('id="debtFigures"')[1].split("</div>\n</div>")[0]
    for label, value in (("original", "2000.00"), ("paid", "500.00"), ("waived", "1500.00"), ("outstanding", "0.00")):
        assert f'data-figure="{label}">R {value}' in figures, label
    assert 'id="statusWaived"' in detail and 'id="waiverHistory"' in detail and 'id="waiveDebtForm"' not in detail
    assert 'onclick="showPaymentModal()"' not in detail

    from app.services.print_documents import debtor_statement
    s = debtor_statement(tid, did)
    assert (s["charged"], s["paid"], s["waived"], s["outstanding"]) == (2000, 500, 1500, 0)
    assert s["entries"][-1]["waived"] == 1500 and s["entries"][-1]["payment"] is None
    assert not any(e["description"] == "Marked as paid" for e in s["entries"])

    assert "Example Customer" in client.get("/debtors/waived").get_data(as_text=True)
    assert "Example Customer" not in client.get("/debtors/paid").get_data(as_text=True)
    assert "Example Customer" not in client.get("/debtors/").get_data(as_text=True)
    assert did not in [x["id"] for x in get_debtors_needing_reminders(tid)]


# ── Partial waivers, POS-linked debts, paying the rest ────────────────────

def test_partial_bad_debt_on_a_pos_sale_then_the_rest_is_paid(shop, client):
    from app.services.debt_notifier import _build_message
    from app.services.print_documents import invoice_document
    tid = shop["tid"]
    did = credit_sale_debtor(tid)                                    # POS credit sale of R100
    conn = get_conn(tid)
    cid = conn.execute("SELECT customer_id FROM debtors WHERE id=?", (did,)).fetchone()[0]
    conn.close()
    invoice_id = rows(tid, "SELECT id FROM invoices WHERE debtor_id=?", did)[0]["id"]
    before = snapshot(tid)

    waive(client, did, "30", "bad_debt", reason="Customer disputes part of the fitment")
    d = get_debtor(tid, did)
    assert outstanding_balance(d) == 70 and d["is_paid"] == 0 and d["status"] == "DUE"
    assert snapshot(tid) == before                                   # invoice, lines, stock, payments, cash-up
    assert waivers(tid)[0]["invoice_id"] == invoice_id
    assert customer_total_outstanding(tid, cid) == 70
    assert "R 70.00" in _build_message(tid, d)                       # reminders ask for what is still owed
    doc = invoice_document(tid, invoice_id)
    assert doc["waived"] == 30 and doc["balance"] == 70 and doc["payment_label"] == "NOT PAID - ON ACCOUNT"
    listing = client.get("/debtors/").get_data(as_text=True)
    assert 'data-status="part-waived">R 30.00 waived' in listing

    add_payment(tid, did, 70, payment_method="card")
    d = get_debtor(tid, did)
    assert d["status"] == "PAID" and d["is_paid"] == 1 and d["total_waived"] == 30 and d["total_paid_to_date"] == 70
    doc = invoice_document(tid, invoice_id)
    assert doc["paid"] is False and doc["payment_label"] == "SETTLED - 70.00 PAID, 30.00 WAIVED"
    paid_tab = client.get("/debtors/paid").get_data(as_text=True)
    assert 'data-status="paid-part-waived">PAID · PART WAIVED' in paid_tab
    profile = client.get(f"/customers/{cid}").get_data(as_text=True)
    assert "Settled · part waived" in profile and 'data-figure="waived">R 30.00' in profile


def test_a_fully_paid_debt_is_still_plain_paid(shop, client):
    tid = shop["tid"]
    add_payment(tid, shop["paid"], 300, payment_method="cash")
    page = client.get("/debtors/paid").get_data(as_text=True)
    assert "Has Payments" in page and "PART WAIVED" not in page and 'data-status="waived"' not in page


def test_several_partial_waivers_add_up_and_cannot_exceed_the_balance(shop, client):
    tid, did = shop["tid"], shop["paid"]                             # R500 owed, R200 paid
    waive(client, did, "100")
    waive(client, did, "50.55", "bad_debt")
    d = get_debtor(tid, did)
    assert d["total_waived"] == pytest.approx(150.55) and outstanding_balance(d) == pytest.approx(149.45)
    before = everything(tid), waivers(tid)
    page = waive(client, did, "149.46").get_data(as_text=True)
    assert "more than the outstanding balance (R 149.45)" in page
    assert (everything(tid), waivers(tid)) == before
    with pytest.raises(ValueError, match="exceeds"):
        add_payment(tid, did, 149.46)
    add_payment(tid, did, 149.45)
    assert get_debtor(tid, did)["status"] == "PAID"


# ── Refusals change nothing ───────────────────────────────────────────────

@pytest.mark.parametrize("change, message", [
    ({"password": "wrong-password"}, "The password is incorrect"),
    ({"password": None}, "The password is incorrect"),
    ({"confirm": None}, "Tick the confirmation box"),
    ({"reason": "  "}, "Enter a reason"),
    ({"waiver_type": "gift"}, "voluntary discount or a bad debt"),
    ({"waiver_type": None}, "voluntary discount or a bad debt"),
    ({"amount": "0"}, "greater than zero"),
    ({"amount": "-5"}, "greater than zero"),
    ({"amount": "abc"}, "Enter the amount"),
    ({"amount": "10.005"}, "two decimal places"),
    ({"amount": "300.01"}, "more than the outstanding balance"),
    ({"request_key": ""}, "Reload the page"),
])
def test_waiving_needs_everything_and_refusals_change_nothing(shop, client, change, message):
    tid = shop["tid"]
    before = everything(tid)
    page = waive(client, shop["plain"], change.pop("amount", "100"), **change).get_data(as_text=True)
    assert message in page
    assert everything(tid) == before and waivers(tid) == []


def test_closed_and_cancelled_debts_cannot_be_waived(shop, client):
    from tests.test_debtor_deletion_safety import cancel
    tid = shop["tid"]
    add_payment(tid, shop["paid"], 300)
    assert "already closed" in waive(client, shop["paid"], "1").get_data(as_text=True)
    cancel(client, shop["plain"])
    assert "was cancelled" in waive(client, shop["plain"], "1").get_data(as_text=True)
    assert waivers(tid) == []


def test_a_waived_debt_cannot_be_cancelled(shop, client):
    from tests.test_debtor_deletion_safety import cancel
    waive(client, shop["plain"], "100")
    detail = client.get(f"/debtors/{shop['plain']}/detail").get_data(as_text=True)
    assert "Part of this debt was waived, so it cannot be cancelled" in detail
    assert "Debt not cancelled" in cancel(client, shop["plain"]).get_data(as_text=True)
    assert get_debtor(shop["tid"], shop["plain"])["status"] != "CANCELLED"


def test_the_same_form_submitted_twice_waives_once(shop, client):
    tid, key = shop["tid"], uuid4().hex
    waive(client, shop["plain"], "100", request_key=key)
    page = waive(client, shop["plain"], "100", request_key=key).get_data(as_text=True)
    assert "already recorded" in page
    assert len(waivers(tid)) == 1 and outstanding_balance(get_debtor(tid, shop["plain"])) == 200
    page = waive(client, shop["plain"], "50", request_key=key).get_data(as_text=True)
    assert "already used for another waiver" in page and len(waivers(tid)) == 1


def test_waive_route_requires_sign_in_and_csrf(shop):
    from app import create_app
    app = create_app()
    app.config.update(TESTING=True)
    anonymous = app.test_client()
    response = anonymous.post(f"/debtors/{shop['plain']}/waive", data={"amount": "1"})
    assert response.status_code == 400                               # no CSRF token
    app.config.update(WTF_CSRF_ENABLED=False)
    response = app.test_client().post(f"/debtors/{shop['plain']}/waive", data={"amount": "1"})
    assert response.status_code in (302, 401) and waivers(shop["tid"]) == []


# ── Simultaneous payment and waiver ───────────────────────────────────────

def _race(*calls):
    barrier, results = threading.Barrier(len(calls)), []

    def run(fn):
        barrier.wait()
        try:
            fn()
            results.append("ok")
        except ValueError as exc:
            results.append(type(exc).__name__)
    threads = [threading.Thread(target=run, args=(fn,)) for fn in calls]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return results


@pytest.mark.parametrize("attempt", range(4))
def test_a_payment_and_a_waiver_at_the_same_moment_never_exceed_the_debt(shop, attempt):
    tid = shop["tid"]
    did = add_debtor(tid, f"Race {attempt}", "", "", 400, "2026-11-01", "email", 28, "")
    results = _race(lambda: add_payment(tid, did, 400, payment_method="cash"),
                    lambda: waive_debt(tid, did, "400", "discount", "Race test reason", "tester", uuid4().hex))
    assert results.count("ok") == 1, results
    d = get_debtor(tid, did)
    assert d["total_paid_to_date"] + d["total_waived"] == 400 and d["is_paid"] == 1
    assert d["status"] == ("PAID" if d["total_paid_to_date"] else "WRITTEN_OFF")


def test_two_waivers_at_the_same_moment_never_exceed_the_balance(shop):
    tid, did = shop["tid"], shop["plain"]
    results = _race(*[lambda: waive_debt(tid, did, "300", "bad_debt", "Race test reason", "tester", uuid4().hex)
                      for _ in range(3)])
    assert results.count("ok") == 1 and len(waivers(tid)) == 1, results
    assert get_debtor(tid, did)["total_waived"] == 300


# ── Permanent records and locked figures ──────────────────────────────────

def test_waivers_and_waived_figures_cannot_be_changed_in_the_database(shop, client):
    tid, did = shop["tid"], shop["plain"]
    waive(client, did, "300")
    conn = get_conn(tid)
    try:
        for sql in ("UPDATE debt_waivers SET amount=1", "DELETE FROM debt_waivers",
                    f"UPDATE debtors SET total_waived=0 WHERE id={did}",
                    f"UPDATE debtors SET amount_owed=999 WHERE id={did}",
                    f"UPDATE debtors SET is_paid=0, status='DUE' WHERE id={did}"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql)
    finally:
        conn.close()
    assert get_debtor(tid, did)["status"] == "WRITTEN_OFF" and len(waivers(tid)) == 1


@pytest.mark.parametrize("attempt", ["update_debtor", "edit", "field"])
def test_the_original_amount_of_a_waived_debt_is_fixed(shop, client, attempt):
    tid, did = shop["tid"], shop["paid"]
    waive(client, did, "50")
    before = everything(tid)
    if attempt == "update_debtor":
        with pytest.raises(DebtWaiverRefused):
            update_debtor(tid, did, amount_owed=900)
        update_debtor(tid, did, amount_owed=500, phone="084 000 1111")           # same amount: contact still edits
        assert get_debtor(tid, did)["phone"] == "084 000 1111"
        return
    if attempt == "edit":
        page = client.post(f"/debtors/{did}/edit", data={"name": "Has Payments", "amount_owed": "900",
                                                         "date_of_purchase": "2026-09-01"},
                           follow_redirects=True).get_data(as_text=True)
        assert "original amount cannot be changed" in page
        assert "readonly" in client.get(f"/debtors/{did}/edit").get_data(as_text=True)
    else:
        response = client.post(f"/debtors/{did}/update-field", json={"field": "amount_owed", "value": "900"})
        assert response.json["ok"] is False and "original amount cannot be changed" in response.json["msg"]
    assert everything(tid) == before


# ── Imports and syncs ─────────────────────────────────────────────────────

@pytest.mark.parametrize("dup", ["skip", "overwrite", "add"])
def test_the_wizard_never_recreates_a_written_off_debt(shop, client, dup):
    tid = shop["tid"]
    waive(client, shop["plain"], "300")
    before = everything(tid), waivers(tid)
    row = {"name": "No Payments", "phone": "082 111 2222", "amount_owed": "300", "date_of_purchase": "2026-09-01",
           "reminder_days": "28"}
    page = _wizard_import(client, [row], dup).get_data(as_text=True)
    assert "match written-off debts and were not re-created" in page
    later = dict(row, date_of_purchase="2026-12-01")
    page = _wizard_import(client, [later], dup).get_data(as_text=True)
    assert "same name and amount as a written-off debt dated 2026-09-01" in page
    assert (everything(tid), waivers(tid)) == before


def test_the_wizard_overwrite_keeps_a_part_waived_debts_amount(shop, client):
    tid, did = shop["tid"], shop["paid"]
    waive(client, did, "50")
    row = {"name": "Has Payments", "phone": "085 222 3333", "amount_owed": "800", "date_of_purchase": "2026-09-01",
           "reminder_days": "28"}
    page = _wizard_import(client, [row], "overwrite").get_data(as_text=True)
    assert "the file shows R 800.00 but part of this debt was waived" in page
    d = get_debtor(tid, did)
    assert (d["amount_owed"], d["total_waived"], d["phone"]) == (500, 50, "085 222 3333")


def test_update_from_file_never_changes_waived_figures_or_duplicates(shop, client):
    tid = shop["tid"]
    waive(client, shop["plain"], "300")                              # fully waived
    waive(client, shop["paid"], "50")                                # part waived, still open
    before = waivers(tid)
    count = len(rows(tid, "SELECT id FROM debtors"))
    csv = ("Name,Email,Amount,Date\nNo Payments,np@example.com,300,2026-09-01\n"
           "Has Payments,hp@example.com,900,2026-09-01\n")
    result = _update_from_file(client, csv).json
    assert result["ok"] and result["added"] == 0
    assert [r["name"] for r in result["needs_review"]] == ["Has Payments"]
    assert len(rows(tid, "SELECT id FROM debtors")) == count and waivers(tid) == before
    plain, paid = get_debtor(tid, shop["plain"]), get_debtor(tid, shop["paid"])
    assert (plain["status"], plain["is_paid"], plain["total_waived"]) == ("WRITTEN_OFF", 1, 300)
    assert (paid["amount_owed"], paid["total_waived"], paid["email"]) == (500, 50, "hp@example.com")


def test_external_sync_never_reopens_or_changes_waived_debts(shop, client):
    from app.services.excel_sync import detect_and_apply_changes
    tid = shop["tid"]
    conn = get_conn(tid)
    conn.execute("UPDATE debtors SET external_key='K-1', external_source='api', sync_status='synced' WHERE id=?",
                 (shop["plain"],))
    conn.execute("UPDATE debtors SET external_key='K-2', external_source='api', sync_status='synced' WHERE id=?",
                 (shop["paid"],))
    conn.commit(); conn.close()
    waive(client, shop["plain"], "300")
    waive(client, shop["paid"], "50")
    before = waivers(tid)
    mapping = {"name": "Name", "amount_owed": "Amount", "date_of_purchase": "Date", "email": "Email"}
    data = [{"Key": "K-1", "Name": "No Payments", "Amount": "999", "Date": "2026-09-01", "Email": "x@example.com"},
            {"Key": "K-2", "Name": "Has Payments", "Amount": "999", "Date": "2026-09-01", "Email": "y@example.com"}]
    for _ in range(2):
        stats = detect_and_apply_changes(tid, "api", {}, mapping, "Key", snapshot_data=data)
        assert stats["skipped_waived"] == 1 and stats["added"] == 0 and not stats["errors"], stats
    plain, paid = get_debtor(tid, shop["plain"]), get_debtor(tid, shop["paid"])
    assert (plain["status"], plain["amount_owed"], plain["email"]) == ("WRITTEN_OFF", 300, "a@example.com")
    assert (paid["amount_owed"], paid["total_waived"], paid["email"]) == (500, 50, "y@example.com")
    assert waivers(tid) == before


# ── Reports ───────────────────────────────────────────────────────────────

def test_reports_separate_gross_sales_discounts_and_bad_debts(shop, client):
    from app.tenant_db import get_waiver_summary
    tid = shop["tid"]
    pos_debt = credit_sale_debtor(tid)                               # R100 POS credit sale this month
    before_month = get_waiver_summary(tid)
    waive(client, pos_debt, "40")                                    # discount on a POS debt
    waive(client, shop["plain"], "25")                               # discount on a manual debt
    waive(client, shop["paid"], "60", "bad_debt")
    s = get_waiver_summary(tid)
    assert s["pos_sales_month"] == before_month["pos_sales_month"]   # gross sales are not rewritten
    assert s["pos_discount_month"] == 40
    assert s["pos_sales_after_discounts_month"] == pytest.approx(s["pos_sales_month"] - 40)
    assert s["discount"] == {"all": 65, "month": 65, "count": 2}
    assert s["bad_debt"] == {"all": 60, "month": 60, "count": 1}
    page = client.get("/reports/").get_data(as_text=True)          # the shop has stock (the POS sale's tyre)
    report = page.split('id="waiverReport"')[1]
    assert 'data-figure="pos-discounts">-R 40.00' in report and 'data-figure="bad-debt-month">R 60.00' in report
    assert 'data-figure="discount-month">R 65.00' in report and "No VAT is worked out here" in report
    for label in ("Sales &amp; Debt Discounts", "Total POS sales this month", "Discounts given on POS debts this month",
                  "Sales after discounts", "Debt adjustments", "Discounts given on debts",
                  "Debts written off (money not expected to be recovered)", "not taken\n      off your sales"):
        assert label in report, label


# ── Migration ─────────────────────────────────────────────────────────────

def _strip_waiver_schema(path, extra_versions=()):
    from app.db_migrations import DEBT_WAIVER_TRIGGERS
    conn = sqlite3.connect(path)
    for name in DEBT_WAIVER_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DROP TABLE IF EXISTS debt_waivers")
    conn.execute("ALTER TABLE debtors DROP COLUMN total_waived")
    for v in extra_versions:
        conn.execute("INSERT INTO schema_migrations (version, name) VALUES (?, ?)", (v, f"development stage {v}"))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("dev_versions", [(), tuple(range(32, 40))], ids=["live-v31", "development-v39"])
def test_the_waiver_schema_is_added_without_a_version_number(shop, dev_versions):
    from app.db_migrations import debt_waiver_schema_present, get_schema_version, migrate_tenant_db
    from app.tenant_db import _db_path
    tid = shop["tid"]
    path = _db_path(tid)
    _strip_waiver_schema(path, dev_versions)
    conn = sqlite3.connect(path)
    version_before = get_schema_version(conn)
    debtors_before = conn.execute("SELECT * FROM debtors ORDER BY id").fetchall()
    conn.close()
    assert version_before == (39 if dev_versions else 31)

    backup = migrate_tenant_db(tid, path)
    assert backup and os.path.exists(backup)                         # a verified backup is taken first
    conn = sqlite3.connect(path)
    try:
        assert debt_waiver_schema_present(conn)
        assert get_schema_version(conn) == version_before            # no version is added, none is renumbered
        after = conn.execute("SELECT * FROM debtors ORDER BY id").fetchall()
        assert [r + (0,) for r in debtors_before] == after          # existing rows only gain total_waived = 0
    finally:
        conn.close()
    assert migrate_tenant_db(tid, path) is None                      # already current: no lock, no backup


# ── Reports page with stock (crash on 25c9b63) ─────────────────────────────

@pytest.mark.parametrize("cost", [0, 50], ids=["zero-cost-stock", "costed-stock"])
def test_reports_page_works_for_shops_with_stock(shop, client, cost):
    from app.tenant_db import add_sale
    tid = shop["tid"]
    conn = get_conn(tid)
    a = conn.execute("INSERT INTO products (code, name, category, current_stock, last_cost_price, deleted) "
                     "VALUES ('A1', 'Tyre A', 'Tyres', 4, ?, 0)", (cost,)).lastrowid
    conn.execute("INSERT INTO products (code, name, category, current_stock, last_cost_price, deleted) "
                 "VALUES ('B1', 'Tube B', 'Tubes', 2, ?, 0)", (cost / 2,))
    conn.commit(); conn.close()
    add_sale(tid, a, "A1", "Tyre A", 1, 120)                         # a top-selling product
    response = client.get("/reports/")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    lower = page.split("Top Selling Products")[1]                    # top sellers, then the most valuable stock
    assert "Tyre A" in lower
    if cost:
        assert "Tube B" in lower                                     # costed stock is listed by value
    assert 'id="waiverReport"' in page


# ── Migration: atomic, repeatable, backed up ──────────────────────────────

def test_a_failing_waiver_migration_changes_nothing_and_leaves_a_valid_backup(shop, monkeypatch):
    from app import db_migrations
    from app.tenant_db import _db_path
    tid = shop["tid"]
    path = _db_path(tid)
    _strip_waiver_schema(path)
    conn = sqlite3.connect(path)
    debtors_before = conn.execute("SELECT * FROM debtors ORDER BY id").fetchall()
    payments_before = conn.execute("SELECT * FROM payment_history ORDER BY id").fetchall()
    conn.close()
    monkeypatch.setattr(db_migrations, "DEBT_WAIVER_STATEMENTS",
                        db_migrations.DEBT_WAIVER_STATEMENTS + ("CREATE TABLE broken (",))   # fails at the very end
    with pytest.raises(RuntimeError, match="Debt waiver schema failed"):
        db_migrations.migrate_tenant_db(tid, path)
    conn = sqlite3.connect(path)
    try:
        assert not db_migrations.debt_waiver_schema_present(conn)
        assert "total_waived" not in {r[1] for r in conn.execute("PRAGMA table_info(debtors)")}
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='debt_waivers'").fetchone()
        assert conn.execute("SELECT * FROM debtors ORDER BY id").fetchall() == debtors_before
    finally:
        conn.close()
    monkeypatch.undo()
    backup = db_migrations.migrate_tenant_db(tid, path)              # the real migration then succeeds
    assert backup and os.path.exists(backup)
    copy = sqlite3.connect(backup)                                   # the backup is a valid copy of the old database
    try:
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert copy.execute("SELECT * FROM debtors ORDER BY id").fetchall() == debtors_before
        assert copy.execute("SELECT * FROM payment_history ORDER BY id").fetchall() == payments_before
        assert not copy.execute("SELECT 1 FROM sqlite_master WHERE name='debt_waivers'").fetchone()
    finally:
        copy.close()
    assert db_migrations.migrate_tenant_db(tid, path) is None        # repeat: nothing to do, no new backup
