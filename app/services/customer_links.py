"""Linking debtors and typed-name quotations to the shop's customers.

Nothing is linked automatically. Matching phone numbers, emails and names are offered as suggestions; the user links
to an existing customer or explicitly creates a new one from the record's details (through the shared customer rules,
so an existing phone number is never duplicated).
"""
from app.tenant_db import get_conn

from .customer_rules import CustomerError, create_customer, matches


class LinkError(ValueError):
    pass


def _customer(conn, customer_id):
    try:
        cid = int(customer_id)
    except (TypeError, ValueError):
        raise LinkError("Choose a customer")
    row = conn.execute("SELECT id, name, phone, email FROM customers WHERE id=?", (cid,)).fetchone()
    if not row:
        raise LinkError("Customer not found")
    return dict(row)


def suggestions(conn, phone="", email="", name=""):
    """Customers matching a record: the same phone number first, then the same email or name."""
    found = matches(conn, phone, email, name)
    return ([found["phone"]] if found["phone"] else []) + found["similar"]


# ── Debtors ──────────────────────────────────────────────────────────────────

def _debtor(conn, did):
    row = conn.execute("SELECT * FROM debtors WHERE id=?", (int(did),)).fetchone()
    if not row:
        raise LinkError("Debtor not found")
    return dict(row)


def _check_debtor_change(conn, debtor, customer_id):
    """A debt created by a POS credit sale stays with the sale's customer."""
    sale = conn.execute("SELECT invoice_number, customer_id FROM invoices WHERE debtor_id=? LIMIT 1",
                        (debtor["id"],)).fetchone()
    if sale and sale["customer_id"] and sale["customer_id"] != customer_id:
        raise LinkError(f"This debt comes from sale {sale['invoice_number']}, which belongs to another customer. "
                        "It cannot be linked to a different customer.")


def link_debtor(tid, did, customer_id):
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        debtor = _debtor(conn, did)
        customer = _customer(conn, customer_id)
        _check_debtor_change(conn, debtor, customer["id"])
        conn.execute("UPDATE debtors SET customer_id=? WHERE id=?", (customer["id"], debtor["id"]))
        conn.commit()
        return customer
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_customer_for_debtor(tid, did, confirm_similar=False):
    """Create a customer from the debtor's name, phone and email, and link the debtor to them."""
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        debtor = _debtor(conn, did)
        if debtor.get("customer_id"):
            raise LinkError("This debtor is already linked to a customer")
        created = create_customer(conn=conn, name=debtor["name"], phone=debtor.get("phone") or "",
                                  email=debtor.get("email") or "", confirm_similar=confirm_similar)
        customer = created["customer"]
        conn.execute("UPDATE debtors SET customer_id=? WHERE id=?", (customer["id"], debtor["id"]))
        conn.commit()
        return customer
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def debtor_link_state(tid, debtor):
    """The linked customer, or the suggestions to show for an unlinked debtor."""
    conn = get_conn(tid)
    try:
        if debtor.get("customer_id"):
            row = conn.execute("SELECT id, name, phone, email FROM customers WHERE id=?",
                               (debtor["customer_id"],)).fetchone()
            return {"customer": dict(row) if row else None, "suggestions": []}
        return {"customer": None, "suggestions": suggestions(conn, debtor.get("phone"), debtor.get("email"),
                                                              debtor.get("name"))}
    finally:
        conn.close()


def unlinked_debtors(tid, limit=300):
    """Debtors without a customer, each with its suggestions (same phone first)."""
    conn = get_conn(tid)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM debtors WHERE customer_id IS NULL ORDER BY is_paid ASC, name ASC LIMIT ?", (int(limit),))]
        total = conn.execute("SELECT COUNT(*) FROM debtors WHERE customer_id IS NULL").fetchone()[0]
        for d in rows:
            d["suggestions"] = suggestions(conn, d.get("phone"), d.get("email"), d.get("name"))
        return rows, total
    finally:
        conn.close()


def count_unlinked_debtors(tid):
    conn = get_conn(tid)
    try:
        return conn.execute("SELECT COUNT(*) FROM debtors WHERE customer_id IS NULL").fetchone()[0]
    finally:
        conn.close()


# ── Quotations ───────────────────────────────────────────────────────────────

def _quotation(conn, qid):
    row = conn.execute("SELECT * FROM quotations WHERE id=?", (int(qid),)).fetchone()
    if not row:
        raise LinkError("Quotation not found")
    quote = dict(row)
    if quote["status"] == "converted":
        raise LinkError("This quotation has already been converted to a sale")
    if quote["customer_id"]:
        raise LinkError("This quotation is already linked to a customer")
    return quote


def link_quotation(tid, qid, customer_id):
    """Link a typed-name quotation to an existing customer. The typed details stay on the quotation as issued."""
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        quote = _quotation(conn, qid)
        customer = _customer(conn, customer_id)
        conn.execute("UPDATE quotations SET customer_id=?, updated_at=datetime('now') WHERE id=?",
                     (customer["id"], quote["id"]))
        conn.commit()
        return customer
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def create_customer_for_quotation(tid, qid, confirm_similar=False):
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        quote = _quotation(conn, qid)
        created = create_customer(conn=conn, name=quote["customer_name"], phone=quote["customer_phone"],
                                  email=quote["customer_email"], confirm_similar=confirm_similar)
        customer = created["customer"]
        conn.execute("UPDATE quotations SET customer_id=?, updated_at=datetime('now') WHERE id=?",
                     (customer["id"], quote["id"]))
        conn.commit()
        return customer
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def quotation_suggestions(tid, quote):
    conn = get_conn(tid)
    try:
        return suggestions(conn, quote.get("customer_phone"), quote.get("customer_email"), quote.get("customer_name"))
    finally:
        conn.close()


__all__ = ["LinkError", "CustomerError", "link_debtor", "create_customer_for_debtor", "debtor_link_state",
           "unlinked_debtors", "count_unlinked_debtors", "link_quotation", "create_customer_for_quotation",
           "quotation_suggestions"]
