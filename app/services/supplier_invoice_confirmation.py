"""Exactly-once tenant-local receiving. All writes share one SQLite transaction."""
import hashlib
import json
import re
import sqlite3
from decimal import ROUND_HALF_UP, Decimal

from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from pydantic import ValidationError

from app.tenant_db import get_conn
from app.services.supplier_invoice_review import (INPUT_VAT_SETTING, ReviewDraft, ReviewError, _invoice, normalized,
                                                  shop_input_vat_recoverable)
from app.services.supplier_invoice_vat import line_vat_problem, needs_vat_confirmation, scanned_vat


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="supplier-invoice-confirmation-v1")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


CENT, COST_PLACES = Decimal("0.01"), Decimal("0.0001")
LATER_DRAFT_FIELDS = ("discount", "discount_vat", "discount_scope", "discount_vat_source", "line_totals_include_vat_source",
                      "default_vat_rate", "default_vat_rate_source", "supplier_charges_vat", "vat_confirmed",
                      "scan_vat_corrected", "input_vat_recoverable")
LATER_LINE_FIELDS = ("discount_applies", "vat_rate", "vat_rate_source", "vat_source", "vat_treatment", "unit_price")


def _rate(item):
    return None if item.vat_rate is None else f"{item.vat_rate.normalize():f}"
DISCOUNT_SCOPES = {"invoice": "Entire invoice", "stock": "Stock products only", "selected": "Selected invoice items only"}


def _split(total, weights):
    """Split total (in cents) in proportion to weights; rounding cents go to the largest weight so shares add up exactly."""
    base = sum(weights)
    if not total or not base:
        return [Decimal("0.00")] * len(weights)
    shares = [(total * w / base).quantize(CENT, ROUND_HALF_UP) for w in weights]
    largest = max(range(len(weights)), key=lambda i: weights[i])
    shares[largest] += total - sum(shares)
    return shares


def allocate_discount(draft, lines, discount, discount_vat):
    """Spread an invoice discount over the lines it applies to, in proportion to their value excluding VAT.

    Adds to every line: discount_eligible, allocated_discount, allocated_discount_vat and effective_unit_cost
    (unit cost less the line's share of the discount per unit; this is the stock cost price saved). Lines marked
    vat_in_cost (the business cannot claim the VAT back) also carry their VAT, less the VAT on their discount share."""
    for line in lines:
        line.update(discount_eligible=False, allocated_discount="0.00", allocated_discount_vat="0.00",
                    effective_unit_cost=line["unit_cost"])
    try:
        return _allocate(draft, lines, discount, discount_vat)
    finally:
        for line in lines:
            if line.get("vat_in_cost") and not line["service"]:
                quantity = Decimal(line["quantity"])
                gross = (quantity * Decimal(line["unit_cost"]) - Decimal(line["allocated_discount"]) +
                         Decimal(line["vat"]) - Decimal(line["allocated_discount_vat"]))
                line["effective_unit_cost"] = str((gross / quantity).quantize(COST_PLACES, ROUND_HALF_UP))


def _allocate(draft, lines, discount, discount_vat):
    if not discount:
        return None
    scope = draft.discount_scope
    if scope == "invoice":
        eligible = lines
    elif scope == "stock":
        eligible = [line for line in lines if not line["service"]]
    else:
        eligible = [line for line in lines if draft.items[line["index"]].discount_applies is True]
        if not eligible:
            raise ReviewError("Select the invoice items the discount applies to")
    nets = [Decimal(line["net"]) for line in eligible]
    vats = [Decimal(line["vat"]) for line in eligible]
    if discount > sum(nets):
        raise ReviewError("The discount is larger than the items it applies to")
    if discount_vat > sum(vats):
        raise ReviewError("The VAT on the discount is larger than the VAT of the items it applies to")
    for line, share, share_vat in zip(eligible, _split(discount, nets), _split(discount_vat, vats)):
        quantity, unit = Decimal(line["quantity"]), Decimal(line["unit_cost"])
        line.update(discount_eligible=True, allocated_discount=str(share), allocated_discount_vat=str(share_vat),
                    effective_unit_cost=str((unit - share / quantity).quantize(COST_PLACES, ROUND_HALF_UP)))
    # VAT the discount would remove at each eligible line's own VAT rate. Suppliers may print a different figure
    # (for example VAT charged before a settlement discount), so this is shown for checking, never applied.
    expected = sum((Decimal(l["allocated_discount"]) * Decimal(l["vat"]) / Decimal(l["net"]) for l in eligible if Decimal(l["net"])), Decimal(0))
    return expected.quantize(CENT, ROUND_HALF_UP)


def _prepare(conn, invoice_id):
    invoice = _invoice(conn, invoice_id)
    if invoice["status"] not in {"extracted", "reviewed"}:
        raise ReviewError("Invoice is not available for confirmation", 409)
    # The same scan must not be received again under edited supplier/reference text.
    # Confirmation calls this under BEGIN IMMEDIATE, serializing the check and status write.
    if invoice.get("extraction_sha256") and conn.execute(
        "SELECT id FROM supplier_invoices WHERE extraction_sha256=? AND status='processed' AND id!=?",
        (invoice["extraction_sha256"], invoice_id),
    ).fetchone():
        raise ReviewError("This original document has already been processed. No additional stock can be added.", 409)
    row = conn.execute("SELECT * FROM supplier_invoice_reviews WHERE supplier_invoice_id=?", (invoice_id,)).fetchone()
    if not row:
        raise ReviewError("Save a reviewed draft before confirming", 409)
    try:
        draft = ReviewDraft.model_validate_json(row["draft_json"])
    except ValidationError as exc:
        raise ReviewError("Saved draft is invalid. Correct it before confirmation.") from exc
    if not all((draft.supplier_name, draft.invoice_number, draft.invoice_date, draft.items)):
        raise ReviewError("Supplier, invoice number, date and product lines are required")
    if any(value is None for value in (draft.subtotal, draft.vat, draft.invoice_total, draft.line_totals_include_vat)):
        raise ReviewError("Complete subtotal, VAT, invoice total and line VAT basis before confirming")
    if draft.version != row["version"]:
        raise ReviewError("Draft version is inconsistent", 409)
    tolerance = Decimal("0.02")
    # Invoice-level discount (excluding VAT) and the VAT it removes. Both blank means no discount, which is how
    # every draft saved before discounts existed reconciles; one without the other is never guessed.
    if draft.discount is None and draft.discount_vat is not None:
        raise ReviewError("Enter the discount amount excluding VAT, or clear the VAT on discount")
    if draft.discount is not None and draft.discount > 0 and draft.discount_vat is None:
        raise ReviewError("Enter the VAT on the discount (0 if the discount has no VAT)")
    if draft.discount is not None and draft.discount > 0 and draft.discount_scope is None:
        raise ReviewError("Choose what the discount applies to: the entire invoice, stock products only or selected items")
    discount = draft.discount or Decimal(0)
    discount_vat = draft.discount_vat or Decimal(0)
    if abs(draft.subtotal + draft.vat - draft.invoice_total) > tolerance:
        raise ReviewError("Subtotal plus VAT must equal the invoice total")
    if draft.supplier_charges_vat is False and (draft.vat != 0 or discount_vat != 0 or any(i.vat for i in draft.items)):
        raise ReviewError("This invoice is marked as charging no VAT, so the invoice VAT, line VAT and VAT on the "
                          "discount must all be 0")
    if draft.supplier_charges_vat is False:
        printed = scanned_vat(json.loads(invoice["extracted_json"]))
        if printed and draft.scan_vat_corrected is not True:
            raise ReviewError(f"The scan read VAT of {printed:.2f} on this invoice, so it cannot be marked as No VAT "
                              "charged unless you tick that the original invoice shows no VAT. Otherwise choose Prices "
                              "include VAT or Prices exclude VAT")
    lines, identities, new_codes = [], [], set()
    net_sum = vat_sum = Decimal(0)
    for index, item in enumerate(draft.items):
        if not item.product_description or any(v is None for v in (item.quantity, item.unit_cost, item.line_total, item.vat)):
            raise ReviewError(f"Line {index+1}: description, quantity, unit cost, line total and VAT are required")
        problem = line_vat_problem(item.model_dump(mode="json"), draft.line_totals_include_vat)
        if problem:
            raise ReviewError(f"Line {index+1}: {problem}")
        net = item.line_total - item.vat if draft.line_totals_include_vat else item.line_total
        # The entered unit price is on the line total's basis; the unit cost (excluding VAT) is checked below.
        if item.unit_price is not None and abs(item.quantity * item.unit_price - item.line_total) > tolerance:
            raise ReviewError(f"Line {index+1}: quantity times unit price must equal the line total")
        if net < 0 or abs(item.quantity * item.unit_cost - net) > tolerance:
            raise ReviewError(f"Line {index+1}: quantity times unit cost must equal the line total excluding VAT")
        net_sum += net
        vat_sum += item.vat
        product = None
        if item.match_type == "existing" and item.matched_product_id is not None:
            found = conn.execute("SELECT * FROM products WHERE id=? AND COALESCE(deleted,0)=0", (item.matched_product_id,)).fetchone()
            if not found:
                raise ReviewError(f"Line {index+1}: selected product is no longer available", 409)
            product = dict(found)
            # Stock and prices are deliberately excluded: always use their actual transaction-time values.
            identities.append({key: product[key] for key in ("id", "code", "name", "extra_data", "category", "unit", "brand", "tyre_size", "pattern", "condition")})
            current = Decimal(str(product["current_stock"]))
            if not current.is_finite() or current < 0:
                raise ReviewError("Selected product has an invalid stock balance")
        elif item.match_type == "new" and item.matched_product_id is None:
            if not item.product_code or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/ -]{0,99}", item.product_code):
                raise ReviewError(f"Line {index+1}: new product needs a valid code (letters, numbers, spaces, . _ / -)")
            key = item.product_code.casefold()
            if key in new_codes or conn.execute("SELECT id FROM products WHERE lower(trim(code))=lower(trim(?))", (item.product_code,)).fetchone():
                raise ReviewError(f"Line {index+1}: product code already exists; select the existing product", 409)
            new_codes.add(key)
            current = Decimal(0)
            identities.append({"new_code": key})
        elif item.match_type == "service" and item.matched_product_id is None:
            identities.append({"service": index})
            lines.append({"index": index, "code": item.product_code or "", "name": item.product_description,
                          "product_id": None, "new": False, "service": True,
                          "quantity": str(item.quantity), "unit_cost": str(item.unit_cost),
                          "line_total": str(item.line_total), "vat": str(item.vat), "net": str(net),
                          "vat_rate": _rate(item), "vat_source": item.vat_source, "vat_treatment": item.vat_treatment,
                          "current_stock": None, "projected_stock": None})
            continue
        else:
            raise ReviewError(f"Line {index+1}: explicitly select a product, approve a new product proposal or mark it as non-stock")
        lines.append({"index": index, "code": product["code"] if product else item.product_code,
                      "name": product["name"] if product else item.product_description,
                      "product_id": product["id"] if product else None, "new": product is None, "service": False, "net": str(net),
                      "quantity": str(item.quantity), "unit_cost": str(item.unit_cost),
                      "line_total": str(item.line_total), "vat": str(item.vat),
                      "vat_rate": _rate(item), "vat_source": item.vat_source, "vat_treatment": item.vat_treatment,
                      "current_stock": str(current), "projected_stock": str(current + item.quantity)})
    if discount > net_sum:
        raise ReviewError("The discount is larger than the invoice lines")
    if discount_vat > vat_sum:
        raise ReviewError("The VAT on the discount is larger than the line VAT")
    if abs(net_sum-discount-draft.subtotal)>tolerance or abs(vat_sum-discount_vat-draft.vat)>tolerance:
        raise ReviewError("Line totals less any discount, and line VAT less any VAT on the discount, must "
                          "reconcile with the invoice subtotal and VAT")
    unconfirmed = needs_vat_confirmation(draft.model_dump(mode="json"))
    if unconfirmed and draft.vat_confirmed is not True:
        raise ReviewError("Check the VAT against the invoice and tick \"VAT checked\" on the review screen: " + " ".join(unconfirmed))
    if not any(not line["service"] for line in lines):
        raise ReviewError("This invoice has no stock lines. Nothing would be added to stock.")
    # Whether input VAT can be claimed back decides whether stock costs include VAT. It is never assumed.
    recoverable = None
    if any(Decimal(line["vat"]) for line in lines if not line["service"]):
        recoverable = draft.input_vat_recoverable
        if recoverable is None:
            recoverable = shop_input_vat_recoverable(conn)
        if recoverable is None:
            raise ReviewError("Choose whether your business claims back the VAT on this invoice. This decides "
                              "whether stock costs include VAT")
        for line in lines:
            line["vat_in_cost"] = recoverable is False
    allocate_discount(draft, lines, discount, discount_vat)
    grouped = {}
    for line in lines:
        if line["product_id"] is not None:
            pid = line["product_id"]
            grouped[pid] = grouped.get(pid, Decimal(0)) + Decimal(line["quantity"])
    for line in lines:
        if line["product_id"] is not None:
            line["projected_stock"] = str(Decimal(line["current_stock"]) + grouped[line["product_id"]])
    identity = normalized(draft.supplier_name) + ":" + normalized(draft.invoice_number)
    if not all(identity.split(":")):
        raise ReviewError("Supplier and invoice number must contain letters or numbers")
    if conn.execute("SELECT supplier_invoice_id FROM supplier_invoice_confirmations WHERE identity_key=?", (identity,)).fetchone():
        raise ReviewError("This supplier invoice has already been processed", 409)
    for other in conn.execute("SELECT supplier_name,invoice_number FROM supplier_invoices WHERE status='processed' AND id!=?", (invoice_id,)):
        if normalized(other["supplier_name"])+":"+normalized(other["invoice_number"]) == identity:
            raise ReviewError("This supplier invoice has already been processed", 409)
    dumped = draft.model_dump(mode="json")
    # Fields added after the original draft format are left out while unset, so drafts that do not use them keep
    # the fingerprint they had before those fields existed.
    for key in LATER_DRAFT_FIELDS:
        if dumped.get(key) is None:
            dumped.pop(key, None)
    for item in dumped["items"]:
        for key in LATER_LINE_FIELDS:
            if item.get(key) is None:
                item.pop(key, None)
    # Left out when VAT is claimed back (or not relevant), so earlier drafts keep their fingerprint.
    fingerprint = _digest({"draft": dumped, "products": identities, **({"vat_in_cost": True} if recoverable is False else {})})
    return draft, lines, identity, fingerprint


def _corrected_vat(conn, invoice_id):
    printed = scanned_vat(json.loads(_invoice(conn, invoice_id)["extracted_json"]))
    return f"{printed:.2f}" if printed else None


def confirmation_preview(tenant_id, invoice_id):
    conn = get_conn(tenant_id)
    try:
        conn.execute("BEGIN")
        draft, lines, identity, fingerprint = _prepare(conn, invoice_id)
        token = _serializer().dumps({"tenant": tenant_id, "invoice": invoice_id, "version": draft.version, "hash": fingerprint})
        # Re-running the allocation is idempotent; it returns the VAT on the discount expected at the lines' rates.
        expected_vat = allocate_discount(draft, lines, draft.discount or Decimal(0), draft.discount_vat or Decimal(0))
        return {"invoice_id": invoice_id, "draft": draft.model_dump(mode="json"), "lines": lines, "token": token,
                "discount_scope_label": DISCOUNT_SCOPES.get(draft.discount_scope) if draft.discount else None,
                "expected_discount_vat": str(expected_vat) if expected_vat is not None else None,
                "stock_cost_includes_vat": any(line.get("vat_in_cost") for line in lines),
                "scanned_vat": _corrected_vat(conn, invoice_id) if draft.scan_vat_corrected else None}
    finally:
        conn.rollback()
        conn.close()


def confirm_invoice(tenant_id, invoice_id, payload, actor):
    if not isinstance(payload, dict) or set(payload) != {"token", "confirmed", "approved_new_lines"}:
        raise ReviewError("Invalid confirmation request")
    if payload["confirmed"] is not True or not isinstance(payload["token"], str):
        raise ReviewError("Explicit confirmation is required")
    approved = payload["approved_new_lines"]
    if not isinstance(approved, list) or any(type(i) is not int or i < 0 for i in approved) or len(set(approved)) != len(approved):
        raise ReviewError("Invalid new product approvals")
    try:
        signed = _serializer().loads(payload["token"], max_age=1800)
    except (BadSignature, SignatureExpired) as exc:
        raise ReviewError("Confirmation expired or invalid. Reload the final preview.", 409) from exc
    if signed.get("tenant") != tenant_id or signed.get("invoice") != invoice_id:
        raise ReviewError("Invalid invoice confirmation", 403)
    conn = get_conn(tenant_id)
    try:
        conn.execute("BEGIN IMMEDIATE")
        invoice = _invoice(conn, invoice_id)
        prior = conn.execute("SELECT * FROM supplier_invoice_confirmations WHERE supplier_invoice_id=?", (invoice_id,)).fetchone()
        if prior:
            if prior["snapshot_hash"] != signed.get("hash") or prior["review_version"] != signed.get("version"):
                raise ReviewError("This invoice was processed with a different review", 409)
            receipt = json.loads(prior["receipt_json"])
            if set(approved) != set(receipt["new_product_lines"]):
                raise ReviewError("New product approvals do not match", 409)
            return {**receipt, "already_processed": True}
        draft, lines, identity, fingerprint = _prepare(conn, invoice_id)
        if draft.version != signed.get("version") or fingerprint != signed.get("hash"):
            raise ReviewError("Review or product mappings changed. Reload the final preview.", 409)
        new_indices = [line["index"] for line in lines if line["new"]]
        if set(approved) != set(new_indices):
            raise ReviewError("Explicitly approve every proposed new product")
        receipt = {"success": True, "invoice_id": invoice_id, "invoice_number": draft.invoice_number,
                   "supplier_name": draft.supplier_name, "invoice_date": draft.invoice_date,
                   "subtotal": str(draft.subtotal), "vat": str(draft.vat), "invoice_total": str(draft.invoice_total),
                   "discount": str(draft.discount or 0), "discount_vat": str(draft.discount_vat or 0),
                   "discount_scope": draft.discount_scope if draft.discount else None,
                   "line_totals_include_vat": draft.line_totals_include_vat, "review_version": draft.version,
                   "stock_cost_includes_vat": any(line.get("vat_in_cost") for line in lines),
                   "new_product_lines": new_indices, "products_updated": 0, "lines": [], "actor": actor}
        # Unique invoice PK and normalized supplier identity reserve processing within this transaction.
        conn.execute("""INSERT INTO supplier_invoice_confirmations
            (supplier_invoice_id,identity_key,review_version,snapshot_hash,receipt_json,actor) VALUES (?,?,?,?,?,?)""",
            (invoice_id,identity,draft.version,fingerprint,"{}",actor))
        updated_ids = set()
        for item, line in zip(draft.items, lines):
            if line["service"]:
                # Non-stock line: recorded on the receipt only. No product, stock, cost or movement changes.
                receipt["lines"].append(line)
                continue
            pid = line["product_id"]
            if line["new"]:
                pid = conn.execute("""INSERT INTO products
                    (code,name,category,unit,current_stock,last_cost_price,previous_cost_price,supplier,extra_data,condition,brand,tyre_size,pattern)
                    VALUES (?,?,'Tyres','PCS',0,0,0,?,?,'new',?,?,?)""",
                    (item.product_code,item.product_description,draft.supplier_name,
                     json.dumps({"brand":item.brand,"tyre_size":item.tyre_size,"pattern":item.pattern_model}),
                     item.brand or "",item.tyre_size or "",item.pattern_model or "")).lastrowid
            product = conn.execute("SELECT * FROM products WHERE id=? AND COALESCE(deleted,0)=0", (pid,)).fetchone()
            before = Decimal(str(product["current_stock"]))
            after = before + item.quantity
            if not after.is_finite() or after > Decimal("1000000000"):
                raise ReviewError("Projected stock exceeds the supported range")
            conn.execute("""UPDATE products SET current_stock=?,previous_cost_price=last_cost_price,
                last_cost_price=?,updated_at=datetime('now') WHERE id=?""", (float(after),float(Decimal(line["effective_unit_cost"])),pid))
            history_id = conn.execute("""INSERT INTO stock_history
                (product_id,product_code,product_name,change_type,qty_before,qty_after,change_by,notes)
                VALUES (?,?,?,'supplier_invoice',?,?,?,?)""",
                (pid,product["code"],product["name"],float(before),float(after),float(item.quantity),
                 f"Supplier invoice #{invoice_id} {draft.invoice_number}; supplier {draft.supplier_name}; line {line['index']+1}; actor {actor}")).lastrowid
            receipt["lines"].append({**line,"product_id":pid,"current_stock":str(before),"projected_stock":str(after),"stock_history_id":history_id})
            updated_ids.add(pid)
        receipt["products_updated"] = len(updated_ids)
        conn.execute("UPDATE supplier_invoices SET status='processed',confirmation_date=datetime('now'),updated_at=datetime('now') WHERE id=?", (invoice_id,))
        if draft.input_vat_recoverable is not None:  # remembered as the shop's answer for its next invoices
            conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)",
                         (INPUT_VAT_SETTING, "claim" if draft.input_vat_recoverable else "no_claim"))
        conn.execute("UPDATE supplier_invoice_confirmations SET receipt_json=? WHERE supplier_invoice_id=?", (json.dumps(receipt),invoice_id))
        conn.commit()
        return {**receipt,"already_processed":False}
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise ReviewError("Invoice or product conflicts with existing data. Nothing was added.",409) from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def processed_receipt(tenant_id, invoice_id):
    conn = get_conn(tenant_id)
    try:
        _invoice(conn, invoice_id)
        row = conn.execute("SELECT receipt_json,created_at FROM supplier_invoice_confirmations WHERE supplier_invoice_id=?", (invoice_id,)).fetchone()
        if not row:
            raise ReviewError("No processing receipt is available for this invoice",404)
        return {**json.loads(row["receipt_json"]),"processed_at":row["created_at"]}
    finally:
        conn.close()
