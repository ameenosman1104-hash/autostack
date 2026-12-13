"""Point of Sale (POS) routes for tyre shop cashier interface."""

from flask import Blueprint, render_template, request, jsonify
from flask_login import login_required, current_user
import uuid

from ..tenant_db import (
    get_all_services,
    complete_sale
)
from ..services import product_search

pos_bp = Blueprint("pos", __name__)


@pos_bp.route("/")
@login_required
def index():
    """POS main page."""
    tid = current_user.tenant_id
    return render_template("pos.html", tenant_id=tid)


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
            created_by=current_user.id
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
