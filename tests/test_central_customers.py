"""One customer database for Customers, POS, Quotations, Job Cards and Debtors: shared duplicate rules (phone is the
same customer; email or name is only a suggestion), concurrency-safe creation, explicit linking of debtors and
typed-name quotations, POS credit debtors with contact details, unified vehicles, the full customer profile, and
compatibility with historical records. Nothing is merged, moved or deleted automatically."""
import json
import threading
from datetime import date, timedelta

import pytest
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import complete_sale, get_conn, get_setting, save_setting
from tests.test_dashboard_carousel_upload import _login, add_other_shop, live, make_admin  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

TID, OTHER = 10, 20
TODAY = date.today()


def q(sql, *args, tid=TID):
    conn = get_conn(tid)
    try:
        cur = conn.execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else cur.lastrowid
        conn.commit()
        return rows
    finally:
        conn.close()


def customer(name="Thabo Mokoena", phone="082 123 4567", email="", reg="", tid=TID):
    return q("INSERT INTO customers (name, phone, email, vehicle_registration) VALUES (?,?,?,?)",
             name, phone, email, reg, tid=tid)


def customers():
    return q("SELECT id, name, phone, email FROM customers ORDER BY id")


def product(code="T-1", price=500.0, stock=20):
    return q("INSERT INTO products (code, name, selling_price, current_stock, deleted) VALUES (?, 'Tyre', ?, ?, 0)",
             code, price, stock)


def pos_add(client, **body):
    return client.post("/customers/add-json", json=body)


# ── One duplicate rule everywhere ──────────────────────────────────────────

PHONE_SPELLINGS = ["082 123 4567", "0821234567", "+27 82 123 4567", "(082) 123-4567"]


@pytest.mark.parametrize("spelling", PHONE_SPELLINGS)
def test_every_section_offers_the_existing_customer_for_the_same_phone(app, client, auth_headers, spelling):
    existing = customer()
    pos = pos_add(client, name="Someone", phone=spelling)
    assert pos.status_code == 409 and pos.json["existing_customer"]["id"] == existing
    quote = client.post("/quotations/api/customers", json={"name": "Someone", "phone": spelling})
    assert quote.status_code == 409 and quote.json["existing_customer"]["id"] == existing
    job = client.post("/jobs/api/customers", json={"name": "Someone", "phone": spelling})
    assert job.status_code == 409 and job.json["existing_customer"]["id"] == existing
    form = client.post("/customers/add", data={"name": "Someone", "phone": spelling})
    assert form.status_code == 302 and form.headers["Location"].endswith(f"/customers/{existing}")
    new_job = client.post("/jobs/save", json={"new_customer": {"name": "Someone", "phone": spelling},
                                                  "new_vehicle": {"registration": "CA 999 111"}, "items": []})
    assert new_job.json.get("existing_customer", {}).get("id") == existing
    assert len(customers()) == 1


@pytest.mark.parametrize("field, value", [("email", "THABO@Example.com "), ("name", "  thabo   MOKOENA ")])
def test_same_email_or_name_is_only_a_suggestion(app, client, auth_headers, field, value):
    existing = customer(email="thabo@example.com")
    body = {"name": "Different Person", "phone": "083 555 0000", field: value}
    first = pos_add(client, **body)
    assert first.status_code == 409 and [c["id"] for c in first.json["similar_customers"]] == [existing]
    assert first.json["similar_customers"][0]["reason"] == ("same email" if field == "email" else "same name")
    confirmed = pos_add(client, confirm_similar=True, **body)
    assert confirmed.status_code == 201
    assert len(customers()) == 2 and customers()[0]["name"] == "Thabo Mokoena"      # nothing merged or changed


def test_customer_form_shows_similar_customers_and_creates_only_when_confirmed(app, client, auth_headers):
    customer(name="Sipho Dube", phone="")
    page = client.post("/customers/add", data={"name": "Sipho Dube", "phone": ""}).get_data(as_text=True)
    assert "Similar customers already exist" in page and "same name" in page and len(customers()) == 1
    done = client.post("/customers/add", data={"name": "Sipho Dube", "phone": "", "confirm_similar": "1"})
    assert done.status_code == 302 and len(customers()) == 2


def test_quotation_and_job_card_api_suggest_similar_customers(app, client, auth_headers):
    customer(name="Lerato Khumalo", phone="", email="lerato@mail.test")
    for url in ("/quotations/api/customers", "/jobs/api/customers"):
        response = client.post(url, json={"name": "L Khumalo", "email": "lerato@mail.test"})
        assert response.status_code == 409 and response.json["similar_customers"][0]["reason"] == "same email"
    assert client.post("/quotations/api/customers", json={"name": "L Khumalo", "email": "lerato@mail.test",
                                                          "confirm_similar": True}).status_code == 201


def test_invalid_details_are_refused_with_a_clear_message(app, client, auth_headers):
    assert pos_add(client, name="", phone="").json["error"] == "Customer name is required"
    assert "valid phone" in pos_add(client, name="A", phone="12").json["error"]
    assert "valid email" in pos_add(client, name="A", email="not-an-email").json["error"]


def test_concurrent_creation_across_sections_creates_one_customer(app):
    """Twelve requests at once, from POS, Quotations and Job Cards, all with the same phone number."""
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("INSERT INTO tenants (id, business_name, username, password_hash) VALUES (10, 'Shop', 'u', 'x')")
    conn.commit(); conn.close()
    urls = ["/customers/add-json", "/quotations/api/customers", "/jobs/api/customers"] * 4
    statuses, barrier = [], threading.Barrier(len(urls))

    def go(url, n):
        c = app.test_client()
        with c.session_transaction() as session:
            session["_user_id"] = "10"; session["_fresh"] = True
        barrier.wait()
        statuses.append(c.post(url, json={"name": f"Racer {n}", "phone": "+27 71 000 1111"}).status_code)
    threads = [threading.Thread(target=go, args=(u, n)) for n, u in enumerate(urls)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sorted(statuses) == [201] + [409] * (len(urls) - 1)
    assert len(customers()) == 1


# ── Search and vehicles ────────────────────────────────────────────────────

def test_search_finds_customers_by_any_registered_vehicle_and_any_phone_spelling(app, client, auth_headers):
    cid = customer(phone="+27 82 123 4567")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'CA123456')", cid)
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'CY98765')", cid)
    for term in ("ca 123", "CY98", "0821234567", "082 123", "Mokoena"):
        hits = client.get(f"/customers/search?q={term}").json
        assert [h["id"] for h in hits] == [cid], term
        assert hits[0]["vehicles"] == ["CA123456", "CY98765"]
        assert [h["id"] for h in client.get(f"/quotations/api/customers?q={term}").json] == [cid], term
        assert [h["id"] for h in client.get(f"/jobs/api/customers?q={term}").json] == [cid], term
    assert "Mokoena" in client.get("/customers/?q=cy98").get_data(as_text=True)


def test_registrations_typed_on_customers_become_vehicles_unless_ambiguous(app, client, auth_headers):
    """Historical data: copied once, only when unambiguous; customer records themselves are never changed."""
    solo = customer(name="Solo", phone="", reg="CA 111 222, cy 333-444")
    twin_a = customer(name="Twin A", phone="", reg="GP 555")
    twin_b = customer(name="Twin B", phone="", reg="gp555")
    owner = customer(name="Owner", phone="")
    claimer = customer(name="Claimer", phone="", reg="ND 777")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'ND777')", owner)
    q("INSERT INTO customers (name, phone, vehicle_registration) VALUES ('Junk', '', 'n/a ???')")
    before = q("SELECT * FROM customers ORDER BY id")
    client.get("/customers/")                                            # first use runs the one-time copy
    vehicles = {r["registration"]: r["customer_id"] for r in q("SELECT * FROM vehicles")}
    assert vehicles == {"CA111222": solo, "CY333444": solo, "ND777": owner}
    assert q("SELECT * FROM customers ORDER BY id") == before
    assert get_setting(TID, "customer_vehicles_synced") == "1"
    for cid, other in [(twin_a, "Twin B"), (twin_b, "Twin A"), (claimer, "Owner")]:
        page = client.get(f"/customers/{cid}").get_data(as_text=True)
        assert "vehicle-conflict" in page and other in page, cid
    assert "vehicle-conflict" not in client.get(f"/customers/{solo}").get_data(as_text=True)
    q("DELETE FROM vehicles WHERE registration='CA111222'")
    client.get("/customers/")                                            # runs once only
    assert "CA111222" not in {r["registration"] for r in q("SELECT * FROM vehicles")}


def test_multiple_vehicles_per_customer_and_conflicts_are_refused_not_moved(app, client, auth_headers):
    cid, other = customer(), customer(name="Other", phone="")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'ZZ1')", other)
    for reg in ("CA 1", "CA 2"):
        client.post(f"/customers/{cid}/vehicles", data={"registration": reg, "make": "Toyota"})
    refused = client.post(f"/customers/{cid}/vehicles", data={"registration": "zz 1"}, follow_redirects=True)
    assert "belongs to another customer" in refused.get_data(as_text=True)
    assert {r["registration"]: r["customer_id"] for r in q("SELECT * FROM vehicles")} == {"ZZ1": other, "CA1": cid, "CA2": cid}


def test_adding_or_editing_a_customer_registers_vehicles_and_flags_conflicts(app, client, auth_headers):
    owner = customer(name="Owner", phone="")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'WP12')", owner)
    response = client.post("/customers/add", data={"name": "New", "phone": "071 222 3333",
                                                   "vehicle_registration": "WP 12, WP 13"}, follow_redirects=True)
    assert "already registered to Owner" in response.get_data(as_text=True)
    new = q("SELECT id, vehicle_registration FROM customers WHERE name='New'")[0]
    assert new["vehicle_registration"] == "WP 12, WP 13"                 # kept as typed
    assert {r["registration"]: r["customer_id"] for r in q("SELECT * FROM vehicles")} == {"WP12": owner, "WP13": new["id"]}
    client.post(f"/customers/{new['id']}/edit", data={"name": "New", "phone": "071 222 3333",
                                                      "vehicle_registration": "WP 13, WP 14"})
    assert "WP14" in {r["registration"] for r in q("SELECT * FROM vehicles WHERE customer_id=?", new["id"])}


def test_pos_new_customer_registration_becomes_a_vehicle(app, client, auth_headers):
    created = pos_add(client, name="Pos Person", phone="072 000 1234", vehicle_registration="ec 55 66")
    assert created.status_code == 201
    assert q("SELECT registration FROM vehicles WHERE customer_id=?", created.json["customer"]["id"]) == [{"registration": "EC5566"}]


# ── Debtors ────────────────────────────────────────────────────────────────

def debtor(name="Thabo Mokoena", phone="082 123 4567", email="", owed=1000, customer_id=None, paid=0):
    return q("""INSERT INTO debtors (name, phone, email, amount_owed, date_of_purchase, customer_id, total_paid_to_date)
                VALUES (?,?,?,?,?,?,?)""", name, phone, email, owed, TODAY.isoformat(), customer_id, paid)


def test_add_debtor_linked_to_an_existing_customer(app, client, auth_headers):
    cid = customer()
    client.post("/debtors/add", data={"customer_id": str(cid), "name": "Thabo Mokoena", "phone": "082 123 4567",
                                      "amount_owed": "750", "date_of_purchase": TODAY.isoformat(), "reminder_days": "14"})
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": cid}]
    assert "750.00" in client.get(f"/customers/{cid}").get_data(as_text=True)


def test_add_debtor_can_explicitly_create_a_customer(app, client, auth_headers):
    client.post("/debtors/add", data={"create_customer": "1", "name": "New Debtor", "phone": "079 111 2222",
                                      "email": "nd@mail.test", "amount_owed": "300", "reminder_days": "14",
                                      "date_of_purchase": TODAY.isoformat()})
    made = customers()
    assert [(c["name"], c["phone"], c["email"]) for c in made] == [("New Debtor", "079 111 2222", "nd@mail.test")]
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": made[0]["id"]}]


def test_add_debtor_with_an_existing_phone_is_saved_unlinked_and_offers_the_customer(app, client, auth_headers):
    cid = customer()
    response = client.post("/debtors/add", data={"create_customer": "1", "name": "T Mokoena", "phone": "0821234567",
                                                 "amount_owed": "300", "reminder_days": "14",
                                                 "date_of_purchase": TODAY.isoformat()})
    did = q("SELECT id, customer_id FROM debtors")[0]
    assert did["customer_id"] is None and len(customers()) == 1
    assert response.headers["Location"].endswith(f"/debtors/{did['id']}/detail")
    page = client.get(f"/debtors/{did['id']}/detail").get_data(as_text=True)
    assert "Link to Thabo Mokoena" in page and "same phone number" in page and "cannot be created" in page


def test_imported_debtors_are_never_linked_automatically(app, client, auth_headers):
    cid = customer()
    did = debtor()                                                        # e.g. from an import: same phone, no link
    page = client.get("/debtors/customer-links").get_data(as_text=True)
    assert "Link to Thabo Mokoena" in page and "same phone number" in page
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": None}]
    assert "Link to customers (1)" in client.get("/debtors/").get_data(as_text=True)
    client.post(f"/debtors/{did}/link-customer", data={"customer_id": str(cid), "next": "/debtors/customer-links"})
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": cid}]
    assert "Every debtor is linked" in client.get("/debtors/customer-links").get_data(as_text=True)


def test_create_customer_from_debtor_respects_similar_customers(app, client, auth_headers):
    customer(name="Anna Smith", phone="")
    did = debtor(name="Anna Smith", phone="")
    refused = client.post(f"/debtors/{did}/create-customer", follow_redirects=True).get_data(as_text=True)
    assert "Similar customers already exist" in refused and len(customers()) == 1
    client.post(f"/debtors/{did}/create-customer", data={"confirm_similar": "1"})
    assert len(customers()) == 2 and q("SELECT customer_id FROM debtors")[0]["customer_id"] == customers()[1]["id"]


def test_link_refuses_unknown_customers_and_other_shops(app, client, auth_headers):
    add_other_shop()
    foreign = customer(name="Elsewhere", phone="", tid=OTHER)
    did = debtor()
    for value in (str(foreign + 50), "abc", ""):
        response = client.post(f"/debtors/{did}/link-customer", data={"customer_id": value}, follow_redirects=True)
        assert ("Customer not found" in response.get_data(as_text=True)
                or "Choose a customer" in response.get_data(as_text=True))
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": None}]
    assert "Elsewhere" not in json.dumps(client.get("/customers/search?q=Elsewhere").json)


# ── POS credit debtors ─────────────────────────────────────────────────────

@pytest.mark.parametrize("phone, email, sms, expected", [
    ("082 123 4567", "t@mail.test", False, "email"),
    ("082 123 4567", "", False, "email"),
    ("082 123 4567", "", True, "sms"),
])
def test_pos_credit_debtors_carry_the_customers_contact_details(app, client, auth_headers, phone, email, sms, expected):
    if sms:
        save_setting(TID, "twilio_account_sid", "AC123")
    cid = customer(phone=phone, email=email)
    pid = product()
    complete_sale(TID, "k1", [{"type": "product", "id": pid, "quantity": 1}], customer_id=cid, payment_method="credit")
    d = q("SELECT name, phone, email, customer_id, notify_method FROM debtors")[0]
    assert d == {"name": "Thabo Mokoena", "phone": phone, "email": email, "customer_id": cid, "notify_method": expected}
    assert get_setting(TID, "reminders_enabled", "0") == "0"           # reminders are not switched on


def test_a_pos_credit_debt_stays_with_the_sales_customer(app, client, auth_headers):
    cid, other = customer(), customer(name="Other", phone="")
    complete_sale(TID, "k2", [{"type": "product", "id": product(), "quantity": 1}], customer_id=cid, payment_method="credit")
    did = q("SELECT id FROM debtors")[0]["id"]
    page = client.post(f"/debtors/{did}/link-customer", data={"customer_id": str(other)}, follow_redirects=True)
    assert "cannot be linked to a different customer" in page.get_data(as_text=True)
    assert q("SELECT customer_id FROM debtors") == [{"customer_id": cid}]


# ── Quotations ─────────────────────────────────────────────────────────────

def typed_quote(phone="082 123 4567", name="Walk In Wanda"):
    from app.services import quotations as engine
    pid = product(code=f"Q-{phone[-4:]}-{name[:3]}", price=100.0)
    created = engine.create_quotation(TID, {
        "customer_name": name, "customer_phone": phone, "quote_date": TODAY.isoformat(),
        "expiry_date": (TODAY + timedelta(days=10)).isoformat(),
        "items": [{"item_type": "product", "product_id": pid, "quantity": 1, "unit_price": 100.0, "discount_pct": 0}]},
        "tester", True)
    engine.set_status(TID, created["id"], "sent", "tester")
    engine.set_status(TID, created["id"], "accepted", "tester")
    return created["id"]


def test_typed_name_quotation_needs_a_customer_for_credit_only(app, client, auth_headers):
    save_setting(TID, "quote_staff_can_convert", "1")
    cash_q, credit_q = typed_quote(phone="", name="Cash Only"), typed_quote(phone="071 999 0000")
    cash = client.post(f"/quotations/{cash_q}/convert", json={"payment_method": "cash"})
    assert cash.status_code in (200, 201) and cash.json["success"]                   # anonymous cash sale still works
    assert q("SELECT customer_id FROM invoices") == [{"customer_id": None}]
    refused = client.post(f"/quotations/{credit_q}/convert", json={"payment_method": "credit"})
    assert refused.status_code == 400 and "Link this quotation to a customer" in refused.json["error"]
    page = client.get(f"/quotations/{credit_q}").get_data(as_text=True)
    assert "Not linked to a customer" in page and "link a customer first" in page
    client.post(f"/quotations/{credit_q}/create-customer")
    made = q("SELECT id, name, phone FROM customers")
    assert made[0]["name"] == "Walk In Wanda" and made[0]["phone"] == "071 999 0000"
    done = client.post(f"/quotations/{credit_q}/convert", json={"payment_method": "credit"})
    assert done.json["success"]
    invoice = q("SELECT customer_id, debtor_id FROM invoices WHERE customer_id IS NOT NULL")[0]
    assert invoice["customer_id"] == made[0]["id"] and invoice["debtor_id"]
    assert q("SELECT customer_id, phone FROM debtors") == [{"customer_id": made[0]["id"], "phone": "071 999 0000"}]


def test_quotation_link_suggests_the_existing_customer_and_never_duplicates(app, client, auth_headers):
    cid = customer()
    qid = typed_quote(phone="+27 82 123 4567")
    page = client.get(f"/quotations/{qid}").get_data(as_text=True)
    assert "Link to Thabo Mokoena" in page and "cannot be created" in page
    refused = client.post(f"/quotations/{qid}/create-customer", follow_redirects=True).get_data(as_text=True)
    assert "already belongs to a customer" in refused and len(customers()) == 1
    client.post(f"/quotations/{qid}/link-customer", data={"customer_id": str(cid)})
    header = q("SELECT customer_id, customer_name FROM quotations WHERE id=?", qid)[0]
    assert header == {"customer_id": cid, "customer_name": "Walk In Wanda"}       # the issued document is unchanged
    again = client.post(f"/quotations/{qid}/link-customer", data={"customer_id": str(cid)}, follow_redirects=True)
    assert "already linked" in again.get_data(as_text=True)


def test_converted_quotations_cannot_be_relinked(app, client, auth_headers):
    save_setting(TID, "quote_staff_can_convert", "1")
    qid = typed_quote(phone="")
    client.post(f"/quotations/{qid}/convert", json={"payment_method": "cash"})
    cid = customer()
    response = client.post(f"/quotations/{qid}/link-customer", data={"customer_id": str(cid)}, follow_redirects=True)
    assert "already been converted" in response.get_data(as_text=True)
    assert q("SELECT customer_id FROM quotations") == [{"customer_id": None}]


# ── Profile ────────────────────────────────────────────────────────────────

def test_profile_shows_the_whole_customer_history(app, client, auth_headers):
    from app.services import quotations as engine
    cid = customer(email="t@mail.test")
    complete_sale(TID, "s1", [{"type": "product", "id": product("P1"), "quantity": 1}], customer_id=cid, payment_method="cash")
    complete_sale(TID, "s2", [{"type": "product", "id": product("P2"), "quantity": 1}], customer_id=cid, payment_method="credit")
    q("UPDATE invoices SET status='voided' WHERE invoice_number=(SELECT MIN(invoice_number) FROM invoices)")
    credit_debt = q("SELECT id FROM debtors")[0]["id"]
    from app.tenant_db import add_payment
    add_payment(TID, credit_debt, 200, TODAY.isoformat(), "eft", "first part")
    settled = debtor(owed=400, customer_id=cid, paid=400)
    q("UPDATE debtors SET is_paid=1 WHERE id=?", settled)
    created = engine.create_quotation(TID, {"customer_id": cid, "quote_date": TODAY.isoformat(),
                                            "expiry_date": (TODAY + timedelta(days=5)).isoformat(),
                                            "items": [{"item_type": "custom", "description": "Fit", "quantity": 1,
                                                       "unit_price": 50, "discount_pct": 0}]}, "tester", True)
    q("INSERT INTO vehicles (customer_id, registration, make) VALUES (?, 'CA4321', 'VW')", cid)
    page = client.get(f"/customers/{cid}").get_data(as_text=True)
    for section in ("customer-vehicles", "customer-sales", "customer-quotations", "workshop-history", "customer-debts",
                    "customer-payments"):
        assert f'id="{section}"' in page, section
    assert "CA4321" in page and created["quotation_number"] in page
    assert 'id="viewInDebtors"' in page and f"/debtors/{credit_debt}/detail" in page
    badges = page.split('class="badge invoice-status ')[1:]
    assert sorted(b.split('"')[0] for b in badges) == ["bg-danger", "bg-success"]
    assert ">Voided<" in page and "Settled" in page and "Outstanding" in page and "first part" in page
    assert "R 200.00" in page


def test_historical_customers_and_debtors_still_work(app, client, auth_headers):
    """Old rows: missing phone and email, a malformed email, debtors without a customer, odd registrations."""
    old = q("INSERT INTO customers (name, phone, email, vehicle_registration) VALUES ('Legacy', NULL, 'n/a', 'see notes')")
    debtor(name="Old Debtor", phone="", owed=99)
    assert client.get("/customers/").status_code == 200
    assert client.get(f"/customers/{old}").status_code == 200
    assert client.get("/debtors/").status_code == 200 and client.get("/debtors/customer-links").status_code == 200
    edit = client.post(f"/customers/{old}/edit", data={"name": "Legacy", "phone": "", "email": "n/a",
                                                     "vehicle_registration": "see notes", "notes": "still editable"})
    assert edit.status_code == 302
    assert q("SELECT email, notes FROM customers WHERE id=?", old) == [{"email": "n/a", "notes": "still editable"}]
    bad = client.post(f"/customers/{old}/edit", data={"name": "Legacy", "email": "still bad"}, follow_redirects=True)
    assert "valid email" in bad.get_data(as_text=True)


# ── In Chrome ──────────────────────────────────────────────────────────────

def test_link_a_debtor_by_search_and_open_the_profile(live):
    cid = customer(name="Grace Ndlovu", phone="061 222 3333")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'GP77XY')", cid)
    did = debtor(name="G. Ndlovu", phone="", owed=550)
    with sync_playwright() as p:
        for viewport in ({"width": 1366, "height": 800}, {"width": 390, "height": 844}):
            q("UPDATE debtors SET customer_id=NULL")
            browser, page, errors = _login(p, live, viewport)
            page.goto(f"{live['base']}/debtors/{did}/detail")
            panel = page.locator("#debtorCustomer")
            expect(panel).to_contain_text("Not linked to a customer")
            panel.locator('input[type="search"]').fill("gp77")
            result = panel.locator(".customer-link-results button", has_text="Grace Ndlovu")
            expect(result).to_contain_text("GP77XY")
            page.once("dialog", lambda d: d.accept())
            result.click()
            page.wait_for_load_state()
            expect(page.locator("#debtorCustomer")).to_contain_text("Linked to Grace Ndlovu")
            page.locator("#debtorCustomer a", has_text="Grace Ndlovu").click()
            expect(page.locator("#customer-debts")).to_contain_text("550.00")
            expect(page.locator("#customer-vehicles")).to_contain_text("GP77XY")
            assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
            assert not errors, errors
            browser.close()


def test_pos_offers_similar_customers_before_creating(live):
    """The POS new-customer dialog: a same-name customer can be selected instead of creating a duplicate."""
    customer(name="Zanele Mthembu", phone="")
    make_admin()
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 1366, "height": 800})
        page.goto(live["base"] + "/pos/")
        page.click("#newCustomerBtn")
        expect(page.locator("#newCustomerModal")).to_be_visible()
        page.fill("#newCustomerName", "Zanele Mthembu")
        page.once("dialog", lambda d: d.accept("1"))                    # pick the suggested existing customer
        page.click("#saveCustomerBtn")
        expect(page.locator("#newCustomerModal")).to_be_hidden()
        assert len(customers()) == 1
        assert not errors, errors
        browser.close()


# ── Deployment safeguards ──────────────────────────────────────────────────

def _ledger(pid):
    return {"invoices": q("SELECT COUNT(*) n FROM invoices")[0]["n"],
            "debtors": q("SELECT COUNT(*) n FROM debtors")[0]["n"],
            "stock": q("SELECT current_stock FROM products WHERE id=?", pid)[0]["current_stock"]}


def _credit_quote(cid, qty=2):
    from app.services import quotations as engine
    pid = product(code="CR-1", price=100.0, stock=10)
    created = engine.create_quotation(TID, {
        "customer_id": cid, "quote_date": TODAY.isoformat(), "expiry_date": (TODAY + timedelta(days=10)).isoformat(),
        "items": [{"item_type": "product", "product_id": pid, "quantity": qty, "unit_price": 100.0, "discount_pct": 0}]},
        "tester", True)
    engine.set_status(TID, created["id"], "sent", "tester")
    engine.set_status(TID, created["id"], "accepted", "tester")
    return created["id"], pid


def test_repeated_credit_conversion_creates_one_sale_one_debtor_one_stock_deduction(app, client, auth_headers):
    save_setting(TID, "quote_staff_can_convert", "1")
    qid, pid = _credit_quote(customer())
    first = client.post(f"/quotations/{qid}/convert", json={"payment_method": "credit"}).json
    for _ in range(3):
        again = client.post(f"/quotations/{qid}/convert", json={"payment_method": "credit"}).json
        assert again["success"] and again["duplicate"] and again["invoice_id"] == first["invoice_id"]
    assert _ledger(pid) == {"invoices": 1, "debtors": 1, "stock": 8}
    assert q("SELECT amount_owed FROM debtors") == [{"amount_owed": 200.0}]


def test_simultaneous_credit_conversions_create_one_sale_one_debtor_one_stock_deduction(app):
    from app.main_db import get_conn as main_conn
    from app.services import quotations as engine
    conn = main_conn()
    conn.execute("INSERT INTO tenants (id, business_name, username, password_hash) VALUES (10, 'Shop', 'u', 'x')")
    conn.commit(); conn.close()
    qid, pid = _credit_quote(customer())
    barrier, results, errors = threading.Barrier(8), [], []

    def go():
        barrier.wait()
        try:
            results.append(engine.convert_to_sale(TID, qid, "cashier", "credit")["invoice_id"])
        except Exception as exc:                                       # a refused duplicate is acceptable, not a sale
            errors.append(str(exc))
    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert results and len(set(results)) == 1, (results, errors)
    assert _ledger(pid) == {"invoices": 1, "debtors": 1, "stock": 8}
    assert q("SELECT status, converted_invoice_id FROM quotations") == [{"status": "converted",
                                                                          "converted_invoice_id": results[0]}]


def _debtor_financials(did):
    from app.tenant_db import get_debtor_payment_summary
    row = q("SELECT * FROM debtors WHERE id=?", did)[0]
    row.pop("customer_id"); row.pop("updated_at", None)
    return {"debtor": row, "payments": q("SELECT * FROM payment_history WHERE debtor_id=? ORDER BY id", did),
            "summary": get_debtor_payment_summary(TID, did),
            "all_debtors": sorted((d["id"], d["amount_owed"], d["total_paid_to_date"], d["is_paid"])
                                  for d in q("SELECT * FROM debtors"))}


@pytest.mark.parametrize("how", ["link", "create"])
def test_linking_a_debtor_never_changes_its_money(app, client, auth_headers, how):
    from app.tenant_db import add_payment, customer_total_outstanding
    cid = customer(name="Existing", phone="")
    did = debtor(name="Mpho Sithole", phone="074 333 2222", owed=1500)
    other = debtor(name="Someone Else", phone="", owed=90)
    add_payment(TID, did, 400, TODAY.isoformat(), "eft", "deposit")
    add_payment(TID, did, 100, TODAY.isoformat(), "cash", "")
    before = _debtor_financials(did)
    if how == "link":
        client.post(f"/debtors/{did}/link-customer", data={"customer_id": str(cid)})
        target = cid
    else:
        client.post(f"/debtors/{did}/create-customer")
        target = q("SELECT id FROM customers WHERE name='Mpho Sithole'")[0]["id"]
    assert q("SELECT customer_id FROM debtors WHERE id=?", did) == [{"customer_id": target}]
    assert _debtor_financials(did) == before
    assert q("SELECT customer_id FROM debtors WHERE id=?", other) == [{"customer_id": None}]
    assert customer_total_outstanding(TID, target) == pytest.approx(1000.0)


def test_vehicle_copy_is_all_or_nothing(app, client, auth_headers):
    customer(name="A", phone="", reg="AA 111")
    customer(name="B", phone="", reg="BB 222")
    q("CREATE TRIGGER fail_copy BEFORE INSERT ON vehicles WHEN NEW.registration='BB222' "
      "BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    from app.services.customer_rules import sync_legacy_vehicles
    with pytest.raises(Exception, match="injected failure"):
        sync_legacy_vehicles(TID)
    assert q("SELECT * FROM vehicles") == [] and get_setting(TID, "customer_vehicles_synced", "") == ""
    q("DROP TRIGGER fail_copy")
    sync_legacy_vehicles(TID)
    assert sorted(r["registration"] for r in q("SELECT registration FROM vehicles")) == ["AA111", "BB222"]


def test_vehicle_copy_is_safe_to_repeat_and_run_at_once(app):
    from app.services.customer_rules import sync_legacy_vehicles
    owner = customer(name="Owner", phone="")
    q("INSERT INTO vehicles (customer_id, registration) VALUES (?, 'KZN1')", owner)
    customer(name="Typed A", phone="", reg="KZN 1, FS 9")
    customer(name="Typed B", phone="", reg="LP 5")
    customer(name="Typed C", phone="", reg="lp-5")
    customers_before = q("SELECT * FROM customers ORDER BY id")
    barrier = threading.Barrier(6)

    def go():
        barrier.wait()
        sync_legacy_vehicles(TID)
    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    save_setting(TID, "customer_vehicles_synced", "")                  # even a forced re-run adds nothing new
    sync_legacy_vehicles(TID)
    vehicles = sorted((r["registration"], r["customer_id"]) for r in q("SELECT * FROM vehicles"))
    typed_a = q("SELECT id FROM customers WHERE name='Typed A'")[0]["id"]
    assert vehicles == [("FS9", typed_a), ("KZN1", owner)]             # conflicts are left for a person to resolve
    assert q("SELECT * FROM customers ORDER BY id") == customers_before
    from app.services.customer_rules import vehicle_conflicts
    conn = get_conn(TID)
    try:
        flagged = {c["registration"] for name in ("Typed A", "Typed B", "Typed C")
                   for c in vehicle_conflicts(conn, dict(conn.execute("SELECT * FROM customers WHERE name=?",
                                                                       (name,)).fetchone()))}
    finally:
        conn.close()
    assert flagged == {"KZN1", "LP5"}
