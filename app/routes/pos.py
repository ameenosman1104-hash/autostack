"""Point of Sale (POS) routes for tyre shop cashier interface."""

from flask import Blueprint, Response, abort, render_template, request, jsonify
from flask_login import login_required, current_user
import uuid

from ..tenant_db import (
    get_all_services,
    complete_sale
)
from ..services import print_documents as docs
from ..services import product_search
from ..services import quotation_output as output

pos_bp = Blueprint("pos", __name__)


@pos_bp.route("/")
@login_required
def index():
    """POS main page."""
    tid = current_user.tenant_id
    from ..services.reminder_schedule import panel
    return render_template("pos.html", tenant_id=tid, reminder=panel(tid))


@pos_bp.route("/products/search")
@login_required
def search_products():
    """Search the signed-in shop's products by name, code, category, brand, tyre size, pattern and metadata."""
    tid = current_user.tenant_id
    query = request.args.get("q", "").strip()

    if not query:
        return jsonify([])

    results = []
    for p in product_search.search_products(tid, query):
        results.append({
            "id": p["id"],
            "code": p["code"],
            "name": p["name"],
            "category": p.get("category") or "",
            "brand": p.get("brand") or "",
            "tyre_size": p.get("tyre_size") or "",
            "pattern": p.get("pattern") or "",
            "condition": p.get("condition") or "",
            "current_stock": p["current_stock"],
            "selling_price": p.get("selling_price")  # Column (authoritative)
        })

    return jsonify(results)


@pos_bp.route("/services")
@login_required
def get_services():
    """Get active services for POS."""
    tid = current_user.tenant_id
    services = get_all_services(tid, active_only=True)

    results = [
        {
            "id": s["id"],
            "name": s["name"],
            "default_price": s["default_price"]
        }
        for s in services
    ]

    return jsonify(results)


def _reminder_choice(data):
    """The reminder panel's choice for a credit sale (shop defaults when nothing was changed)."""
    from ..services.reminder_schedule import choice_from
    if data.get("payment_method") != "credit" or not isinstance(data.get("reminder"), dict):
        return None
    return choice_from(data["reminder"])


@pos_bp.route("/complete", methods=["POST"])
@login_required
def complete_sale_route():
    """Complete a sale using Phase C transaction engine."""
    tid = current_user.tenant_id
    data = request.get_json() or {}

    try:
        # Validate required fields
        if not data.get("idempotency_key"):
            return jsonify({"success": False, "error": "idempotency_key required"}), 400

        if not data.get("items"):
            return jsonify({"success": False, "error": "items required"}), 400

        # Call Phase C transaction engine (invoice number allocated internally)
        result = complete_sale(
            tid=tid,
            idempotency_key=data["idempotency_key"],
            items=data["items"],
            customer_id=data.get("customer_id"),
            payment_method=data.get("payment_method", "cash"),
            discount=float(data.get("discount", 0)),
            notes=data.get("notes", ""),
            created_by=current_user.id,
            reminder=_reminder_choice(data),
        )

        return jsonify(result), 200

    except ValueError as e:
        return jsonify({
            "success": False,
            "error": str(e),
            "error_type": "validation"
        }), 400
    except Exception as e:
        return jsonify({
            "success": False,
            "error": "Database error processing sale",
            "error_type": "system"
        }), 500


# ── Printed documents (read-only: they create no sale, move no stock and change no money) ──

def _invoice_or_404(invoice_id):
    data = docs.invoice_document(current_user.tenant_id, invoice_id)
    if data is None:
        abort(404)  # unknown, not completed, or another shop's invoice (each shop has its own database)
    return data


@pos_bp.route("/receipt/<int:invoice_id>")
@login_required
def receipt_route(invoice_id):
    """Receipt for a completed invoice: 80 mm (default), 58 mm or A4, printed through the browser."""
    fmt = request.args.get("format", "80")
    if fmt not in docs.RECEIPT_FORMATS:
        fmt = "80"
    return render_template("pos_receipt.html", r=_invoice_or_404(invoice_id),
                           shop=output.shop_profile(current_user.tenant_id), fmt=fmt, labels=docs.RECEIPT_FORMATS)


@pos_bp.route("/invoice/<int:invoice_id>")
@login_required
def invoice_print(invoice_id):
    return render_template("invoice_print.html", r=_invoice_or_404(invoice_id),
                           shop=output.shop_profile(current_user.tenant_id))


@pos_bp.route("/invoice/<int:invoice_id>/pdf")
@login_required
def invoice_pdf(invoice_id):
    r = _invoice_or_404(invoice_id)
    shop = output.shop_profile(current_user.tenant_id)
    header = {"quotation_number": r["number"], "customer_name": r["customer_name"] or "Cash customer",
              "customer_phone": r["customer_phone"], "customer_email": r["customer_email"],
              "subtotal": r["subtotal"], "discount_total": r["discount"], "total": r["total"], "notes": r["notes"]}
    items = [{"position": l["position"], "description": l["description"],
              "detail": " · ".join(p for p in (l["detail"], f"SKU {l['code']}" if l["code"] else "") if p),
              "quantity": l["quantity"], "unit_price": l["unit_price"], "discount_pct": 0, "line_total": l["total"]}
             for l in r["lines"]]
    meta = [f"No: {r['number']}", f"Date: {r['date']}"] + ([f"Payment: {r['payment_method']}"] if r["payment_method"] else [])
    extra = [["Status", r["payment_label"]]]
    if r["balance"] is not None and r["balance"] > 0:
        extra.append(["Balance owing", output.format_money(r["balance"], shop["currency"])])
    pdf = output.render_pdf(header, items, shop, title="INVOICE", meta=meta, show_discount=False, extra_totals=extra)
    filename = "".join(ch for ch in r["number"] if ch.isalnum() or ch in "-_") or "invoice"
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"', "Cache-Control": "no-store"})
