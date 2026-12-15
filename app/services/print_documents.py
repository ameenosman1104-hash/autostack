"""Read-only data for printed documents: POS receipts, A4 invoices, debtor statements and purchase orders.

Nothing here creates, changes or recalculates money. Every amount printed is the amount already saved:
invoice lines, subtotal, discount and total come from the invoice; a statement uses the debtor's saved debt,
recorded payments and the same outstanding balance the Debtors screen shows.
"""
from ..tenant_db import get_conn, get_low_stock_products, outstanding_balance

RECEIPT_FORMATS = {"80": "80 mm", "58": "58 mm", "a4": "A4"}


def invoice_document(tid, invoice_id):
    """One completed invoice in this tenant with its saved lines, or None."""
    conn = get_conn(tid)
    try:
        invoice = conn.execute("""SELECT i.*, c.name AS customer_name, c.phone AS customer_phone,
                                         c.email AS customer_email
                                  FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
                                  WHERE i.id = ?""", (int(invoice_id),)).fetchone()
        if invoice is None or invoice["status"] != "completed":
            return None
        rows = conn.execute("""SELECT ii.quantity, ii.unit_price, ii.total,
                                      COALESCE(p.name, p.code, s.name, 'Item') AS description,
                                      p.code AS code, p.brand, p.tyre_size, p.pattern
                               FROM invoice_items ii
                               LEFT JOIN products p ON p.id = ii.product_id
                               LEFT JOIN services s ON s.id = ii.service_id
                               WHERE ii.invoice_id = ? ORDER BY ii.id""", (int(invoice_id),)).fetchall()
        debtor = None
        if invoice["debtor_id"]:
            row = conn.execute("SELECT * FROM debtors WHERE id=?", (invoice["debtor_id"],)).fetchone()
            debtor = dict(row) if row else None
    finally:
        conn.close()

    paid = invoice["payment_status"] == "paid"
    balance = None
    waived = 0.0
    label = "PAID" if paid else "NOT PAID - ON ACCOUNT"
    if not paid and debtor is not None:
        balance = outstanding_balance(debtor)
        waived = round(float(debtor.get("total_waived") or 0), 2)
        received = round(float(debtor.get("total_paid_to_date") or 0), 2)
        paid = balance <= 0 and waived <= 0
        if paid:
            label = "PAID"
        elif balance <= 0:
            # Closed with part or all of it waived: that part was forgiven, not paid.
            label = f"SETTLED - {received:,.2f} PAID, {waived:,.2f} WAIVED"
    lines = []
    for position, r in enumerate(rows, start=1):
        lines.append({
            "position": position, "description": r["description"],
            "detail": " ".join(p for p in (r["brand"], r["tyre_size"], r["pattern"]) if p),
            "code": r["code"] or "", "quantity": r["quantity"], "unit_price": r["unit_price"], "total": r["total"],
        })
    return {
        "id": invoice["id"], "number": invoice["invoice_number"], "date": invoice["sale_date"],
        "time": (invoice["created_at"] or "")[11:16],
        "customer_name": invoice["customer_name"] or "", "customer_phone": invoice["customer_phone"] or "",
        "customer_email": invoice["customer_email"] or "",
        "lines": lines, "subtotal": invoice["subtotal"], "discount": invoice["discount"] or 0,
        "tax": invoice["tax"] or 0, "total": invoice["total"], "notes": invoice["notes"] or "",
        "payment_method": (invoice["payment_method"] or "").upper(), "paid": paid, "balance": balance,
        "waived": waived, "payment_label": label,
    }


def debtor_statement(tid, debtor_id):
    """A debtor's charge, recorded payments and outstanding balance, oldest first, or None."""
    conn = get_conn(tid)
    try:
        row = conn.execute("SELECT * FROM debtors WHERE id=?", (int(debtor_id),)).fetchone()
        if row is None:
            return None
        debtor = dict(row)
        invoices = [dict(r) for r in conn.execute(
            "SELECT id, invoice_number, sale_date, total FROM invoices WHERE debtor_id=? ORDER BY id", (debtor["id"],))]
        payments = [dict(r) for r in conn.execute(
            """SELECT id, payment_date, payment_method, amount_paid, notes, COALESCE(recorded_at_utc, created_at, '')
                      AS at FROM payment_history WHERE debtor_id=? ORDER BY payment_date, id""", (debtor["id"],))]
        waivers = [dict(r) for r in conn.execute(
            "SELECT business_date, waiver_type, amount, reason, waived_at_utc AS at FROM debt_waivers WHERE debtor_id=? "
            "ORDER BY id", (debtor["id"],))]
        customer = None
        if debtor.get("customer_id"):
            found = conn.execute("SELECT name, phone, email FROM customers WHERE id=?", (debtor["customer_id"],)).fetchone()
            customer = dict(found) if found else None
        cancelled = None
        if debtor.get("status") == "CANCELLED":
            cancelled = conn.execute("""SELECT created_at FROM sync_audit_log WHERE debtor_id=?
                                        AND sync_action='debt_cancelled' ORDER BY id DESC LIMIT 1""",
                                     (debtor["id"],)).fetchone()
            cancelled = (cancelled["created_at"] or "")[:10] if cancelled else ""
    finally:
        conn.close()

    charge = round(float(debtor["amount_owed"] or 0), 2)
    if invoices:
        label = "Invoice " + ", ".join(i["invoice_number"] for i in invoices)
    else:
        label = debtor.get("products_owed") or "Amount owed"
    entries = [{"date": (debtor.get("date_of_purchase") or debtor.get("created_at") or "")[:10],
                "description": label, "charge": charge, "payment": None}]
    balance = charge
    entries[0]["balance"] = balance
    # Payments and waivers in date order; a waiver is shown in its own column and is never counted as paid.
    moves = [(p["payment_date"] or "", p["at"] or "", 0, p) for p in payments]
    moves += [(w["business_date"] or "", w["at"] or "", 1, w) for w in waivers]
    for when, _at, kind, m in sorted(moves, key=lambda x: (x[0], x[1], x[2])):
        if kind == 0:
            amount = round(float(m["amount_paid"] or 0), 2)
            balance = round(balance - amount, 2)
            method = (m["payment_method"] or "").upper()
            entries.append({"date": when, "description": "Payment" + (f" ({method})" if method else ""),
                            "charge": None, "payment": amount, "waived": None, "balance": balance})
        else:
            amount = round(float(m["amount"] or 0), 2)
            balance = round(balance - amount, 2)
            kind_label = "voluntary discount" if m["waiver_type"] == "discount" else "bad debt written off"
            entries.append({"date": when, "description": f"Waived ({kind_label}): {m['reason']}",
                            "charge": None, "payment": None, "waived": amount, "balance": balance})
    if cancelled is not None:
        # A cancelled debt is closed without payment; the statement says so instead of showing an unexplained zero.
        entries.append({"date": cancelled, "description": "Debt cancelled", "charge": None, "payment": None,
                        "balance": 0.0})
        balance = 0.0
    outstanding = round(outstanding_balance(debtor), 2)
    if abs(balance - outstanding) > 0.005:
        # Marked as paid without a recorded payment for the remainder: show it, so the closing balance is the saved one.
        entries.append({"date": "", "description": "Marked as paid", "charge": None,
                        "payment": round(balance - outstanding, 2), "balance": outstanding})
    return {
        "debtor": debtor, "name": (customer or {}).get("name") or debtor["name"],
        "phone": debtor.get("phone") or (customer or {}).get("phone") or "",
        "email": debtor.get("email") or (customer or {}).get("email") or "",
        "entries": entries, "charged": charge,
        "paid": round(sum(e["payment"] or 0 for e in entries), 2),
        "waived": round(sum(e.get("waived") or 0 for e in entries), 2), "outstanding": outstanding,
        "due_date": debtor.get("due_date") or "",
    }


def purchase_order(tid):
    """The suggested reorder list the Purchase Orders screen shows, with the same quantities and estimates."""
    items = get_low_stock_products(tid)
    for item in items:
        item["suggested_qty"] = max(1.0, item["reorder_level"] * 2 - item["current_stock"])
        item["est_total"] = item["suggested_qty"] * item["previous_cost_price"]
    return {"items": items, "total": sum(i["est_total"] for i in items)}
