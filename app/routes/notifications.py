from flask import Blueprint, render_template, jsonify, request
from flask_login import login_required, current_user
from ..tenant_db import get_notification_log

notifications_bp = Blueprint("notifications", __name__)


@notifications_bp.route("/")
@login_required
def index():
    logs = get_notification_log(current_user.tenant_id)
    return render_template("notifications.html", logs=logs)


@notifications_bp.route("/send-alert", methods=["POST"])
@login_required
def send_alert():
    """Retired: the old one-click low stock alert skipped the preview and duplicate checks. Nothing is sent."""
    return jsonify(ok=False, msg="This old alert button was replaced. Use Send Alert at the top of the page to "
                                 "preview and send an alert."), 410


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
