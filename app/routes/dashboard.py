import json
from datetime import datetime, date
from io import BytesIO
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, abort, jsonify, send_file
from flask_login import login_required, current_user
from ..tenant_db import (get_stats, get_low_stock_products, init_tenant_db, get_setting, save_setting,
                          count_overdue_debtors, count_partially_paid_debtors, get_conn, get_customer, get_all_products)

dashboard_bp = Blueprint("dashboard", __name__)

DEFAULT_SLIDES = []


def _get_todays_sales(tid):
    """Get total sales for today."""
    try:
        conn = get_conn(tid)
        today = date.today().isoformat()
        result = conn.execute(
            "SELECT COALESCE(SUM(total), 0) FROM invoices WHERE DATE(sale_date) = ? AND status='completed'",
            (today,)
        ).fetchone()
        conn.close()
        return result[0] if result else 0.0
    except:
        return 0.0


def _get_todays_transaction_count(tid):
    """Get number of completed sales today."""
    try:
        conn = get_conn(tid)
        today = date.today().isoformat()
        result = conn.execute(
            "SELECT COUNT(*) FROM invoices WHERE DATE(sale_date) = ? AND status='completed'",
            (today,)
        ).fetchone()
        conn.close()
        return result[0] if result else 0
    except:
        return 0


def _get_this_month_sales(tid):
    """Get total sales for this month."""
    try:
        conn = get_conn(tid)
        today = date.today()
        year_month = today.strftime("%Y-%m")
        result = conn.execute(
            "SELECT COALESCE(SUM(total), 0) FROM invoices WHERE DATE(sale_date) LIKE ? AND status='completed'",
            (f"{year_month}%",)
        ).fetchone()
        conn.close()
        return result[0] if result else 0.0
    except:
        return 0.0


def _get_recent_sales(tid, limit=5):
    """Get recent completed sales."""
    try:
        conn = get_conn(tid)
        rows = conn.execute("""
            SELECT
                i.id, i.invoice_number, i.customer_id, i.payment_method, i.total, i.sale_date
            FROM invoices i
            WHERE i.status='completed'
            ORDER BY i.sale_date DESC, i.id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        conn.close()

        sales = []
        for row in rows:
            inv_id, inv_num, cust_id, pay_method, total, sale_date = row
            customer_name = "Walk-in"
            if cust_id:
                try:
                    cust = get_customer(tid, cust_id)
                    if cust:
                        customer_name = cust['name']
                except:
                    pass

            # Parse sale_date to extract time
            try:
                dt = datetime.fromisoformat(sale_date)
                time_str = dt.strftime("%H:%M")
            except:
                time_str = ""

            sales.append({
                'invoice_number': inv_num,
                'customer_name': customer_name,
                'payment_method': pay_method or 'cash',
                'total': total,
                'time': time_str
            })
        return sales
    except:
        return []


def _get_products_without_selling_price(tid):
    """Count products with no selling price (NULL only, per POS validation)."""
    try:
        conn = get_conn(tid)
        result = conn.execute(
            "SELECT COUNT(*) FROM products WHERE (deleted=0 OR deleted IS NULL) AND selling_price IS NULL"
        ).fetchone()
        conn.close()
        return result[0] if result else 0
    except:
        return 0


def _get_slides(tid):
    raw = get_setting(tid, "carousel_slides", "")
    if raw:
        try:
            slides = json.loads(raw)
            if slides:
                return slides
        except Exception:
            pass
    return DEFAULT_SLIDES


@dashboard_bp.route("/")
def index():
    # Allow unauthenticated access for PWA installability checks
    # but redirect to login if not authenticated
    if not current_user.is_authenticated:
        return redirect(url_for("auth.login"))
    tid = current_user.tenant_id
    init_tenant_db(tid)
    stats  = get_stats(tid)
    low    = get_low_stock_products(tid)
    slides = _get_slides(tid)
    from ..services.carousel_images import with_slots
    slide_slots = {s["slot"]: s for s in with_slots(slides)}

    # Needs Attention metrics
    from ..services.debtor_reminders import due_for_owner
    reminders_due = due_for_owner(tid)          # the same list as the Debtors page
    overdue_count = len(reminders_due)
    partially_paid_count = count_partially_paid_debtors(tid)

    # POS Sales Overview metrics
    todays_sales = _get_todays_sales(tid)
    todays_transaction_count = _get_todays_transaction_count(tid)
    this_month_sales = _get_this_month_sales(tid)
    recent_sales = _get_recent_sales(tid)
    no_selling_price_count = _get_products_without_selling_price(tid)

    return render_template("dashboard.html", stats=stats, low=low, slides=slides, slide_slots=slide_slots,
                          overdue_count=overdue_count, reminders_due=reminders_due,
                          partially_paid_count=partially_paid_count,
                          todays_sales=todays_sales,
                          todays_transaction_count=todays_transaction_count,
                          this_month_sales=this_month_sales,
                          recent_sales=recent_sales,
                          no_selling_price_count=no_selling_price_count)


@dashboard_bp.route("/carousel/save", methods=["POST"])
@login_required
def save_carousel():
    # The editor is shown to administrators only; the server enforces the same rule.
    if not current_user.is_admin:
        abort(403)
    from ..services.carousel_images import existing_ids, remove_unused
    tid = current_user.tenant_id
    requested = {}
    for i in range(1, 6):
        raw = request.form.get(f"slide_image_{i}", "").strip()
        requested[i] = int(raw) if raw.isdigit() else None
    uploaded = existing_ids(tid, [v for v in requested.values() if v])
    slides = []
    for i in range(1, 6):  # support up to 5 slides
        url   = request.form.get(f"slide_url_{i}", "").strip()
        title = request.form.get(f"slide_title_{i}", "").strip()
        sub   = request.form.get(f"slide_sub_{i}", "").strip()
        image_id = requested[i] if requested[i] in uploaded else None
        if image_id:  # an uploaded image takes the place of an image URL
            slides.append({"url": url_for("dashboard.carousel_image", image_id=image_id), "image_id": image_id,
                           "title": title, "subtitle": sub})
        elif url:
            slides.append({"url": url, "title": title, "subtitle": sub})
    if not slides:
        slides = DEFAULT_SLIDES
    save_setting(tid, "carousel_slides", json.dumps(slides))
    remove_unused(tid, [s["image_id"] for s in slides if s.get("image_id")])
    flash("Carousel updated.", "success")
    return redirect(url_for("dashboard.index"))


@dashboard_bp.route("/carousel/slides/<int:slot>", methods=["POST"])
@login_required
def save_carousel_slide(slot):
    """Automatic save of one editor slide (image, image URL, title, subtitle). Administrators only."""
    if not current_user.is_admin:
        return jsonify({"error": "Only administrators can change the carousel."}), 403
    from ..services.carousel_images import CarouselImageError, save_slot
    data = request.get_json(silent=True) or {}
    raw_id = data.get("image_id")
    image_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0 else None
    text = lambda key, limit: str(data.get(key) or "").strip()[:limit]
    url = text("url", 2000)
    if url and not url.lower().startswith(("http://", "https://")):
        return jsonify({"error": "Use an image link starting with http:// or https://."}), 400
    try:
        slides, slide = save_slot(current_user.tenant_id, slot, image_id, "" if image_id else url,
                                  text("title", 200), text("subtitle", 300),
                                  lambda i: url_for("dashboard.carousel_image", image_id=i))
    except CarouselImageError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"slides": slides, "slide": slide})


@dashboard_bp.route("/carousel/images", methods=["POST"])
@login_required
def upload_carousel_image():
    """Upload one carousel image for the signed-in shop (administrators only). The slide uses it once saved."""
    if not current_user.is_admin:
        return jsonify({"error": "Only administrators can change the carousel."}), 403
    from ..services.carousel_images import MAX_UPLOAD_BYTES, CarouselImageError, save_image
    file = request.files.get("image")
    if file is None or not file.filename:
        return jsonify({"error": "Choose an image to upload."}), 400
    data = file.stream.read(MAX_UPLOAD_BYTES + 1)
    try:
        saved = save_image(current_user.tenant_id, data, file.filename)
    except CarouselImageError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({**saved, "url": url_for("dashboard.carousel_image", image_id=saved["id"])}), 201


@dashboard_bp.route("/carousel/images/<int:image_id>", methods=["GET"])
@login_required
def carousel_image(image_id):
    """A carousel image of the signed-in shop only; other shops' image ids are simply not found."""
    from ..services.carousel_images import get_image
    image = get_image(current_user.tenant_id, image_id)
    if not image:
        abort(404)
    response = send_file(BytesIO(image["content"]), mimetype=image["mime"], max_age=0, conditional=False, etag=False)
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response
