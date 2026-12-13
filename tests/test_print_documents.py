"""Printed documents print the saved amounts: POS receipts (80/58 mm, A4), A4 invoices and PDFs, debtor statements
and purchase orders. All data is synthetic."""
import io

from pypdf import PdfReader

from test_job_cards import seed
from test_job_cards_ui import add_tenant, app, client, staff  # noqa: F401  (shared fixtures)
from app.tenant_db import add_payment, add_product, complete_sale, get_conn, save_setting


def _shop(tid):
    seed(tid)
    save_setting(tid, "shop_address", "12 Synthetic Road, Durban")
    save_setting(tid, "shop_phone", "031 000 0000")
    tyre = add_product(tid, "MIC2055516PRI4", "Primacy 4 91V", current_stock=10, selling_price=1899.99,
                       brand="Michelin", tyre_size="205/55R16", pattern="Primacy 4")
    valve = add_product(tid, "VALVE", "Valve", current_stock=50, selling_price=12.5)
    return tyre, valve


def _pdf_text(data):
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


def test_cash_sale_receipt_and_invoice_print_the_saved_amounts(staff, client):
    tyre, valve = _shop(staff)
    sale = complete_sale(staff, "print-cash", [{"type": "product", "id": tyre, "quantity": 3},
                                               {"type": "product", "id": valve, "quantity": 4}],
                         customer_id=1, payment_method="card", discount=100)
    iid = sale["invoice_id"]
    conn = get_conn(staff)
    saved = dict(conn.execute("SELECT * FROM invoices WHERE id=?", (iid,)).fetchone())
    conn.close()
    assert (saved["subtotal"], saved["discount"], saved["total"]) == (5749.97, 100.0, 5649.97)

    for fmt, page_rule in (("80", "size: 80mm 297mm"), ("58", "size: 58mm 297mm"), ("a4", "size: A4")):
        html = client.get(f"/pos/receipt/{iid}?format={fmt}").get_data(as_text=True)
        assert page_rule in html
        for text in (sale["invoice_number"], "Thabo Mokoena", "Primacy 4 91V", "5699.97", "50.00", "5749.97",
                     "-100.00", "5649.97", "PAID (CARD)", "12 Synthetic Road"):
            assert text in html, (fmt, text)

    html = client.get(f"/pos/invoice/{iid}").get_data(as_text=True)
    for text in ("INVOICE", sale["invoice_number"], "Thabo Mokoena", "Michelin 205/55R16 Primacy 4", "SKU MIC2055516PRI4",
                 "R1,899.99", "R5,699.97", "R5,749.97", "-R100.00", "R5,649.97", "PAID", "size: A4"):
        assert text in html, text

    pdf = client.get(f"/pos/invoice/{iid}/pdf")
    assert pdf.headers["Content-Type"] == "application/pdf"
    assert f'filename="{sale["invoice_number"]}.pdf"' in pdf.headers["Content-Disposition"]
    text = _pdf_text(pdf.data)
    for part in ("INVOICE", sale["invoice_number"], "Thabo Mokoena", "R1,899.99", "R5,699.97", "R5,749.97",
                 "-R100.00", "R5,649.97", "PAID", "Total"):
        assert part in text, part
    assert "Disc %" not in text and "Valid until" not in text


def test_credit_sale_statement_shows_charge_payments_and_saved_balance(staff, client):
    tyre, _ = _shop(staff)
    sale = complete_sale(staff, "print-credit", [{"type": "product", "id": tyre, "quantity": 2}],
                         customer_id=1, payment_method="credit")
    iid, did = sale["invoice_id"], sale["debtor_id"]
    assert did
    add_payment(staff, did, 1000.0, payment_date="2026-12-10", payment_method="eft")

    receipt = client.get(f"/pos/receipt/{iid}").get_data(as_text=True)
    assert "NOT PAID - ON ACCOUNT" in receipt and "Balance owing: R 2799.98" in receipt

    html = client.get(f"/debtors/{did}/statement").get_data(as_text=True)
    for text in ("STATEMENT", "Thabo Mokoena", f"Invoice {sale['invoice_number']}", "R3,799.98", "Payment (EFT)",
                 "R1,000.00", "R2,799.98", "Amount due", "size: A4", "12 Synthetic Road"):
        assert text in html, text

    conn = get_conn(staff)
    conn.execute("UPDATE debtors SET is_paid=1, status='PAID' WHERE id=?", (did,))
    conn.commit()
    conn.close()
    html = client.get(f"/debtors/{did}/statement").get_data(as_text=True)
    assert "Marked as paid" in html and "R0.00" in html
    assert "PAID" in client.get(f"/pos/receipt/{iid}").get_data(as_text=True)


def test_documents_are_tenant_scoped_and_unknown_ids_are_refused(staff, client):
    tyre, _ = _shop(staff)
    sale = complete_sale(staff, "print-own", [{"type": "product", "id": tyre, "quantity": 1}], customer_id=1)
    other = 11
    add_tenant(other, "othershop")
    other_tyre, _ = _shop(other)
    foreign = complete_sale(other, "print-other", [{"type": "product", "id": other_tyre, "quantity": 1}], customer_id=1)
    assert client.get(f"/pos/receipt/{sale['invoice_id']}").status_code == 200
    # The other shop's invoice id does not exist in this shop's database.
    missing = foreign["invoice_id"] + 50
    for url in (f"/pos/receipt/{missing}", f"/pos/invoice/{missing}", f"/pos/invoice/{missing}/pdf"):
        assert client.get(url).status_code == 404, url
    conn = get_conn(staff)
    conn.execute("UPDATE invoices SET status='voided' WHERE id=?", (sale["invoice_id"],))
    conn.commit()
    conn.close()
    assert client.get(f"/pos/invoice/{sale['invoice_id']}").status_code == 404
    assert client.get("/debtors/9999/statement").status_code == 302


def test_purchase_order_print_matches_the_screen(staff, client):
    seed(staff)
    add_product(staff, "LOW1", "Low tyre", current_stock=1, reorder_level=4, last_cost_price=850.5)
    add_product(staff, "OUT1", "Out tyre", current_stock=0, reorder_level=2, last_cost_price=1000)
    screen = client.get("/purchase-orders/").get_data(as_text=True)
    assert "R 5953.50" in screen and "R 4000.00" in screen and "R 9953.50" in screen
    assert "Print purchase order" in screen
    html = client.get("/purchase-orders/print").get_data(as_text=True)
    for text in ("PURCHASE ORDER", "LOW1", "Low tyre", "R850.50", "R5,953.50", "OUT1", "R4,000.00", "R9,953.50",
                 "size: A4"):
        assert text in html, text


def test_print_links_are_shown_where_invoices_and_debtors_appear(staff, client):
    tyre, _ = _shop(staff)
    sale = complete_sale(staff, "print-links", [{"type": "product", "id": tyre, "quantity": 1}],
                         customer_id=1, payment_method="credit")
    assert f"/pos/invoice/{sale['invoice_id']}" in client.get("/customers/1").get_data(as_text=True)
    assert f"/debtors/{sale['debtor_id']}/statement" in client.get(f"/debtors/{sale['debtor_id']}/detail").get_data(as_text=True)
    pos = client.get("/pos/").get_data(as_text=True)
    assert "showReceiptBar(data.invoice_id" in pos and "?format=58" in pos
