from flask import Blueprint, render_template, jsonify, request
from flask_login import login_required, current_user
from ..tenant_db import get_notification_log, get_low_stock_products, get_setting
from ..tenant_db import log_notification

notifications_bp = Blueprint("notifications", __name__)


@notifications_bp.route("/")
@login_required
def index():
    logs = get_notification_log(current_user.tenant_id)
    return render_template("notifications.html", logs=logs)


@notifications_bp.route("/send-alert", methods=["POST"])
@login_required
def send_alert():
    tid   = current_user.tenant_id
    low   = get_low_stock_products(tid)
    if not low:
        return jsonify(ok=False, msg="All stock levels are OK — no alert needed.")

    from ..services.notifier import send_low_stock_alert
    ok, msg = send_low_stock_alert(tid, low)
    log_notification(tid, "inventory_alert", "", f"{len(low)} items", "SUCCESS" if ok else f"FAILED: {msg}")
    return jsonify(ok=ok, msg=msg)


@notifications_bp.route("/alerts/preview", methods=["GET"])
@login_required
def alert_preview():
    """Exactly what the selected alert would send, to whom and how. Sends nothing."""
    from ..services.shop_alerts import AlertError, preview
    try:
        return jsonify(preview(current_user.tenant_id, request.args.get("type", "")))
    except AlertError as exc:
        return jsonify(error=str(exc)), 400


@notifications_bp.route("/alerts/send", methods=["POST"])
@login_required
def alert_send():
    """Send the previewed alert once it was confirmed. A changed alert is shown again instead of being sent."""
    from ..services.shop_alerts import AlertError, send
    data = request.get_json(silent=True) or {}
    try:
        result = send(current_user.tenant_id, str(data.get("type", "")), str(data.get("token", "")))
    except AlertError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(result), (409 if result["changed"] else 200)
