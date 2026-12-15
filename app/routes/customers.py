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
from ..services.customer_rules import (CustomerError, SimilarCustomers, add_vehicles, create_customer, error_payload,
                                       refuse_duplicate_phone, registrations_in, sync_legacy_vehicles,
                                       validate_details, vehicle_conflicts)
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
    sync_legacy_vehicles(tid)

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
    """Add a new customer through the shared rules: an existing phone opens that customer, and customers with the
    same email or name are offered first."""
    tid = current_user.tenant_id
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in ("name", "phone", "email", "vehicle_registration", "notes")}
        try:
            created = create_customer(tid, confirm_similar=request.form.get("confirm_similar") == "1", **form)
        except SimilarCustomers as exc:
            return render_template("customer_form.html", mode="add", customer=form, similar=exc.similar)
        except CustomerError as exc:
            if exc.existing:
                # Open the customer who already has this number instead of creating a second record.
                flash(f"This phone number already belongs to {exc.existing['name']}. Opened their record instead.", "warning")
                return redirect(url_for("customers.detail", cid=exc.existing["id"]))
            flash(str(exc), "danger")
            return render_template("customer_form.html", mode="add", customer=form)
        customer = created["customer"]
        flash(f"Customer '{customer['name']}' added successfully.", "success")
        _flash_conflicts(created["vehicle_conflicts"])
        return redirect(url_for("customers.detail", cid=customer["id"]))

    return render_template("customer_form.html", mode="add")


def _flash_conflicts(conflicts):
    for c in conflicts:
        flash(f"Registration {c['registration']} is already registered to {c['owner_name'] or 'another customer'}. "
              "It was kept on this customer's record but not moved; check which customer owns the vehicle.", "warning")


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
        try:
            # Only changed contact details are checked, so older records with unusual values can still be edited.
            validate_details(name, phone if phone != (customer["phone"] or "") else "",
                             email if email != (customer["email"] or "") else "")
        except CustomerError as exc:
            flash(str(exc), "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)

        try:
            conn = get_conn(tid)
            try:
                conn.execute("BEGIN IMMEDIATE")
                refuse_duplicate_phone(conn, phone, exclude_id=cid)
                conn.execute("""UPDATE customers SET name=?, phone=?, email=?, vehicle_registration=?, notes=?,
                                updated_at=datetime('now') WHERE id=?""",
                             (name, phone, email, vehicle_registration, notes, cid))
                conflicts = add_vehicles(conn, cid, registrations_in(vehicle_registration))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            flash(f"Customer '{name}' updated successfully.", "success")
            _flash_conflicts(conflicts)
            return redirect(url_for("customers.detail", cid=cid))
        except CustomerError as exc:
            flash(f"This phone number already belongs to {exc.existing['name']} (customer {exc.existing['id']}). "
                  "Use a different number, or open that customer instead.", "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)
        except Exception as e:
            flash(f"Error updating customer: {str(e)}", "danger")
            return render_template("customer_form.html", mode="edit", customer=customer)

    return render_template("customer_form.html", mode="edit", customer=customer)


@customers_bp.route("/<int:cid>")
@login_required
def detail(cid):
    """The customer's whole history: sales, quotations, job cards, vehicles, debts and payments."""
    tid = current_user.tenant_id
    sync_legacy_vehicles(tid)
    customer = get_customer(tid, cid)

    if not customer:
        flash("Customer not found.", "danger")
        return redirect(url_for("customers.index"))

    # Open debts, for the balance; every linked debt, paid or not, for the history.
    outstanding = customer_total_outstanding(tid, cid)
    open_debtors = get_debtors_by_customer_id(tid, cid)
    conn = get_conn(tid)
    try:
        debts = [dict(r) for r in conn.execute(
            "SELECT * FROM debtors WHERE customer_id=? ORDER BY is_paid ASC, date_of_purchase DESC, id DESC", (cid,))]
        for d in debts:
            d["outstanding"] = outstanding_balance(d)
        payments = [dict(r) for r in conn.execute(
            """SELECT p.*, d.name AS debtor_name FROM payment_history p JOIN debtors d ON d.id = p.debtor_id
               WHERE d.customer_id=? ORDER BY p.payment_date DESC, p.id DESC""", (cid,))]
        quotations = [dict(r) for r in conn.execute(
            """SELECT id, quotation_number, status, quote_date, expiry_date, total FROM quotations
               WHERE customer_id=? ORDER BY quote_date DESC, id DESC""", (cid,))]
        conflicts = vehicle_conflicts(conn, customer)
    finally:
        conn.close()

    invoices = list_invoices_by_customer(tid, cid)
    workshop = wh.customer_workshop_history(tid, cid, request.args.get("order", "newest"))

    return render_template(
        "customer_detail.html",
        workshop=workshop,
        customer=customer,
        debtors=open_debtors,
        debtor=open_debtors[0] if open_debtors else None,
        debts=debts,
        payments=payments,
        quotations=quotations,
        vehicle_conflicts=conflicts,
        outstanding_balance=outstanding if outstanding > 0 else None,
        invoices=invoices,
        today=date.today().isoformat()
    )


@customers_bp.route("/<int:cid>/vehicles", methods=["POST"])
@login_required
def add_vehicle(cid):
    """Register another vehicle for this customer. A registration owned by another customer is refused, not moved."""
    from ..services import job_cards as jc
    tid = current_user.tenant_id
    try:
        jc.upsert_vehicle(tid, cid, request.form.get("registration", ""), make=request.form.get("make", ""),
                          model=request.form.get("model", ""), year=request.form.get("year") or None,
                          actor=current_user.username)
        flash("Vehicle saved.", "success")
    except jc.JobCardError as exc:
        flash(f"Vehicle not saved: {exc}", "danger")
    return redirect(url_for("customers.detail", cid=cid))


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

    results = search_customers(tid, query)[:50]

    # Return minimal information
    return jsonify([
        {
            "id": c["id"],
            "name": c["name"],
            "phone": c["phone"],
            "email": c["email"],
            "vehicle_registration": c["vehicle_registration"],
            "vehicles": c.get("vehicles", []),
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
        created = create_customer(tid, blank_as_null=True, name=name, phone=phone, email=email,
                                  vehicle_registration=vehicle_registration,
                                  confirm_similar=bool(data.get("confirm_similar")))
    except CustomerError as exc:
        return jsonify(error_payload(exc)), (409 if exc.existing or getattr(exc, "similar", None) else 400)
    except Exception:
        current_app.logger.exception("POS customer creation failed")
        return jsonify(success=False, error="Could not save the customer. Retry with the same phone number."), 500
    customer = created["customer"]
    body = {
        "success": True,
        "customer": {
            "id": customer["id"],
            "name": customer["name"],
            "phone": customer["phone"],
            "email": customer["email"],
            "vehicle_registration": customer["vehicle_registration"]
        },
    }
    if created["vehicle_conflicts"]:
        body["vehicle_conflicts"] = created["vehicle_conflicts"]
    return jsonify(body), 201
