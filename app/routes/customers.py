"""Customer Management routes for Phase B.

Features:
- Add customer (with optional fields)
- View customer details
- Edit customer
- Search customers by name, phone, vehicle registration
- Link to debtor balance when available
- Walk-in customer support (NULL customer_id)
"""

from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app
from flask_login import login_required, current_user
from datetime import date
from ..services import workshop_history as wh
from ..services.customer_rules import CustomerError, refuse_duplicate_phone
from ..tenant_db import (
    add_customer, get_conn, get_customer, get_all_customers, update_customer, search_customers,
    get_debtor_by_customer_id, get_debtors_by_customer_id, customer_total_outstanding,
    outstanding_balance, list_invoices_by_customer,
)

customers_bp = Blueprint("customers", __name__)


@customers_bp.route("/")
@login_required
def index():
    """List all customers with optional search."""
    tid = current_user.tenant_id
    query = request.args.get("q", "").strip()

    if query:
        customers = search_customers(tid, query)
    else:
        customers = get_all_customers(tid)

    # Enrich each customer with total outstanding balance (across all debtors)
    for c in customers:
        total_outstanding = customer_total_outstanding(tid, c["id"])
        if total_outstanding > 0:
            c["outstanding_balance"] = total_outstanding
        else:
            c["outstanding_balance"] = None

    return render_template(
        "customers.html",
        customers=customers,
        search_query=query,
        total_count=len(customers)
    )


@customers_bp.route("/add", methods=["GET", "POST"])
@login_required
def add():
    """Add a new customer."""
    tid = current_user.tenant_id

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        vehicle_registration = request.form.get("vehicle_registration", "").strip()
        notes = request.form.get("notes", "").strip()

        # Validate required field
        if not name:
            flash("Customer name is required.", "danger")
            return render_template("customer_form.html", mode="add")

        conn = get_conn(tid)
        try:
            refuse_duplicate_phone(conn, phone)
        except CustomerError as exc:
            # Open the customer who already has this number instead of creating a second record.
            flash(f"This phone number already belongs to {exc.existing['name']}. Opened their record instead.", "warning")
            return redirect(url_for("customers.detail", cid=exc.existing["id"]))
        finally:
            conn.close()

        try:
            customer_id = add_customer(
                tid,
                name=name,
                phone=phone,
                email=email,
                vehicle_registration=vehicle_registration,
                notes=notes
            )
            flash(f"Customer '{name}' added successfully.", "success")
            return redirect(url_for("customers.detail", cid=customer_id))
        except Exception as e:
            flash(f"Error adding customer: {str(e)}", "danger")
            return render_template("customer_form.html", mode="add")

    return render_template("customer_form.html", mode="add")


@customers_bp.route("/<int:cid>/edit", methods=["GET", "POST"])
@login_required
def edit(cid):
    """Edit an existing customer."""
    tid = current_user.tenant_id
    customer = get_customer(tid, cid)

    if not customer:
        flash("Customer not found.", "danger")
        return redirect(url_for("customers.index"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        vehicle_registration = request.form.get("vehicle_registration", "").strip()
        notes = request.form.get("notes", "").strip()

        if not name:
            flash("Customer name is required.", "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)

        conn = get_conn(tid)
        try:
            refuse_duplicate_phone(conn, phone, exclude_id=cid)
        except CustomerError as exc:
            flash(f"This phone number already belongs to {exc.existing['name']} (customer {exc.existing['id']}). "
                  "Use a different number, or open that customer instead.", "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)
        finally:
            conn.close()

        try:
            update_customer(
                tid,
                cid,
                name=name,
                phone=phone,
                email=email,
                vehicle_registration=vehicle_registration,
                notes=notes
            )
            flash(f"Customer '{name}' updated successfully.", "success")
            return redirect(url_for("customers.detail", cid=cid))
        except Exception as e:
            flash(f"Error updating customer: {str(e)}", "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)

    return render_template("customer_form.html", mode="edit", customer=customer)


@customers_bp.route("/<int:cid>")
@login_required
def detail(cid):
    """View customer details with linked debtor info and transaction history."""
    tid = current_user.tenant_id
    customer = get_customer(tid, cid)

    if not customer:
        flash("Customer not found.", "danger")
        return redirect(url_for("customers.index"))

    # Get all open debtors for this customer (Phase C.0)
    debtors = get_debtors_by_customer_id(tid, cid)
    outstanding = customer_total_outstanding(tid, cid)

    # Get transaction history (invoices)
    invoices = list_invoices_by_customer(tid, cid)
    workshop = wh.customer_workshop_history(tid, cid, request.args.get("order", "newest"))

    return render_template(
        "customer_detail.html",
        workshop=workshop,
        customer=customer,
        debtors=debtors,
        outstanding_balance=outstanding if outstanding > 0 else None,
        invoices=invoices,
        today=date.today().isoformat()
    )


@customers_bp.route("/search")
@login_required
def search_api():
    """JSON API for customer search (used by POS and other features).

    Query parameters:
        q: Search query (name, phone, or vehicle registration)

    Returns:
        JSON array with minimal customer information:
        - id
        - name
        - phone
        - vehicle_registration
    """
    tid = current_user.tenant_id
    query = request.args.get("q", "").strip()

    if not query or len(query) < 2:
        # Require at least 2 characters to avoid too many results
        return jsonify([])

    results = search_customers(tid, query)

    # Return minimal information
    return jsonify([
        {
            "id": c["id"],
            "name": c["name"],
            "phone": c["phone"],
            "vehicle_registration": c["vehicle_registration"]
        }
        for c in results
    ])


def _is_valid_email(email):
    """Basic email validation. Returns True if email is empty or valid format."""
    if not email:
        return True
    # Simple regex check for email format
    import re
    email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return re.match(email_pattern, email) is not None


@customers_bp.route("/add-json", methods=["POST"])
@login_required
def add_json():
    """JSON API for adding a customer from POS.

    Request body:
        {
            "name": "Customer Name",
            "phone": "optional phone",
            "email": "optional email",
            "vehicle_registration": "optional registration"
        }

    Returns:
        {
            "success": true,
            "customer": {
                "id": 123,
                "name": "Customer Name",
                "phone": "phone",
                "email": "email",
                "vehicle_registration": "registration"
            }
        }
    """
    tid = current_user.tenant_id
    data = request.get_json(silent=True)
    fields = ("name", "phone", "email", "vehicle_registration")
    if not isinstance(data, dict) or any(data.get(field) is not None and not isinstance(data[field], str)
                                         for field in fields):
        return jsonify(success=False, error="Enter valid customer details and try again."), 400
    name, phone, email, vehicle_registration = ((data.get(field) or "").strip() for field in fields)

    # Validate required field
    if not name:
        return jsonify({
            "success": False,
            "error": "Customer name is required"
        }), 400

    # Validate email format if provided
    if email and not _is_valid_email(email):
        return jsonify({
            "success": False,
            "error": "Invalid email format"
        }), 400

    try:
        conn = get_conn(tid)
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                refuse_duplicate_phone(conn, phone)
                customer_id = add_customer(tid, name=name, phone=phone or None, email=email or None,
                                           vehicle_registration=vehicle_registration or None, conn=conn)
                customer = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
        finally:
            conn.close()

        return jsonify({
            "success": True,
            "customer": {
                "id": customer["id"],
                "name": customer["name"],
                "phone": customer["phone"],
                "email": customer["email"],
                "vehicle_registration": customer["vehicle_registration"]
            }
        }), 201
    except CustomerError as exc:
        return jsonify(success=False, error=str(exc), existing_customer=exc.existing), 409
    except Exception:
        current_app.logger.exception("POS customer creation failed")
        return jsonify(success=False, error="Could not save the customer. Retry with the same phone number."), 500
