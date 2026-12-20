"""Debtor financial safeguards: debtors are never deleted. An incorrectly created manual debt is cancelled instead,
with the user's password, an explicit confirmation and a reason; the cancelled debt is kept with its original figures
and shown under the Cancelled tab. A debt is only settled by recording a payment.

(This module used to test the old deletion paths. Deletion was removed on request, so these tests now prove that no
path deletes a debtor, and cover the cancellation that replaces it.)
"""
import json
import re
from uuid import uuid4

import pytest

from app import create_app
from app.main_db import create_tenant
from app import tenant_db
from app.tenant_db import (add_debtor, add_payment, complete_sale, customer_total_outstanding, get_conn, get_debtor,
                           get_debtors_needing_reminders, get_stats, init_tenant_db, save_setting)

PASSWORD = "debtor-safety-password"


def _new_shop():
    username = "safety_" + uuid4().hex[:10]
    tid, err = create_tenant("Safety Shop", username, "safety@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    return tid, username


@pytest.fixture
def shop():
    tid, username = _new_shop()
    plain = add_debtor(tid, "No Payments", "082 111 2222", "a@example.com", 300, "2026-09-01", "email", 28, "",
                       products_owed="Wheel alignment")
    paid = add_debtor(tid, "Has Payments", "", "b@example.com", 500, "2026-09-01", "email", 28, "")
    add_payment(tid, paid, 200, payment_date="2026-09-05", payment_method="cash")
    return {"tid": tid, "username": username, "plain": plain, "paid": paid}


@pytest.fixture
def client(shop):
    app = create_app()
    app.config.update(TESTING=True)
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    response = client.post("/login", data={"username": shop["username"], "password": PASSWORD, "csrf_token": token},
                           follow_redirects=True)
    meta = re.search(r'name="csrf-token" content="([^"]+)"', response.get_data(as_text=True))
    client.environ_base["HTTP_X_CSRFTOKEN"] = meta.group(1)
    return client


def rows(tid, sql, *args):
    conn = get_conn(tid)
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def everything(tid):
    """Every debtor and payment row, to prove a refused action changed nothing."""
    return rows(tid, "SELECT * FROM debtors ORDER BY id"), rows(tid, "SELECT * FROM payment_history ORDER BY id")


def credit_sale_debtor(tid):
    conn = get_conn(tid)
    try:
        cid = conn.execute("INSERT INTO customers (name, phone) VALUES ('Credit Buyer', '071 000 0000')").lastrowid
        pid = conn.execute("INSERT INTO products (code, name, selling_price, current_stock, deleted) "
                           "VALUES ('CR', 'Tyre', 100, 5, 0)").lastrowid
        conn.commit()
    finally:
        conn.close()
    complete_sale(tid, "credit-" + uuid4().hex, [{"type": "product", "id": pid, "quantity": 1}],
                  customer_id=cid, payment_method="credit")
    return rows(tid, "SELECT debtor_id FROM invoices")[0]["debtor_id"]


def cancel(client, did, **form):
    data = {"reason": "Captured twice by mistake", "password": PASSWORD, "confirm": "1"}
    data.update(form)
    return client.post(f"/debtors/{did}/cancel", data={k: v for k, v in data.items() if v is not None},
                       follow_redirects=True)


def cancellations(tid):
    return rows(tid, "SELECT * FROM sync_audit_log WHERE sync_action='debt_cancelled'")


# ── No deletion ────────────────────────────────────────────────────────────

def test_the_deletion_functions_no_longer_exist():
    for name in ("delete_debtor", "delete_all_debtors", "delete_debtors_by_ids"):
        assert not hasattr(tenant_db, name), name


@pytest.mark.parametrize("which", ["plain", "paid", "credit"])
def test_the_delete_route_never_deletes_and_explains(shop, client, which):
    did = credit_sale_debtor(shop["tid"]) if which == "credit" else shop[which]
    before = everything(shop["tid"])
    response = client.post(f"/debtors/{did}/delete", follow_redirects=True)
    assert response.status_code == 200
    assert "Debtors cannot be deleted" in response.get_data(as_text=True)
    assert everything(shop["tid"]) == before


@pytest.mark.parametrize("url", ["/debtors/delete-all", "/debtors/delete-selected"])
def test_bulk_deletion_endpoints_are_blocked(shop, client, url):
    before = everything(shop["tid"])
    response = client.post(url, json={"ids": [shop["plain"], shop["paid"]]})
    assert response.status_code == 410 and response.json["ok"] is False
    assert "cannot be deleted" in response.json["msg"]
    assert everything(shop["tid"]) == before


def test_delete_controls_are_gone_from_the_pages(shop, client):
    listing = client.get("/debtors/").get_data(as_text=True)
    for gone in ("openDeleteModal", "deleteModal", "/delete-all", "/delete-selected", "Delete ALL Debtors",
                 f"/debtors/{shop['plain']}/delete"):
        assert gone not in listing, gone
    detail = client.get(f"/debtors/{shop['paid']}/detail").get_data(as_text=True)
    assert "Delete this payment" not in detail and "deletePay" not in detail


# ── Cancellation ───────────────────────────────────────────────────────────

def test_cancelling_keeps_the_record_and_writes_the_reason(shop, client):
    tid, did = shop["tid"], shop["plain"]
    before = get_debtor(tid, did)
    page = cancel(client, did, reason="  Entered for the wrong   customer  ").get_data(as_text=True)
    assert "Debt cancelled" in page and "This debt was cancelled" in page
    after = get_debtor(tid, did)
    assert after["status"] == "CANCELLED" and after["is_paid"] == 1
    for field in ("name", "phone", "email", "amount_owed", "total_paid_to_date", "date_of_purchase", "products_owed",
                  "customer_id", "created_at"):
        assert after[field] == before[field], field
    audit = cancellations(tid)
    assert len(audit) == 1 and audit[0]["debtor_id"] == did
    assert audit[0]["new_value"] == "Entered for the wrong customer" and audit[0]["sync_source"] == shop["username"]
    snapshot = json.loads(audit[0]["old_value"])
    assert snapshot["amount_owed"] == 300 and snapshot["outstanding"] == 300 and snapshot["phone"] == "082 111 2222"
    assert audit[0]["created_at"]
    assert "Entered for the wrong customer" in page and "R 300.00" in page


@pytest.mark.parametrize("change, message", [
    ({"password": "wrong-password"}, "Debt not cancelled: The password is incorrect"),
    ({"password": None}, "Debt not cancelled: The password is incorrect"),
    ({"confirm": None}, "Tick the confirmation box"),
    ({"reason": ""}, "Debt not cancelled: Enter a reason"),
    ({"reason": "oops"}, "Debt not cancelled: Enter a reason"),
    ({"reason": "x" * 501}, "Debt not cancelled: Enter a reason"),
])
def test_cancelling_needs_password_confirmation_and_reason(shop, client, change, message):
    before = everything(shop["tid"])
    page = cancel(client, shop["plain"], **change).get_data(as_text=True)
    assert message in page
    assert everything(shop["tid"]) == before
    assert not cancellations(shop["tid"])


def test_repeated_wrong_passwords_are_locked_out(shop, client):
    for _ in range(5):
        cancel(client, shop["plain"], password="guess")
    page = cancel(client, shop["plain"]).get_data(as_text=True)        # even the right password is refused now
    assert "Too many incorrect passwords" in page
    assert get_debtor(shop["tid"], shop["plain"])["status"] != "CANCELLED"


@pytest.mark.parametrize("which, message", [
    ("paid", "has recorded payments"),
    ("credit", "comes from sale INV-"),
])
def test_debts_with_payments_or_a_sale_cannot_be_cancelled(shop, client, which, message):
    did = credit_sale_debtor(shop["tid"]) if which == "credit" else shop[which]
    before = everything(shop["tid"])
    detail = client.get(f"/debtors/{did}/detail").get_data(as_text=True)
    assert message in detail and 'id="cancelDebtForm"' not in detail
    response = cancel(client, did)
    assert response.status_code == 200 and message in response.get_data(as_text=True)
    assert everything(shop["tid"]) == before


def test_a_debt_closed_earlier_cannot_be_cancelled_and_stays_as_it_was(shop, client):
    conn = get_conn(shop["tid"])
    conn.execute("UPDATE debtors SET is_paid=1 WHERE id=?", (shop["plain"],))   # historical "Mark as paid" record
    conn.commit(); conn.close()
    before = everything(shop["tid"])
    assert "already closed" in cancel(client, shop["plain"]).get_data(as_text=True)
    assert everything(shop["tid"]) == before
    assert "No Payments" in client.get("/debtors/paid").get_data(as_text=True)


def test_a_cancelled_debt_cannot_be_cancelled_again(shop, client):
    cancel(client, shop["plain"])
    assert "already cancelled" in cancel(client, shop["plain"]).get_data(as_text=True)
    assert len(cancellations(shop["tid"])) == 1


# ── A cancelled debt is history, not money owed ────────────────────────────

def test_cancelled_debts_leave_balances_and_reminders(shop, client):
    tid = shop["tid"]
    conn = get_conn(tid)
    cid = conn.execute("INSERT INTO customers (name, phone) VALUES ('Linked Person', '')").lastrowid
    conn.execute("UPDATE debtors SET customer_id=? WHERE id=?", (cid, shop["plain"]))
    conn.commit(); conn.close()
    before_stats = get_stats(tid)
    assert customer_total_outstanding(tid, cid) == pytest.approx(300)
    cancel(client, shop["plain"])
    stats = get_stats(tid)
    assert stats["active_debtors"] == before_stats["active_debtors"] - 1
    assert stats["total_owed"] == pytest.approx(before_stats["total_owed"] - 300)
    assert customer_total_outstanding(tid, cid) == 0
    assert shop["plain"] not in [d["id"] for d in get_debtors_needing_reminders(tid)]
    assert "No Payments" not in client.get("/debtors/").get_data(as_text=True)
    assert "No Payments" not in client.get("/debtors/paid").get_data(as_text=True)
    all_tab = client.get("/debtors/all").get_data(as_text=True)
    assert "No Payments" in all_tab and "CANCELLED" in all_tab
    profile = client.get(f"/customers/{cid}").get_data(as_text=True)
    debts = profile.split('id="customer-debts"')[1].split('id="customer-payments"')[0]
    assert "Cancelled" in debts and "Outstanding</span>" not in debts
    assert 'id="viewInDebtors"' not in profile                      # no open debt to point to


def test_the_scheduler_sends_nothing_for_a_cancelled_debt(shop, client, monkeypatch):
    from datetime import date
    from app.services import auto_notifications, consent, debtor_reminders, delivery
    from app.tenant_db import get_debtor, update_debtor
    sent = []
    monkeypatch.setattr(delivery, "send_email", lambda tid, to, *a, **k: sent.append(to) or delivery.outcome(
        delivery.ACCEPTED, "ok", "email"))
    debtor = get_debtor(shop["tid"], shop["plain"])
    update_debtor(shop["tid"], shop["plain"], email="plain@customer.test", reminder_method="auto",
                  next_reminder_date="2026-01-01")
    consent.record(shop["tid"], get_debtor(shop["tid"], shop["plain"]), "email", "given", "plain@customer.test", "o")
    cancel(client, shop["plain"])
    eligible, _ = auto_notifications.eligible_reminders(shop["tid"], date(2026, 12, 21))
    assert shop["plain"] not in [d["id"] for d in eligible]
    assert shop["plain"] not in [d["id"] for d in debtor_reminders.due_for_owner(shop["tid"], "2026-12-21")]
    try:
        debtor_reminders.send_automatic(shop["tid"], shop["plain"])
    except debtor_reminders.ReminderError as exc:
        assert "cancelled" in str(exc)
    assert not sent
    response = client.post(f"/debtors/{shop['plain']}/send")
    assert response.json == {"ok": False, "msg": "This debt was cancelled, so no reminder is sent."}


def test_the_cancelled_tab_shows_the_record(shop, client):
    cancel(client, shop["plain"], reason="Customer was never invoiced")
    page = client.get("/debtors/cancelled").get_data(as_text=True)
    assert 'id="cancelledDebts"' in page and "Cancelled (1)" in page
    row = page.split(f'data-cancelled="{shop["plain"]}"')[1].split("</tr>")[0]
    for text in ("No Payments", "082 111 2222", "a@example.com", "R 300.00", "2026-09-01", "Customer was never invoiced",
                 shop["username"]):
        assert text in row, text
    assert "Has Payments" not in page


@pytest.mark.parametrize("attempt", ["payment", "edit", "edit_page", "field", "sync"])
def test_a_cancelled_debt_cannot_be_changed_or_reopened(shop, client, attempt):
    tid, did = shop["tid"], shop["plain"]
    cancel(client, did)
    before = everything(tid)
    if attempt == "payment":
        page = client.post(f"/debtors/{did}/record-payment", data={"amount": "50"}, follow_redirects=True)
        assert "cannot be changed" in page.get_data(as_text=True)
    elif attempt == "edit":
        page = client.post(f"/debtors/{did}/edit", data={"name": "Changed", "amount_owed": "999"}, follow_redirects=True)
        assert "cannot be changed" in page.get_data(as_text=True)
    elif attempt == "edit_page":
        assert client.get(f"/debtors/{did}/edit").status_code == 302
    elif attempt == "field":
        response = client.post(f"/debtors/{did}/update-field", json={"field": "amount_owed", "value": "999"})
        assert response.json["ok"] is False and "cancelled" in response.json["msg"]
    else:
        from app.tenant_db import update_debtor_from_sync
        assert update_debtor_from_sync(tid, did, "EXT-1", {"amount_owed": 999, "is_paid": 0}) is False
    assert everything(tid) == before
    assert len(rows(tid, "SELECT * FROM sync_audit_log")) == 1        # only the cancellation itself


def test_the_statement_explains_a_cancelled_debt(shop, client):
    cancel(client, shop["plain"])
    from app.services.print_documents import debtor_statement
    statement = debtor_statement(shop["tid"], shop["plain"])
    assert [e["description"] for e in statement["entries"]] == ["Wheel alignment", "Debt cancelled"]
    assert statement["paid"] == 0 and statement["outstanding"] == 0


# ── Settling ───────────────────────────────────────────────────────────────

def test_mark_as_paid_no_longer_closes_a_debt(shop, client):
    before = everything(shop["tid"])
    response = client.post(f"/debtors/{shop['plain']}/mark-paid", follow_redirects=True)
    assert "Record a payment with the amount and method" in response.get_data(as_text=True)
    assert everything(shop["tid"]) == before


def test_recording_the_full_payment_settles_with_a_record(shop, client):
    client.post(f"/debtors/{shop['plain']}/record-payment", data={"amount": "300", "payment_method": "eft"})
    debtor = get_debtor(shop["tid"], shop["plain"])
    assert debtor["is_paid"] == 1 and debtor["status"] == "PAID"
    assert [(p["amount_paid"], p["payment_method"]) for p in
            rows(shop["tid"], "SELECT * FROM payment_history WHERE debtor_id=?", shop["plain"])] == [(300, "eft")]


# ── Shops and access ───────────────────────────────────────────────────────

def test_cancellation_only_reaches_the_signed_in_shop(shop, client):
    other, _ = _new_shop()
    for i in range(6):
        add_debtor(other, f"Their Debtor {i}", "", "", 100, "2026-09-01", "email", 28, "")
    before_other = everything(other)
    assert "Debtor not found" in cancel(client, 6).get_data(as_text=True)   # exists in the other shop only
    cancel(client, shop["plain"])
    client.post("/debtors/delete-all")
    assert everything(other) == before_other
    assert not cancellations(other)


def test_routes_require_sign_in_and_csrf(shop):
    app = create_app()
    app.config.update(TESTING=True)
    anonymous = app.test_client()
    for url in (f"/debtors/{shop['plain']}/cancel", f"/debtors/{shop['plain']}/delete", "/debtors/delete-all",
                "/debtors/delete-selected", f"/debtors/{shop['plain']}/mark-paid"):
        assert anonymous.post(url).status_code in (302, 400), url
    assert get_debtor(shop["tid"], shop["plain"])["status"] != "CANCELLED"


# ── Deployment checks: Paid tab, reports, imports and syncs, default view ──

def test_a_fully_paid_debt_moves_to_paid_with_its_whole_history(shop, client):
    tid, did = shop["tid"], shop["paid"]                                 # R500, R200 already paid
    client.post(f"/debtors/{did}/record-payment", data={"amount": "120", "payment_method": "card"})
    client.post(f"/debtors/{did}/record-payment", data={"amount": "180", "payment_method": "eft"})
    debtor = get_debtor(tid, did)
    assert debtor["is_paid"] == 1 and debtor["status"] == "PAID" and debtor["total_paid_to_date"] == 500
    assert "Has Payments" in client.get("/debtors/paid").get_data(as_text=True)
    assert "Has Payments" not in client.get("/debtors/").get_data(as_text=True)
    history = rows(tid, "SELECT amount_paid, payment_method FROM payment_history WHERE debtor_id=? ORDER BY id", did)
    assert [(h["amount_paid"], h["payment_method"]) for h in history] == [(200, "cash"), (120, "card"), (180, "eft")]
    detail = client.get(f"/debtors/{did}/detail").get_data(as_text=True)
    for amount in ("R 200.00", "R 120.00", "R 180.00"):
        assert amount in detail


def test_cancelled_debts_are_not_payments_revenue_or_settled_debts(shop, client):
    from app.services import cashup, shop_alerts
    from app.services.shop_time import business_date_for
    tid = shop["tid"]
    today = business_date_for()
    before_day, before_payments = cashup.day_summary(tid, today), rows(tid, "SELECT * FROM payment_history")
    before_invoices = rows(tid, "SELECT * FROM invoices")
    cancel(client, shop["plain"])
    assert cashup.day_summary(tid, today) == before_day                 # no receipt, no sale
    assert rows(tid, "SELECT * FROM payment_history") == before_payments
    assert rows(tid, "SELECT * FROM invoices") == before_invoices
    assert "No Payments" not in client.get("/debtors/paid").get_data(as_text=True)          # not "settled"
    report = shop_alerts.compose(tid, "debtors")
    assert "No Payments" not in json.dumps(report, default=str) and "Has Payments" in json.dumps(report, default=str)
    from app.services.print_documents import debtor_statement
    assert debtor_statement(tid, shop["plain"])["paid"] == 0


def _cancel_plain(shop, client):
    cancel(client, shop["plain"])                                        # "No Payments", R300
    return everything(shop["tid"])


def _wizard_import(client, rows_, dup):
    import base64
    fields = ["name", "phone", "email", "amount_owed", "date_of_purchase", "products_owed", "notes", "notify_method",
              "reminder_days"]
    data = {"phase": "confirm", "dup_handling": dup, "date_format": "%Y-%m-%d",
            "rows_json": base64.b64encode(json.dumps(rows_).encode()).decode()}
    for f in fields:
        data[f] = [str(r.get(f, "")) for r in rows_]
    return client.post("/debtors/import", data=data, follow_redirects=True)


@pytest.mark.parametrize("dup", ["skip", "overwrite", "add"])
def test_the_import_wizard_never_recreates_a_cancelled_debt(shop, client, dup):
    before = _cancel_plain(shop, client)
    row = {"name": "no payments", "phone": "082 111 2222", "amount_owed": "300.00", "date_of_purchase": "2026-09-01",
           "reminder_days": "28"}
    page = _wizard_import(client, [row], dup).get_data(as_text=True)
    assert "match cancelled debts and were not re-created" in page
    assert everything(shop["tid"]) == before
    new = dict(row, name="Brand New Debtor")                            # other rows still import
    _wizard_import(client, [new], dup)
    assert [d["name"] for d in rows(shop["tid"], "SELECT name FROM debtors WHERE name='Brand New Debtor'")] == \
        ["Brand New Debtor"]


def test_update_from_file_never_reopens_or_recreates_a_cancelled_debt(shop, client):
    import io
    before = _cancel_plain(shop, client)
    csv = ("Name,Email,Amount,Date\nNo Payments,new@example.com,300,2026-09-01\n"
           "Has Payments,paid@example.com,500,2026-09-01\n")
    response = client.post("/debtors/sync-from-file", data={"file": (io.BytesIO(csv.encode()), "debtors.csv")},
                           content_type="multipart/form-data")
    assert response.status_code == 200 and response.json["ok"], response.json
    assert response.json["skipped_cancelled"] == 1
    cancelled_now = get_debtor(shop["tid"], shop["plain"])
    assert cancelled_now == [d for d in before[0] if d["id"] == shop["plain"]][0]   # untouched, still cancelled
    assert len(rows(shop["tid"], "SELECT * FROM debtors")) == len(before[0])     # nothing re-created
    assert get_debtor(shop["tid"], shop["paid"])["email"] == "paid@example.com"   # open debts still update


def test_external_sync_never_reopens_or_recreates_a_cancelled_debt(shop, client):
    from app.services.excel_sync import detect_and_apply_changes
    conn = get_conn(shop["tid"])
    conn.execute("UPDATE debtors SET external_key='INV-9', external_source='api', sync_status='synced' WHERE id=?",
                 (shop["plain"],))
    conn.commit(); conn.close()
    before = _cancel_plain(shop, client)
    rows_ = [{"Key": "INV-9", "Name": "No Payments", "Amount": "300", "Date": "2026-10-01", "Email": "x@example.com"}]
    for _ in range(2):
        stats = detect_and_apply_changes(shop["tid"], "api", {}, {"name": "Name", "amount_owed": "Amount",
                                                                  "date_of_purchase": "Date", "email": "Email"},
                                         "Key", snapshot_data=rows_)
        assert stats["added"] == 0 and stats["updated"] == 0 and not stats["errors"], stats
        assert stats["skipped_cancelled"] == 1
    after = everything(shop["tid"])
    assert after[1] == before[1] and len(after[0]) == len(before[0])
    assert get_debtor(shop["tid"], shop["plain"])["status"] == "CANCELLED"
    assert get_debtor(shop["tid"], shop["plain"])["is_paid"] == 1


def test_outstanding_is_the_default_view(shop, client):
    conn = get_conn(shop["tid"])
    conn.execute("UPDATE debtors SET is_paid=1, status='PAID' WHERE id=?", (shop["paid"],))
    conn.commit(); conn.close()
    page = client.get("/debtors/").get_data(as_text=True)
    assert "No Payments" in page and "Has Payments" not in page
    assert re.search(r'class="nav-link active"[^>]*href="[^"]*/debtors/active"', page)


# ── Cancelled-debt matching and purchase dates in file imports ─────────────

def test_matching_needs_name_amount_and_date_and_flags_the_rest(shop, client):
    from app.tenant_db import cancelled_debt_match
    tid = shop["tid"]
    cancel(client, shop["plain"])                       # "No Payments", R300, 2026-09-01, 082 111 2222
    assert cancelled_debt_match(tid, " no PAYMENTS ", "300.00", "2026-09-01", "+27 82 111 2222")["kind"] == "same"
    assert cancelled_debt_match(tid, "No Payments", 300, "2026-09-01", "")["kind"] == "same"
    assert cancelled_debt_match(tid, "No Payments", 300, "2026-12-01")["kind"] == "ambiguous"     # new debt?
    assert cancelled_debt_match(tid, "No Payments", 300, None)["kind"] == "ambiguous"             # no date
    assert cancelled_debt_match(tid, "No Payments", 300, "2026-09-01", "071 999 8888")["kind"] == "ambiguous"
    assert cancelled_debt_match(tid, "No Payments", 301, "2026-09-01") is None
    assert cancelled_debt_match(tid, "Someone Else", 300, "2026-09-01") is None
    assert cancelled_debt_match(tid, "Has Payments", 500, "2026-09-01") is None                   # not cancelled


@pytest.mark.parametrize("dup", ["skip", "overwrite", "add"])
def test_the_wizard_flags_a_possible_new_debt_instead_of_skipping_it(shop, client, dup):
    before = _cancel_plain(shop, client)
    later = {"name": "No Payments", "phone": "082 111 2222", "amount_owed": "300", "date_of_purchase": "2026-12-01",
             "reminder_days": "28"}
    page = _wizard_import(client, [later], dup).get_data(as_text=True)
    assert "Not imported, please check" in page and "No Payments R 300.00 (2026-12-01)" in page
    assert "If a row is a new debt, add it with Add Debtor" in page
    assert everything(shop["tid"]) == before
    other_amount = dict(later, amount_owed="450")
    _wizard_import(client, [other_amount], dup)
    assert rows(shop["tid"], "SELECT amount_owed, date_of_purchase, status FROM debtors WHERE amount_owed=450") == \
        [{"amount_owed": 450, "date_of_purchase": "2026-12-01", "status": "DUE"}]


def _update_from_file(client, csv_text, name="debtors.csv"):
    import io
    return client.post("/debtors/sync-from-file", data={"file": (io.BytesIO(csv_text.encode()), name)},
                       content_type="multipart/form-data")


def test_update_from_file_adds_new_debtors_with_the_files_purchase_date(shop, client):
    csv = ("Name,Email,Amount,Purchase Date\n"
           "Iso Date,i@example.com,120,2026-10-05\n"
           "Sa Date,s@example.com,80.50,07/11/2026\n"
           "Sheet Date,x@example.com,60,2026-11-09 00:00:00\n")
    response = _update_from_file(client, csv)
    assert response.status_code == 200 and response.json["ok"], response.json
    assert response.json["added"] == 3 and response.json["needs_review"] == []
    added = {d["name"]: (d["amount_owed"], d["date_of_purchase"]) for d in
             rows(shop["tid"], "SELECT * FROM debtors WHERE name IN ('Iso Date', 'Sa Date', 'Sheet Date')")}
    assert added == {"Iso Date": (120, "2026-10-05"), "Sa Date": (80.5, "2026-11-07"), "Sheet Date": (60, "2026-11-09")}


@pytest.mark.parametrize("csv", [
    "Name,Email,Amount\nNo Date,n@example.com,75\n",                         # no date column at all
    "Name,Email,Amount,Date\nNo Date,n@example.com,75,\n",                   # empty date
    "Name,Email,Amount,Date\nNo Date,n@example.com,75,sometime\n",           # unreadable date
])
def test_update_from_file_never_invents_a_purchase_date(shop, client, csv):
    before = everything(shop["tid"])
    response = _update_from_file(client, csv)
    assert response.status_code == 200 and response.json["ok"] and response.json["added"] == 0
    assert response.json["needs_review"] == [{"name": "No Date", "amount": 75.0, "date": "",
                                              "reason": "No Date R 75.00 has no valid purchase date in the file"}]
    assert everything(shop["tid"]) == before


def test_update_from_file_flags_a_possible_new_debt_like_a_cancelled_one(shop, client):
    before = _cancel_plain(shop, client)
    response = _update_from_file(client, "Name,Amount,Date\nNo Payments,300,2026-12-01\n")
    assert response.json["ok"] and response.json["added"] == 0 and response.json["skipped_cancelled"] == 0
    [flagged] = response.json["needs_review"]
    assert flagged["name"] == "No Payments" and "same name and amount as a cancelled debt dated 2026-09-01" in \
        flagged["reason"]
    assert everything(shop["tid"]) == before


def test_external_sync_uses_the_source_key_not_the_name(shop, client):
    from app.services.excel_sync import detect_and_apply_changes
    conn = get_conn(shop["tid"])
    conn.execute("UPDATE debtors SET external_key='INV-9', external_source='api', sync_status='synced' WHERE id=?",
                 (shop["plain"],))
    conn.commit(); conn.close()
    _cancel_plain(shop, client)
    mapping = {"name": "Name", "amount_owed": "Amount", "date_of_purchase": "Date"}
    stats = detect_and_apply_changes(shop["tid"], "api", {}, mapping, "Key", snapshot_data=[
        {"Key": "INV-9", "Name": "No Payments", "Amount": "300", "Date": "2026-09-01"},     # the cancelled one
        {"Key": "INV-10", "Name": "No Payments", "Amount": "300", "Date": "2026-12-01"}])   # a new invoice
    assert stats["skipped_cancelled"] == 1 and stats["added"] == 1 and not stats["errors"], stats
    new = rows(shop["tid"], "SELECT status, external_key FROM debtors WHERE external_key='INV-10'")
    assert new == [{"status": "DUE", "external_key": "INV-10"}]
    assert get_debtor(shop["tid"], shop["plain"])["status"] == "CANCELLED"
