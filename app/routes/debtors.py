import csv, io, base64, json
from ..services import safe_http as req_lib
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from ..tenant_db import (get_all_debtors, get_debtor, get_debtor_by_name,
                          add_debtor, update_debtor, CANCELLED, DebtorCancelled, DebtorCancellationBlocked,
                          WRITTEN_OFF, WAIVER_TYPES, DebtWaiverRefused, waive_debt, get_waivers,
                          cancel_debtor, cancellation_blocker, get_cancellation, get_cancelled_debtors,
                          cancelled_debt_match, import_purchase_date,
                          get_conn, shop_business_today,
                          next_reminder, save_setting, get_all_settings, get_setting,
                          add_payment, get_payment_history, get_debtor_payment_summary,
                          add_reminder_sent, get_reminder_history, pause_reminders, resume_reminders,
                          count_overdue_debtors, count_partially_paid_debtors,
                          log_debtor_import, get_debtor_import_history,
                          calculate_next_reminder,
                          get_sync_status, get_sync_audit_log)
from ..services.excel_sync import detect_and_apply_changes
from ..tenant_db import outstanding_balance
from datetime import date

debtors_bp = Blueprint("debtors", __name__)
INDEFINITE_PAUSE = "9999-12-31"          # "until I resume them"; the reminder date itself is kept

FREQ_OPTIONS = [
    ("Every 3 days", 3), ("Every week", 7), ("Every 2 weeks", 14),
    ("Every month", 30), ("Every 2 months", 60), ("Every 3 months", 90),
]
DAYS_TO_LABEL = {d: l for l, d in FREQ_OPTIONS}


@debtors_bp.route("/")
@debtors_bp.route("/<filter>")
@login_required
def index(filter="active"):
    tid = current_user.tenant_id
    show_paid = filter in ("paid", "all", "cancelled", "waived")
    all_rows  = get_all_debtors(tid, show_paid=True)
    cancelled_rows = []
    if filter == "active":
        rows = [d for d in all_rows if not d["is_paid"]]
    elif filter == "paid":
        rows = [d for d in all_rows if d["is_paid"] and d.get("status") not in (CANCELLED, WRITTEN_OFF)]
    elif filter == "waived":
        rows = [d for d in all_rows if d.get("status") == WRITTEN_OFF]
    elif filter == "cancelled":
        rows = []
        cancelled_rows = get_cancelled_debtors(tid)
    else:
        rows = all_rows

    for d in all_rows:
        d["remaining_balance"] = outstanding_balance(d)
    for d in rows:
        nxt, status = next_reminder(d, tid)
        d["next_reminder"] = nxt
        d["reminder_status"] = status
        d["freq_label"] = DAYS_TO_LABEL.get(int(d.get("reminder_days", 14)), f"{d.get('reminder_days')} days")

    total_owed = sum(outstanding_balance(d) for d in all_rows)
    due_count  = sum(1 for d in rows if d.get("reminder_status") in ("overdue", "due_today"))
    overdue_count = sum(1 for d in rows if d.get("reminder_status") == "overdue")
    partially_paid_count = count_partially_paid_debtors(tid)

    settings   = get_all_settings(tid)
    has_saved_source = bool(settings.get("debtor_import_config", ""))
    default_reminder_days = settings.get("default_reminder_days", "28")

    # Check for new unified data sources
    from ..services.data_sources import list_data_sources
    data_sources = list_data_sources(tid)
    sync_enabled = len(data_sources) > 0
    sync_status = None
    sync_connection_name = None
    if sync_enabled and data_sources:
        sync_connection_name = data_sources[0]["name"]
        sync_status = {"last_synced_at": data_sources[0].get("last_sync_at")}

    # Each debt's own reminder method and repeat, in plain words
    from ..services import reminder_schedule, debtor_reminders
    icons = {"internal": "🔔", "auto": "✉️", "both": "🔔✉️", "none": "—"}
    for d in rows:
        method = reminder_schedule.method_of(d)
        d["reminder_indicator"] = icons[method]
        d["reminder_tooltip"] = (f"{reminder_schedule.METHODS[method]} · "
                                 f"{reminder_schedule.repeat_text(reminder_schedule.repeat_of(tid, d))}")
    reminders_due = debtor_reminders.due_for_owner(tid) if filter == "active" else []

    unlinked_count = sum(1 for d in all_rows if not d.get("customer_id"))
    cancelled_count = sum(1 for d in all_rows if d.get("status") == CANCELLED)
    return render_template("debtors.html", debtors=rows, filter=filter, unlinked_count=unlinked_count,
                           cancelled_rows=cancelled_rows, cancelled_count=cancelled_count,
                           waived_count=sum(1 for d in all_rows if d.get("status") == WRITTEN_OFF),
                           shop_today=shop_business_today(tid),
                           total_owed=total_owed, due_count=due_count, reminders_due=reminders_due,
                           overdue_count=overdue_count,
                           partially_paid_count=partially_paid_count,
                           active_count=sum(1 for d in all_rows if not d["is_paid"]),
                           has_saved_source=has_saved_source,
                           default_reminder_days=default_reminder_days,
                           sync_enabled=sync_enabled,
                           sync_status=sync_status,
                           sync_connection_name=sync_connection_name)


@debtors_bp.route("/add", methods=["GET", "POST"])
@login_required
def add():
    if request.method == "POST":
        try:
            tid = current_user.tenant_id
            customer_id = request.form.get("customer_id", "").strip()
            linked = None
            if customer_id.isdigit():
                from ..tenant_db import get_customer
                linked = get_customer(tid, int(customer_id))
                if not linked:
                    raise ValueError("The selected customer was not found.")
            from ..services import reminder_schedule
            choice = reminder_schedule.choice_from(request.form)
            did = add_debtor(
                current_user.tenant_id,
                reminder_choice = choice,
                customer_id    = linked["id"] if linked else None,
                name           = request.form["name"].strip(),
                phone          = request.form.get("phone", "").strip(),
                email          = request.form.get("email", "").strip(),
                amount_owed    = float(request.form.get("amount_owed", 0) or 0),
                date_of_purchase = request.form.get("date_of_purchase", date.today().isoformat()),
                notify_method  = request.form.get("notify_method", "email"),
                notes          = request.form.get("notes", "").strip(),
                products_owed  = request.form.get("products_owed", "").strip(),
            )
            flash("Debtor added.", "success")
            problem = _record_panel_consent(tid, did, choice)
            if problem:
                flash(problem, "warning")
            if not linked and request.form.get("create_customer") == "1":
                from ..services.customer_links import create_customer_for_debtor
                from ..services.customer_rules import CustomerError
                try:
                    customer = create_customer_for_debtor(tid, did)
                    flash(f"Customer '{customer['name']}' created and linked.", "success")
                except CustomerError as exc:
                    flash(f"The debtor was saved but not linked: {exc} Choose the customer below.", "warning")
                    return redirect(url_for("debtors.detail", did=did))
            return redirect(url_for("debtors.index"))
        except Exception as e:
            flash(str(e), "danger")
    return render_template("debtor_form.html", debtor=None,
                           freq_options=FREQ_OPTIONS, today=date.today().isoformat(),
                           reminder=_panel(current_user.tenant_id, None))


def _panel(tid, debtor):
    from ..services import reminder_schedule
    return reminder_schedule.panel(tid, debtor)


@debtors_bp.route("/<int:did>/edit", methods=["GET", "POST"])
@login_required
def edit(did):
    tid    = current_user.tenant_id
    debtor = get_debtor(tid, did)
    if not debtor:
        flash("Debtor not found.", "danger")
        return redirect(url_for("debtors.index"))
    if debtor.get("status") == CANCELLED:
        flash("This debt was cancelled. Cancelled debts are kept as history and cannot be changed.", "warning")
        return redirect(url_for("debtors.detail", did=did))
    if request.method == "POST":
        from ..services import reminder_schedule
        choice = reminder_schedule.choice_from(request.form)
        try:
            schedule = reminder_schedule.change(tid, debtor, choice) if choice else {}
        except reminder_schedule.ScheduleError as exc:
            flash(f"Not saved: {exc}", "danger")
            return render_template("debtor_form.html", debtor=dict(debtor, **request.form.to_dict()),
                                   freq_options=FREQ_OPTIONS, today=date.today().isoformat(),
                                   reminder=_panel(tid, debtor))
        try:
            update_debtor(tid, did, **schedule,
                name           = request.form["name"].strip(),
                phone          = request.form.get("phone", "").strip(),
                email          = request.form.get("email", "").strip(),
                amount_owed    = float(request.form.get("amount_owed", 0) or 0),
                date_of_purchase = request.form.get("date_of_purchase"),
                notify_method  = request.form.get("notify_method", "email"),
                notes          = request.form.get("notes", "").strip(),
                products_owed  = request.form.get("products_owed", "").strip(),
            )
        except (DebtorCancelled, DebtWaiverRefused) as exc:
            flash(f"Not saved: {exc}", "warning")
            return redirect(url_for("debtors.detail", did=did))
        flash("Debtor updated.", "success")
        problem = _record_panel_consent(tid, did, choice)
        if problem:
            flash(problem, "warning")
        return redirect(url_for("debtors.index"))
    return render_template("debtor_form.html", debtor=debtor,
                           freq_options=FREQ_OPTIONS, today=date.today().isoformat(),
                           reminder=_panel(tid, debtor))


@debtors_bp.route("/<int:did>/mark-paid", methods=["POST"])
@login_required
def mark_paid(did):
    """Retired shortcut: a debt is only settled by recording a payment with its amount and method."""
    flash("Record a payment with the amount and method to settle this debt.", "warning")
    return redirect(url_for("debtors.detail", did=did), code=303)


_NO_DELETION = ("Debtors cannot be deleted, so that every debt and payment stays on record. "
                "To remove an incorrectly created debt, open it and use Cancel debt.")


@debtors_bp.route("/<int:did>/delete", methods=["POST"])
@login_required
def delete(did):
    """Permanent deletion is no longer possible. The debtor is left unchanged."""
    flash(_NO_DELETION, "warning")
    return redirect(url_for("debtors.detail", did=did), code=303)


def _password_confirmed():
    """Re-check the signed-in account's own password (the admin's own when impersonating a shop).

    Uses the login rate limit, so a guessed password locks this out like a failed sign-in."""
    from werkzeug.exceptions import TooManyRequests
    from werkzeug.security import check_password_hash
    from ..main_db import get_user_by_id
    from ..rate_limit import check_login_rate_limit, record_login_attempt
    account = get_user_by_id(int(current_user.id))
    key = f"reauth:{account['username'] if account else current_user.id}"
    try:
        check_login_rate_limit(key)
    except TooManyRequests:
        return "Too many incorrect passwords. Wait 15 minutes and try again."
    password = request.form.get("password", "")
    if not account or not password or len(password) > 1024 or not check_password_hash(account["password_hash"], password):
        record_login_attempt(key, False)
        return "The password is incorrect."
    record_login_attempt(key, True)
    return None


@debtors_bp.route("/<int:did>/cancel", methods=["POST"])
@login_required
def cancel(did):
    """Cancel an incorrectly created manual debt: password, explicit confirmation and a reason are required."""
    tid = current_user.tenant_id
    if not get_debtor(tid, did):
        flash("Debtor not found.", "danger")
        return redirect(url_for("debtors.index"))
    if request.form.get("confirm") != "1":
        flash("Tick the confirmation box to cancel this debt.", "danger")
        return redirect(url_for("debtors.detail", did=did))
    problem = _password_confirmed()
    if problem:
        flash(f"Debt not cancelled: {problem}", "danger")
        return redirect(url_for("debtors.detail", did=did))
    try:
        cancel_debtor(tid, did, request.form.get("reason", ""), current_user.username)
        flash("Debt cancelled. It is kept under the Cancelled tab with its reason.", "success")
    except DebtorCancellationBlocked as exc:
        flash(f"Debt not cancelled: {exc}", "danger")
    return redirect(url_for("debtors.detail", did=did))


@debtors_bp.route("/<int:did>/waive", methods=["POST"])
@login_required
def waive(did):
    """Waive part or all of a debt: password, waiver type, reason and explicit confirmation are required."""
    tid = current_user.tenant_id
    if not get_debtor(tid, did):
        flash("Debtor not found.", "danger")
        return redirect(url_for("debtors.index"))
    if request.form.get("confirm") != "1":
        flash("Tick the confirmation box to waive this amount.", "danger")
        return redirect(url_for("debtors.detail", did=did))
    problem = _password_confirmed()
    if problem:
        flash(f"Nothing waived: {problem}", "danger")
        return redirect(url_for("debtors.detail", did=did))
    try:
        result = waive_debt(tid, did, request.form.get("amount", ""), request.form.get("waiver_type", ""),
                            request.form.get("reason", ""), current_user.username, request.form.get("request_key", ""))
    except DebtWaiverRefused as exc:
        flash(f"Nothing waived: {exc}", "danger")
        return redirect(url_for("debtors.detail", did=did))
    w = result["waiver"]
    if result["duplicate"]:
        flash("This waiver was already recorded. Nothing more was waived.", "info")
    elif w["balance_after"] <= 0:
        flash(f"R {w['amount']:.2f} waived ({WAIVER_TYPES[w['waiver_type']].lower()}). The debt is closed as waived; "
              "it is not counted as a payment.", "success")
    else:
        flash(f"R {w['amount']:.2f} waived ({WAIVER_TYPES[w['waiver_type']].lower()}). "
              f"R {w['balance_after']:.2f} is still owed.", "success")
    return redirect(url_for("debtors.detail", did=did), code=303)


@debtors_bp.route("/<int:did>/record-payment", methods=["POST"])
@login_required
def record_payment(did):
    """Record a payment against a debtor's debt."""
    try:
        from ..validation import payment_amount
        amount = payment_amount(request.form.get("amount", 0))
        # A payment is always dated to today's business date in the shop's timezone. A date sent by the browser
        # must match it, so a receipt cannot be backdated into an earlier day's cash-up.
        today = shop_business_today(current_user.tenant_id)
        sent_date = (request.form.get("payment_date") or "").strip()
        if sent_date and sent_date != today:
            flash(f"Payments are recorded on today's business date ({today}). Record it today.", "danger")
            return redirect(url_for("debtors.detail", did=did))
        payment_date = today
        payment_method = request.form.get("payment_method", "cash")
        notes = request.form.get("notes", "").strip()
        idempotency_key = request.form.get("idempotency_key", "").strip()[:100]

        if amount <= 0:
            flash("Payment amount must be greater than 0.", "danger")
            return redirect(url_for("debtors.detail", did=did))

        add_payment(
            current_user.tenant_id,
            debtor_id=did,
            amount_paid=amount,
            payment_date=payment_date,
            payment_method=payment_method,
            notes=notes,
            recorded_by=current_user.username,
            idempotency_key=idempotency_key or None
        )
        flash(f"Payment of R {amount:.2f} recorded successfully.", "success")
    except DebtorCancelled as e:
        flash(str(e), "warning")
    except Exception as e:
        flash(f"Error recording payment: {e}", "danger")
    return redirect(url_for("debtors.detail", did=did))


@debtors_bp.route("/<int:did>/detail")
@login_required
def detail(did):
    """Show detailed view of debtor with payment and reminder history."""
    tid = current_user.tenant_id
    debtor = get_debtor(tid, did)
    if not debtor:
        flash("Debtor not found.", "danger")
        return redirect(url_for("debtors.index"))

    from ..services.customer_links import debtor_link_state
    link_state = debtor_link_state(tid, debtor)
    cancellation = get_cancellation(tid, did) if debtor.get("status") == CANCELLED else None
    conn = get_conn(tid)
    try:
        cancel_blocker = cancellation_blocker(conn, debtor)
    finally:
        conn.close()
    summary = get_debtor_payment_summary(tid, did)
    payments = get_payment_history(tid, did)
    reminders = get_reminder_history(tid, did, limit=20)
    nxt, status = next_reminder(debtor, tid)
    import uuid
    from ..services import debtor_reminders, reminder_schedule
    closed = debtor.get("status") == CANCELLED or bool(debtor.get("is_paid"))

    return render_template("debtors_detail.html",
                          link_state=link_state, cancellation=cancellation, cancel_blocker=cancel_blocker,
                          waivers=get_waivers(tid, did), waiver_key=uuid.uuid4().hex,
                          debtor=debtor,
                          summary=summary,
                          payments=payments,
                          reminders=reminders,
                          next_reminder_date=nxt,
                          reminder_status=status,
                          today=date.today().isoformat(),
                          freq_options=FREQ_OPTIONS,
                          reminder=_panel(tid, debtor),
                          reminder_events=reminder_schedule.events(tid, did),
                          automatic=None if closed else debtor_reminders.automatic_status(tid, debtor),
                          closed=closed)


def _back(default):
    target = request.form.get("next", "")
    return target if target.startswith("/") and not target.startswith("//") else default


@debtors_bp.route("/<int:did>/link-customer", methods=["POST"])
@login_required
def link_customer(did):
    """Link this debtor to an existing customer chosen by the user."""
    from ..services.customer_links import LinkError, link_debtor
    try:
        customer = link_debtor(current_user.tenant_id, did, request.form.get("customer_id"))
        flash(f"Linked to customer '{customer['name']}'.", "success")
    except LinkError as exc:
        flash(str(exc), "danger")
    return redirect(_back(url_for("debtors.detail", did=did)))


@debtors_bp.route("/<int:did>/create-customer", methods=["POST"])
@login_required
def create_customer(did):
    """Create a customer from this debtor's details and link them (refused if the phone number already exists)."""
    from ..services.customer_links import LinkError, create_customer_for_debtor
    from ..services.customer_rules import CustomerError
    try:
        customer = create_customer_for_debtor(current_user.tenant_id, did,
                                              confirm_similar=request.form.get("confirm_similar") == "1")
        flash(f"Customer '{customer['name']}' created and linked.", "success")
    except (LinkError, CustomerError) as exc:
        flash(str(exc), "danger")
    return redirect(_back(url_for("debtors.detail", did=did)))


@debtors_bp.route("/customer-links")
@login_required
def customer_links():
    """Debtors not yet linked to a customer, with matching customers to choose from. Nothing links automatically."""
    from ..services.customer_links import unlinked_debtors
    rows, total = unlinked_debtors(current_user.tenant_id)
    return render_template("debtor_customer_links.html", rows=rows, total=total)


@debtors_bp.route("/<int:did>/statement")
@login_required
def statement(did):
    """A4 statement: the saved debt, recorded payments and the outstanding balance."""
    from ..services import print_documents as docs
    from ..services import quotation_output as output
    tid = current_user.tenant_id
    data = docs.debtor_statement(tid, did)
    if data is None:
        flash("Debtor not found.", "danger")
        return redirect(url_for("debtors.index"))
    return render_template("debtor_statement.html", s=data, shop=output.shop_profile(tid),
                           today=date.today().isoformat())


@debtors_bp.route("/<int:did>/pause-reminders", methods=["POST"])
@login_required
def pause_reminders_endpoint(did):
    """Pause reminders for a debtor until a specified date."""
    try:
        pause_until = request.form.get("pause_until", "").strip()
        if request.form.get("pause_kind", "") == "indefinite" or pause_until == "indefinite":
            pause_reminders(current_user.tenant_id, did, INDEFINITE_PAUSE)
            flash("Reminders paused until you resume them.", "success")
        elif not pause_until:
            flash("Please specify a date to resume reminders.", "danger")
        else:
            date.fromisoformat(pause_until)
            pause_reminders(current_user.tenant_id, did, pause_until)
            flash(f"Reminders paused until {pause_until}.", "success")
    except Exception as e:
        flash(f"Error pausing reminders: {e}", "danger")
    return redirect(_back(url_for("debtors.detail", did=did)))


@debtors_bp.route("/<int:did>/resume-reminders", methods=["POST"])
@login_required
def resume_reminders_endpoint(did):
    """Resume reminders for a paused debtor."""
    try:
        resume_reminders(current_user.tenant_id, did)
        flash("Reminders resumed.", "success")
    except Exception as e:
        flash(f"Error resuming reminders: {e}", "danger")
    return redirect(url_for("debtors.detail", did=did))


_DEBTOR_GUESSES = {
    "name":             ["name", "customer name", "client name", "customer", "client", "full name", "debtor"],
    "phone":            ["phone", "cell", "mobile", "telephone", "contact number", "phone number", "cell number"],
    "email":            ["email", "e-mail", "email address", "mail"],
    "amount_owed":      ["amount", "amount owed", "balance", "debt", "owing", "total", "total owed", "balance due"],
    "date_of_purchase": ["date", "purchase date", "date of purchase", "sale date", "invoice date", "date of sale"],
    "products_owed":    ["products", "items", "product", "goods", "description", "product description", "products owed", "items owed"],
    "notes":            ["notes", "note", "comment", "comments", "remarks"],
}

def _debtor_guess(headers):
    result = {}
    # Filter out empty headers
    valid_headers = [h for h in headers if h and h.strip()]

    for field, guesses in _DEBTOR_GUESSES.items():
        best, best_score = "", 0
        for h in valid_headers:
            h_lc = h.lower().strip()
            for g in guesses:
                if g == h_lc:
                    score = 3          # exact match
                elif g in h_lc and "id" not in h_lc:
                    score = 2          # guess phrase is in header, not an ID column
                elif h_lc in g:
                    score = 1          # header is substring of guess phrase
                else:
                    score = 0
                if score > best_score:
                    best_score, best = score, h
        result[field] = best
    return result

def _assert_csv_text(text, url=""):
    stripped = text.lstrip()
    if stripped.lower().startswith(("<!doctype", "<html")):
        if "google" in url.lower():
            raise ValueError(
                "Google returned a login page instead of CSV data. "
                "Fix: open the sheet → File → Share → Publish to the web → "
                "select 'Comma-separated values (.csv)' → click Publish. "
                "Use THAT URL (not the normal sharing link)."
            )
        raise ValueError(
            "The URL returned a web page (HTML) instead of CSV data. "
            "Make sure the link directly downloads a .csv file."
        )

def _rows_from_text(text, delimiter=",", has_header=True):
    delim = "\t" if delimiter == "tab" else delimiter
    if has_header:
        reader  = csv.DictReader(io.StringIO(text), delimiter=delim)
        headers = list(reader.fieldnames or [])
        if not headers:
            raise ValueError("No recognisable columns found.")
        rows = list(reader)
    else:
        reader   = csv.reader(io.StringIO(text), delimiter=delim)
        all_rows = [r for r in reader if any(c.strip() for c in r)]
        if not all_rows:
            raise ValueError("No data found.")
        headers = [f"Column {i+1}" for i in range(len(all_rows[0]))]
        rows    = [{headers[i]: (r[i] if i < len(r) else "") for i in range(len(headers))} for r in all_rows]
    return headers, rows

def _rows_from_xlsx(raw):
    import openpyxl
    wb   = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    ws   = wb.active
    data = list(ws.iter_rows(values_only=True))
    if not data:
        raise ValueError("Spreadsheet is empty.")
    headers = [str(c) if c is not None else "" for c in data[0]]
    # Filter out completely empty rows
    rows = []
    for row in data[1:]:
        # Skip rows where all values are None or empty
        if any(v is not None and str(v).strip() for v in row):
            rows.append({headers[i]: (str(v) if v is not None else "") for i, v in enumerate(row)})
    return headers, rows

def _rows_from_json(data, path=""):
    if path:
        for key in path.split("."):
            if isinstance(data, dict):
                data = data.get(key, data)
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError("No list found in API response. Try specifying a JSON key.")
    flat = []
    for item in data:
        if not isinstance(item, dict):
            continue
        flat.append({k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v) if v is not None else "") for k, v in item.items()})
    if not flat:
        raise ValueError("No records found.")
    return list(flat[0].keys()), flat

def _pack(headers, rows):
    buf = io.StringIO()
    w   = csv.DictWriter(buf, fieldnames=headers)
    w.writeheader(); w.writerows(rows)
    return base64.b64encode(buf.getvalue().encode()).decode()


def _get_dbt_connections(tid):
    return json.loads(get_all_settings(tid).get("saved_dbt_connections", "[]"))

def _save_dbt_connection(tid, name, cfg):
    conns = [c for c in _get_dbt_connections(tid) if c["name"] != name]
    conns.append({"name": name, **cfg})
    save_setting(tid, "saved_dbt_connections", json.dumps(conns))


def _review_line(name, amount, purchase_date, closed):
    """One row held back for a person to check, because it looks like a cancelled or written-off debt."""
    kind = "written-off" if closed.get("status") == WRITTEN_OFF else "cancelled"
    return (f"{name} R {float(amount or 0):.2f} ({purchase_date or 'no date'}) has the same name and amount as a "
            f"{kind} debt dated {closed.get('date_of_purchase') or 'unknown'}")


def _waived_amount_differs(debtor, amount):
    """True when a file would change the original amount of a debt that has a waiver (never allowed)."""
    try:
        return (float(debtor.get("total_waived") or 0) > 0 and amount is not None
                and abs(float(amount) - float(debtor.get("amount_owed") or 0)) >= 0.005)
    except (TypeError, ValueError):
        return False


def _waived_line(debtor, amount):
    return (f"{debtor['name']}: the file shows R {float(amount or 0):.2f} but part of this debt was waived, "
            f"so its original amount R {float(debtor.get('amount_owed') or 0):.2f} was kept")


@debtors_bp.route("/import", methods=["GET", "POST"])
@login_required
def import_debtors():
    if request.method == "POST":
        phase = request.form.get("phase", "upload")

        if phase == "upload":
            tid          = current_user.tenant_id
            source       = request.form.get("source", "file")
            delimiter    = request.form.get("delimiter", ",")
            has_header   = request.form.get("has_header", "1") == "1"
            date_fmt     = request.form.get("date_format", "%Y-%m-%d")
            dup_handling = request.form.get("dup_handling", "skip")
            save_as      = request.form.get("save_as", "").strip()
            use_saved    = request.form.get("use_saved", "").strip()
            opts = dict(delimiter=delimiter, has_header=has_header,
                        date_format=date_fmt, dup_handling=dup_handling)
            headers = rows = None

            if use_saved:
                conns = _get_dbt_connections(tid)
                cfg = next((c for c in conns if c["name"] == use_saved), None)
                if not cfg:
                    flash("Saved connection not found.", "danger")
                    return redirect(url_for("debtors.import_debtors"))
                source = cfg["source"]
                merged = {**request.form, "csv_url": cfg.get("url",""),
                          "api_url": cfg.get("api_url",""), "api_key": cfg.get("api_key",""),
                          "api_path": cfg.get("api_path","")}
            else:
                merged = request.form

            try:
                if source == "file":
                    f = request.files.get("csv_file")
                    if not f or not f.filename:
                        raise ValueError("Please choose a file.")
                    raw = f.read()
                    if f.filename.lower().endswith((".xlsx", ".xls")):
                        headers, rows = _rows_from_xlsx(raw)
                    else:
                        headers, rows = _rows_from_text(raw.decode("utf-8-sig", errors="replace"), delimiter, has_header)
                elif source == "url":
                    url = merged.get("csv_url", "").strip()
                    if not url: raise ValueError("Please enter a URL.")
                    resp = req_lib.get(url, timeout=15, headers={"User-Agent": "DebtorImporter/1.0"})
                    resp.raise_for_status()
                    if "json" in resp.headers.get("Content-Type", ""):
                        headers, rows = _rows_from_json(resp.json())
                    else:
                        _assert_csv_text(resp.text, url)
                        headers, rows = _rows_from_text(resp.text, delimiter, has_header)
                elif source == "api":
                    api_url  = merged.get("api_url", "").strip()
                    api_key  = merged.get("api_key", "").strip()
                    api_path = merged.get("api_path", "").strip()
                    if not api_url: raise ValueError("Please enter an API URL.")
                    h = {"User-Agent": "DebtorImporter/1.0"}
                    if api_key: h["Authorization"] = f"Bearer {api_key}"
                    resp = req_lib.get(api_url, timeout=15, headers=h)
                    resp.raise_for_status()
                    if "json" in resp.headers.get("Content-Type", "") or api_path:
                        headers, rows = _rows_from_json(resp.json(), api_path)
                    else:
                        _assert_csv_text(resp.text, api_url)
                        headers, rows = _rows_from_text(resp.text, delimiter, has_header)
            except Exception as e:
                flash(str(e), "danger")
                return render_template("debtors_import.html", phase="upload",
                                       active_tab=source, connections=_get_dbt_connections(tid))

            if save_as and source in ("url", "api"):
                _save_dbt_connection(tid, save_as, {
                    "source":   source,
                    "url":      merged.get("csv_url",""),
                    "api_url":  merged.get("api_url",""),
                    "api_key":  merged.get("api_key",""),
                    "api_path": merged.get("api_path",""),
                })
                flash(f"Connection '{save_as}' saved.", "success")

            # Save source config so Refresh can re-use it
            if source in ("url", "api"):
                config = {
                    "source":   source,
                    "url":      request.form.get("csv_url", ""),
                    "api_url":  request.form.get("api_url", ""),
                    "api_key":  request.form.get("api_key", ""),
                    "api_path": request.form.get("api_path", ""),
                }
                save_setting(current_user.tenant_id, "debtor_import_config", json.dumps(config))

            # Auto-detect column mapping and skip straight to review/edit
            mapping = _debtor_guess(headers)
            save_setting(current_user.tenant_id, "debtor_import_mapping", json.dumps(mapping))

            def _v(col, row, default=""):
                return row.get(col, default).strip() if col else default

            mapped = []
            for row in rows:
                name = _v(mapping.get("name", ""), row)
                if not name:
                    continue
                amt_raw = _v(mapping.get("amount_owed", ""), row, "0").replace(",", "").lstrip("R$£€")
                try:    amt = f"{float(amt_raw):.2f}"
                except: amt = "0.00"
                mapped.append({
                    "name":             name,
                    "phone":            _v(mapping.get("phone", ""), row),
                    "email":            _v(mapping.get("email", ""), row),
                    "amount_owed":      amt,
                    "date_of_purchase": _v(mapping.get("date_of_purchase", ""), row) or date.today().isoformat(),
                    "products_owed":    _v(mapping.get("products_owed", ""), row),
                    "notes":            _v(mapping.get("notes", ""), row),
                    "notify_method":    "email",
                    "reminder_days":    "14",
                })

            if not mapped:
                # If headers found but no data rows, allow proceeding with empty data
                if headers:
                    flash("No data rows found. You can add records manually in the next step, or upload a file with data.", "warning")
                    rows_json = base64.b64encode(json.dumps([]).encode()).decode()
                    return render_template("debtors_import.html", phase="edit",
                                           rows=[], rows_json=rows_json,
                                           freq_options=FREQ_OPTIONS, opts=opts, col=mapping)
                else:
                    flash("Could not find column headers. Make sure the first row contains column names.", "danger")
                    return render_template("debtors_import.html", phase="upload", active_tab=source)

            rows_json = base64.b64encode(json.dumps(mapped).encode()).decode()
            flash(f"{len(mapped)} record(s) loaded. Review and edit before importing.", "info")
            return render_template("debtors_import.html", phase="edit",
                                   rows=mapped, rows_json=rows_json,
                                   freq_options=FREQ_OPTIONS, opts=opts, col=mapping)

        elif phase == "review":
            csv_b64 = request.form.get("csv_b64", "")
            try:
                text = base64.b64decode(csv_b64).decode("utf-8-sig", errors="replace")
            except Exception:
                flash("Upload data lost — please try again.", "danger")
                return redirect(url_for("debtors.import_debtors"))

            mapping = {k: request.form.get(f"map_{k}", "") for k in _DEBTOR_GUESSES}
            if not mapping["name"]:
                flash("You must map the Name column.", "danger")
                return redirect(url_for("debtors.import_debtors"))

            def _v(col, row, default=""):
                return row.get(col, default).strip() if col else default

            reader = csv.DictReader(io.StringIO(text))
            mapped = []
            for row in reader:
                name = _v(mapping["name"], row)
                if not name:
                    continue
                amt_raw = _v(mapping["amount_owed"], row, "0").replace(",", "").lstrip("R$£€")
                try:    amt = f"{float(amt_raw):.2f}"
                except: amt = "0.00"
                mapped.append({
                    "name":             name,
                    "phone":            _v(mapping["phone"], row),
                    "email":            _v(mapping["email"], row),
                    "amount_owed":      amt,
                    "date_of_purchase": _v(mapping["date_of_purchase"], row) or date.today().isoformat(),
                    "products_owed":    _v(mapping["products_owed"], row),
                    "notes":            _v(mapping["notes"], row),
                    "notify_method":    "email",
                    "reminder_days":    "14",
                })

            # Save mapping so Refresh can skip the mapping step
            save_setting(current_user.tenant_id, "debtor_import_mapping", json.dumps(mapping))

            rows_json = base64.b64encode(json.dumps(mapped).encode()).decode()
            return render_template("debtors_import.html", phase="edit",
                                   rows=mapped, rows_json=rows_json,
                                   freq_options=FREQ_OPTIONS)

        elif phase == "confirm":
            rows_json = request.form.get("rows_json", "")
            try:
                rows = json.loads(base64.b64decode(rows_json).decode())
            except Exception:
                flash("Data lost — please start over.", "danger")
                return redirect(url_for("debtors.import_debtors"))

            fields = ["name","phone","email","amount_owed","date_of_purchase",
                      "products_owed","notes","notify_method","reminder_days"]
            form_data = {f: request.form.getlist(f) for f in fields}
            dels      = set(request.form.getlist("delete_row"))

            dup_handling = request.form.get("dup_handling", "skip")
            date_fmt     = request.form.get("date_format", "%Y-%m-%d")
            tid = current_user.tenant_id

            from datetime import datetime as _dt
            def parse_date(d):
                if not d: return date.today().isoformat()
                for fmt in [date_fmt, "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y"]:
                    try: return _dt.strptime(d, fmt).strftime("%Y-%m-%d")
                    except: continue
                return d

            imported = skipped = skipped_cancelled = skipped_waived = 0
            needs_review = []
            for i, row in enumerate(rows):
                if str(i) in dels:
                    continue
                def fv(f): return (form_data[f][i] if i < len(form_data[f]) else row.get(f, "")).strip()
                name = fv("name")
                if not name:
                    skipped += 1
                    continue
                try:
                    amt_raw = fv("amount_owed").replace(",","").lstrip("R$£€")
                    kwargs = dict(
                        name             = name,
                        phone            = fv("phone"),
                        email            = fv("email"),
                        amount_owed      = float(amt_raw or 0),
                        date_of_purchase = parse_date(fv("date_of_purchase")),
                        products_owed    = fv("products_owed"),
                        notes            = fv("notes"),
                        notify_method    = fv("notify_method") or "email",
                        reminder_days    = int(fv("reminder_days") or 14),
                    )
                    match = cancelled_debt_match(tid, name, kwargs["amount_owed"], kwargs["date_of_purchase"],
                                                 kwargs["phone"])
                    if match and match["kind"] == "same":
                        # The same debt was cancelled or written off: an import never re-creates it.
                        skipped += 1
                        if match["debtor"]["status"] == WRITTEN_OFF:
                            skipped_waived += 1
                        else:
                            skipped_cancelled += 1
                        continue
                    if match:
                        # Same name and amount as a cancelled debt but a different date or phone: a person decides.
                        skipped += 1
                        needs_review.append(_review_line(name, kwargs["amount_owed"], kwargs["date_of_purchase"],
                                                         match["debtor"]))
                        continue
                    if dup_handling == "overwrite":
                        existing = get_debtor_by_name(tid, name)
                        if existing:
                            changes = {k: v for k, v in kwargs.items() if k != "name"}
                            if _waived_amount_differs(existing, changes.get("amount_owed")):
                                changes.pop("amount_owed")
                                needs_review.append(_waived_line(existing, kwargs["amount_owed"]))
                            update_debtor(tid, existing["id"], **changes)
                        else:
                            add_debtor(tid, **kwargs)
                    elif dup_handling == "add":
                        add_debtor(tid, **kwargs)
                    else:  # skip
                        existing = get_debtor_by_name(tid, name)
                        if not existing:
                            add_debtor(tid, **kwargs)
                        else:
                            skipped += 1
                            continue
                    imported += 1
                except Exception:
                    skipped += 1

            # Log the import event
            source = request.form.get("source", "file")
            log_debtor_import(tid, source, imported, 0, skipped)

            flash(f"Imported {imported} debtor(s).{' '+str(skipped)+' skipped.' if skipped else ''}", "success")
            if skipped_cancelled:
                flash(f"{skipped_cancelled} row(s) match cancelled debts and were not re-created. "
                      "Cancelled debts stay under the Cancelled tab.", "info")
            if skipped_waived:
                flash(f"{skipped_waived} row(s) match written-off debts and were not re-created. "
                      "Written-off debts stay under the Written off tab.", "info")
            if needs_review:
                flash("Not imported, please check: " + "; ".join(needs_review[:20])
                      + (f"; and {len(needs_review) - 20} more" if len(needs_review) > 20 else "")
                      + ". If a row is a new debt, add it with Add Debtor.", "warning")
            return redirect(url_for("debtors.index"))

    return render_template("debtors_import.html", phase="upload",
                           connections=_get_dbt_connections(current_user.tenant_id))


@debtors_bp.route("/import-history")
@login_required
def import_history():
    tid = current_user.tenant_id
    history = get_debtor_import_history(tid, limit=50)
    return render_template("debtors_import_history.html", history=history)


@debtors_bp.route("/refresh-source")
@login_required
def refresh_source():
    tid      = current_user.tenant_id
    settings = get_all_settings(tid)
    raw_cfg  = settings.get("debtor_import_config", "")
    raw_map  = settings.get("debtor_import_mapping", "")

    if not raw_cfg:
        flash("No saved import source found. Please use Import first to set up a source.", "warning")
        return redirect(url_for("debtors.import_debtors"))

    try:
        cfg     = json.loads(raw_cfg)
        mapping = json.loads(raw_map) if raw_map else {}
    except Exception:
        flash("Saved source config is corrupted. Please re-import to reset it.", "danger")
        return redirect(url_for("debtors.import_debtors"))

    # Re-fetch from saved source
    try:
        source = cfg.get("source", "url")
        if source == "url":
            url = cfg.get("url", "")
            if not url:
                raise ValueError("No URL saved.")
            resp = req_lib.get(url, timeout=15, headers={"User-Agent": "DebtorImporter/1.0"})
            resp.raise_for_status()
            if "json" in resp.headers.get("Content-Type", ""):
                headers, rows = _rows_from_json(resp.json())
            else:
                _assert_csv_text(resp.text, url)
                headers, rows = _rows_from_text(resp.text)
        elif source == "api":
            api_url  = cfg.get("api_url", "")
            api_key  = cfg.get("api_key", "")
            api_path = cfg.get("api_path", "")
            if not api_url:
                raise ValueError("No API URL saved.")
            h = {"User-Agent": "DebtorImporter/1.0"}
            if api_key:
                h["Authorization"] = f"Bearer {api_key}"
            resp = req_lib.get(api_url, timeout=15, headers=h)
            resp.raise_for_status()
            if "json" in resp.headers.get("Content-Type", "") or api_path:
                headers, rows = _rows_from_json(resp.json(), api_path)
            else:
                _assert_csv_text(resp.text, api_url)
                headers, rows = _rows_from_text(resp.text)
        else:
            flash("Saved source is a file upload — please use Import and re-upload the file.", "warning")
            return redirect(url_for("debtors.import_debtors"))
    except Exception as e:
        flash(f"Refresh failed: {e}", "danger")
        return redirect(url_for("debtors.index"))

    # Apply saved mapping if we have it, otherwise re-guess
    if not mapping:
        mapping = _debtor_guess(headers)

    # Map rows using saved mapping
    def _v(col, row, default=""):
        return row.get(col, default).strip() if col else default

    mapped = []
    for row in rows:
        name = _v(mapping.get("name", ""), row)
        if not name:
            continue
        amt_raw = _v(mapping.get("amount_owed", ""), row, "0").replace(",", "").lstrip("R$£€")
        try:    amt = f"{float(amt_raw):.2f}"
        except: amt = "0.00"
        mapped.append({
            "name":             name,
            "phone":            _v(mapping.get("phone", ""), row),
            "email":            _v(mapping.get("email", ""), row),
            "amount_owed":      amt,
            "date_of_purchase": _v(mapping.get("date_of_purchase", ""), row) or date.today().isoformat(),
            "products_owed":    _v(mapping.get("products_owed", ""), row),
            "notes":            _v(mapping.get("notes", ""), row),
            "notify_method":    "email",
            "reminder_days":    "14",
        })

    rows_json = base64.b64encode(json.dumps(mapped).encode()).decode()
    flash(f"Refreshed from source — {len(mapped)} record(s) fetched. Review before importing.", "info")
    return render_template("debtors_import.html", phase="edit",
                           rows=mapped, rows_json=rows_json,
                           freq_options=FREQ_OPTIONS, col=mapping)


@debtors_bp.route("/sync-from-file", methods=["POST"])
@login_required
def sync_from_file():
    """Sync debtors from uploaded file. Returns stats: added, updated."""
    try:
        tid = current_user.tenant_id
        f = request.files.get("file")
        connection_id = request.form.get("connection_id")  # Optional: for updating existing connection

        if not f or not f.filename:
            return jsonify(ok=False, msg="Please select a file"), 400

        # Parse file
        fname = f.filename.lower()
        raw = f.read()
        try:
            if fname.endswith((".xlsx", ".xls")):
                headers, rows = _rows_from_xlsx(raw)
            else:
                headers, rows = _rows_from_text(raw.decode("utf-8-sig", errors="replace"))
        except Exception as e:
            return jsonify(ok=False, msg=f"Failed to parse file: {e}"), 400

        if not rows:
            return jsonify(ok=False, msg="File is empty"), 400

        # Get existing debtors
        all_debtors = get_all_debtors(tid, show_paid=True)
        # Cancelled debts are closed history: a file never updates or reopens them.
        by_name = {d.get("name", "").lower(): d for d in all_debtors if d.get("status") != CANCELLED}
        by_id = {d["id"]: d for d in all_debtors}

        # Guess mapping
        mapping = _debtor_guess(headers)

        def _v(col, row, default=""):
            return row.get(col, default).strip() if col else default

        # Process rows
        updated = added = skipped_cancelled = skipped_waived = 0
        needs_review = []
        for row in rows:
            name = _v(mapping.get("name", ""), row)
            if not name:
                continue

            email = _v(mapping.get("email", ""), row)
            phone = _v(mapping.get("phone", ""), row)
            amt_raw = _v(mapping.get("amount_owed", ""), row, "0").replace(",", "").lstrip("R$£€")
            try:
                amt = float(amt_raw)
            except:
                amt = 0.0

            # Match by name (case-insensitive)
            existing = by_name.get(name.lower())
            if existing:
                # Update only non-empty fields
                updates = {}
                if email:
                    updates["email"] = email
                if phone:
                    updates["phone"] = phone
                if amt > 0:
                    updates["amount_owed"] = amt
                if _waived_amount_differs(existing, updates.get("amount_owed")):
                    updates.pop("amount_owed")
                    needs_review.append({"name": name, "amount": amt, "date": "",
                                         "reason": _waived_line(existing, amt)})
                if updates:
                    update_debtor(tid, existing["id"], **updates)
                    updated += 1
            else:
                # A new debtor needs its real purchase date from the file; a missing date is never invented.
                purchase_date = import_purchase_date(_v(mapping.get("date_of_purchase", ""), row))
                match = cancelled_debt_match(tid, name, amt, purchase_date, phone)
                if match and match["kind"] == "same":
                    # the same debt was cancelled or written off: never re-create it
                    if match["debtor"]["status"] == WRITTEN_OFF:
                        skipped_waived += 1
                    else:
                        skipped_cancelled += 1
                    continue
                if match:
                    needs_review.append({"name": name, "amount": amt, "date": purchase_date or "",
                                         "reason": _review_line(name, amt, purchase_date, match["debtor"])})
                    continue
                if not purchase_date:
                    needs_review.append({"name": name, "amount": amt, "date": "",
                                         "reason": f"{name} R {amt:.2f} has no valid purchase date in the file"})
                    continue
                did = add_debtor(tid, name, email=email, phone=phone, amount_owed=amt,
                                 date_of_purchase=purchase_date)
                if did:
                    added += 1

        # Update last_sync_at for the connection if provided
        if connection_id:
            try:
                from ..tenant_db import get_conn as get_tenant_conn
                from datetime import datetime
                conn = get_tenant_conn(tid)
                conn.execute("""
                    UPDATE data_source_connections
                    SET last_sync_at = ?, last_sync_status = 'success'
                    WHERE id = ?
                """, (datetime.now().isoformat(), connection_id))
                conn.commit()
                conn.close()
            except Exception as e:
                current_app.logger.warning(f"Could not update connection metadata: {e}")

        return jsonify(ok=True, added=added, updated=updated, skipped_cancelled=skipped_cancelled,
                       skipped_waived=skipped_waived, needs_review=needs_review)
    except Exception as e:
        return jsonify(ok=False, msg=str(e)), 400


@debtors_bp.route("/delete-all", methods=["POST"])
@login_required
def bulk_delete_all():
    """Bulk deletion was removed. Nothing is deleted."""
    return jsonify(ok=False, msg=_NO_DELETION), 410


@debtors_bp.route("/delete-selected", methods=["POST"])
@login_required
def bulk_delete_selected():
    """Bulk deletion was removed. Nothing is deleted."""
    return jsonify(ok=False, msg=_NO_DELETION), 410


_ALLOWED_DBT_FIELDS = {'name','phone','email','amount_owed','date_of_purchase','products_owed','notes','notify_method','reminder_days'}

@debtors_bp.route("/<int:did>/update-field", methods=["POST"])
@login_required
def update_field(did):
    data  = request.get_json(silent=True) or {}
    field = data.get("field", "")
    value = data.get("value", "")
    if field not in _ALLOWED_DBT_FIELDS:
        return jsonify(ok=False, msg="Invalid field.")
    try:
        if field == 'amount_owed':
            value = float(str(value).replace(",", "").lstrip("R$£€") or 0)
        elif field == 'reminder_days':
            value = int(value)
        update_debtor(current_user.tenant_id, did, **{field: value})
        return jsonify(ok=True)
    except Exception as e:
        return jsonify(ok=False, msg=str(e))


@debtors_bp.route("/suggest")
@login_required
def suggest():
    q   = request.args.get("q", "").strip().lower()
    tid = current_user.tenant_id
    all_rows = get_all_debtors(tid, show_paid=False)
    hits = [d for d in all_rows if q in d["name"].lower()] if q else all_rows
    return jsonify([{
        "id":      d["id"],
        "name":    d["name"],
        "contact": d["email"] or d["phone"] or "",
        "amount":  d["amount_owed"],
        "method":  d["notify_method"],
    } for d in hits[:10]])


@debtors_bp.route("/<int:did>/reminder-preview")
@login_required
def reminder_preview(did):
    """Exactly what this debtor's reminder would say, to whom and how. Sends nothing."""
    from ..services import debtor_reminders
    try:
        return jsonify(debtor_reminders.preview(current_user.tenant_id, did))
    except debtor_reminders.NotFound:
        return jsonify(error="Debtor not found."), 404


@debtors_bp.route("/<int:did>/send", methods=["POST"])
@login_required
def send_one(did):
    """Send one payment reminder to this debtor's own contact. Once per customer per day; every attempt is logged."""
    from ..services import debtor_reminders
    data = request.get_json(silent=True) or {}
    try:
        result = debtor_reminders.send(current_user.tenant_id, did, token=str(data.get("token") or "") or None,
                                       confirm_resend=data.get("confirm_resend") is True)
    except debtor_reminders.NotFound:
        return jsonify(ok=False, msg="Debtor not found."), 404
    except debtor_reminders.ReminderError as exc:
        return jsonify(ok=False, msg=str(exc))
    if result["status"] == "changed":
        return jsonify(ok=False, msg=result["msg"], status="changed", preview=result["preview"]), 409
    return jsonify(ok=result["ok"], msg=result["msg"], status=result["status"])


@debtors_bp.route("/<int:did>/consent", methods=["POST"])
@login_required
def reminder_consent(did):
    """Record that the customer agreed to, or withdrew from, automatic email reminders. Kept as history."""
    from ..services import consent, debtor_reminders
    from ..services.debt_notifier import _extract_email
    debtor = get_debtor(current_user.tenant_id, did)
    if not debtor:
        return jsonify(ok=False, msg="Debtor not found."), 404
    action = str((request.get_json(silent=True) or {}).get("action", ""))
    status = {"agree": "given", "withdraw": "withdrawn"}.get(action)
    if not status:
        return jsonify(ok=False, msg="Choose agree or withdraw."), 400
    address = _extract_email(debtor.get("email") or "")
    try:
        consent.record(current_user.tenant_id, debtor, "email", status, address,
                       getattr(current_user, "username", "") or "")
    except consent.ConsentError as exc:
        return jsonify(ok=False, msg=str(exc)), 400
    return jsonify(ok=True, consent=consent.describe(current_user.tenant_id, debtor, address),
                   preview=debtor_reminders.preview(current_user.tenant_id, did))


@debtors_bp.route("/<int:did>/whatsapp-opened", methods=["POST"])
@login_required
def whatsapp_opened(did):
    """Log that WhatsApp was opened with the reminder ready. Not counted as sent."""
    from ..services import debtor_reminders
    try:
        return jsonify(debtor_reminders.opened_in_whatsapp(current_user.tenant_id, did))
    except debtor_reminders.NotFound:
        return jsonify(ok=False, msg="Debtor not found."), 404
    except debtor_reminders.ReminderError as exc:
        return jsonify(ok=False, msg=str(exc)), 400


def _actor_name():
    return getattr(current_user, "username", "") or ""


def _record_panel_consent(tid, did, choice):
    """The owner ticked that the customer agreed. Never pre-ticked; recorded only after the debt was saved."""
    if not choice or not choice.get("consent"):
        return None
    from ..services import consent
    from ..services.debt_notifier import _extract_email
    debtor = get_debtor(tid, did)
    try:
        consent.record(tid, debtor, "email", "given", _extract_email(debtor.get("email") or ""), _actor_name())
        return None
    except consent.ConsentError as exc:
        return f"Consent was not recorded: {exc}"


@debtors_bp.route("/<int:did>/reminders", methods=["POST"])
@login_required
def save_reminders(did):
    """Change this debt's own reminder schedule: next date, repeat, method. The purchase date is never changed."""
    from ..services import reminder_schedule
    tid = current_user.tenant_id
    debtor = get_debtor(tid, did)
    wants_json = request.is_json
    data = request.get_json(silent=True) if wants_json else request.form
    def reply(ok, msg, code=200):
        if wants_json:
            return jsonify(ok=ok, msg=msg), code
        flash(msg, "success" if ok else "danger")
        return redirect(url_for("debtors.detail", did=did), code=303)
    if not debtor:
        return reply(False, "Debtor not found.", 404)
    if debtor.get("status") == CANCELLED or debtor.get("is_paid"):
        return reply(False, "This debt is closed, so it has no reminders.", 400)
    choice = reminder_schedule.choice_from(data) or {}
    if data.get("rem_next") == "none":
        choice["next"] = "none"
    try:
        changes = reminder_schedule.change(tid, debtor, choice)
    except reminder_schedule.ScheduleError as exc:
        return reply(False, f"Not saved: {exc}", 400)
    update_debtor(tid, did, **changes)
    reminder_schedule.record(tid, did, "schedule", source="manual", by=_actor_name(),
                             due=changes.get("next_reminder_date"),
                             detail=f"Next {changes.get('next_reminder_date') or 'none'}; "
                                    f"{reminder_schedule.repeat_text(changes.get('repeat_days', reminder_schedule.repeat_of(tid, debtor)))}; "
                                    f"{reminder_schedule.METHODS[changes.get('reminder_method') or reminder_schedule.method_of(debtor)]}")
    problem = _record_panel_consent(tid, did, choice)
    return reply(problem is None, problem or "Reminder settings saved.")


@debtors_bp.route("/<int:did>/mark-reminded", methods=["POST"])
@login_required
def mark_reminded(did):
    """The owner reminded the customer themself (or dealt with it). Nothing is sent by AutoStack."""
    from ..services import debtor_reminders
    try:
        result = debtor_reminders.mark_reminded(current_user.tenant_id, did, _actor_name())
    except debtor_reminders.NotFound:
        result = {"ok": False, "msg": "Debtor not found."}
    except debtor_reminders.ReminderError as exc:
        result = {"ok": False, "msg": str(exc)}
    if request.is_json:
        return jsonify(result), (200 if result["ok"] else 400)
    flash(result["msg"], "success" if result["ok"] else "warning")
    return redirect(_back(url_for("debtors.index")), code=303)


@debtors_bp.route("/reminder-consent")
@login_required
def reminder_consent_status():
    """For the reminder panel: the customer's email address and whether they agreed to automatic reminders."""
    from ..services import consent
    from ..services.auto_notifications import reminder_requirement, reminder_schedule as auto_cfg
    from ..services.debt_notifier import _extract_email
    tid = current_user.tenant_id
    cid = request.args.get("customer_id", "")
    did = request.args.get("debtor_id", "")
    subject, email = None, ""
    if did.isdigit():
        subject = get_debtor(tid, int(did))
        email = (subject or {}).get("email") or ""
    elif cid.isdigit():
        from ..tenant_db import get_customer
        customer = get_customer(tid, int(cid))
        if customer:
            subject = {"id": 0, "customer_id": customer["id"]}
            email = customer.get("email") or ""
    elif request.args.get("email") is not None:
        subject = {"id": 0, "customer_id": None}
        email = request.args.get("email", "")
    address = _extract_email(email)
    valid = "@" in address
    state = consent.describe(tid, subject, address) if (subject and valid and (subject.get("customer_id")
                                                                                or subject.get("id"))) \
        else {"status": "none", "text": "Not agreed yet."}
    cfg = auto_cfg(tid)
    delivery_problem = None if cfg["enabled"] else "Automatic customer emails are switched off in Settings."
    delivery_problem = delivery_problem or reminder_requirement(tid)
    return jsonify(email=address if valid else "", valid_email=valid, consent=state,
                   delivery_ready=delivery_problem is None, delivery_problem=delivery_problem,
                   send_time=cfg["time"])


# ── Excel/API Synchronization Routes ──────────────────────────────────────────

@debtors_bp.route("/enable-sync", methods=["POST"])
@login_required
def enable_sync():
    """Enable automatic syncing for a saved connection."""
    tid = current_user.tenant_id
    connection_name = request.form.get("connection_name", "").strip()

    if not connection_name:
        return jsonify(ok=False, msg="Please select a connection")

    conns = _get_dbt_connections(tid)
    cfg = next((c for c in conns if c["name"] == connection_name), None)

    if not cfg:
        return jsonify(ok=False, msg="Connection not found")

    # Save sync config
    sync_cfg = {
        "enabled": True,
        "connection_name": connection_name,
        "source": cfg.get("source"),
        "url": cfg.get("url"),
        "api_url": cfg.get("api_url"),
        "api_key": cfg.get("api_key"),
        "api_path": cfg.get("api_path"),
        "unique_key_field": request.form.get("unique_key_field", "Invoice No."),
        "mapping": json.loads(request.form.get("mapping", "{}")),
    }

    save_setting(tid, "excel_sync_config", json.dumps(sync_cfg))
    return jsonify(ok=True, msg=f"Sync enabled for '{connection_name}'")


@debtors_bp.route("/sync-now", methods=["POST"])
@login_required
def sync_now():
    """Manually trigger synchronization."""
    tid = current_user.tenant_id
    settings = get_all_settings(tid)
    sync_cfg_raw = settings.get("excel_sync_config", "")

    if not sync_cfg_raw:
        return jsonify(ok=False, msg="No sync connection configured")

    try:
        cfg = json.loads(sync_cfg_raw)
    except:
        return jsonify(ok=False, msg="Sync configuration is corrupted")

    if not cfg.get("enabled"):
        return jsonify(ok=False, msg="Sync is not enabled")

    # Run sync
    source = cfg.get("source", "url")
    source_cfg = {
        "url": cfg.get("url"),
        "api_url": cfg.get("api_url"),
        "api_key": cfg.get("api_key"),
        "api_path": cfg.get("api_path"),
    }

    stats = detect_and_apply_changes(
        tid,
        source,
        source_cfg,
        cfg.get("mapping", {}),
        cfg.get("unique_key_field", "Invoice No."),
        external_source="excel_sync"
    )

    msg = f"✓ Added {stats.get('added', 0)}, Updated {stats.get('updated', 0)}, Removed {stats.get('removed', 0)}"
    if stats.get("errors"):
        return jsonify(ok=True, msg=msg, errors=stats["errors"], partial=True)
    return jsonify(ok=True, msg=msg)


@debtors_bp.route("/sync-status")
@login_required
def sync_status():
    """Get sync status."""
    tid = current_user.tenant_id
    status = get_sync_status(tid)
    return jsonify(status)


@debtors_bp.route("/sync-history")
@login_required
def sync_history():
    """View sync audit log."""
    tid = current_user.tenant_id
    limit = request.args.get("limit", 100, type=int)
    history = get_sync_audit_log(tid, limit=limit)
    return render_template("sync_history.html", history=history)
