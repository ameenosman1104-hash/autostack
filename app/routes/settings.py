from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from ..tenant_db import get_all_settings, save_setting

settings_bp = Blueprint("settings", __name__)

ALL_KEYS = [
    "business_name",
    "notification_method",
    "email_smtp_host",
    "email_smtp_port",
    "email_sender",
    "email_password",
    "email_recipients",
    "whatsapp_number",
    "callmebot_api_key",
    "notification_message",
    "debt_reminder_template",
    "default_reminder_days",
    "reminders_enabled",
]


@settings_bp.route("/", methods=["GET", "POST"])
@login_required
def index():
    tid = current_user.tenant_id
    if request.method == "POST":
        from ..validation import reminder_interval
        try:
            reminder_interval(request.form.get("default_reminder_days", "28"))
        except ValueError:
            flash("Reminder interval must be between 1 and 365 days.", "danger")
            return redirect(url_for("settings.index"))
        from ..services import alert_templates
        templates = {}
        for kind in alert_templates.ORDER:             # check every alert message before saving anything
            field = alert_templates.setting_key(kind)
            if field not in request.form:
                continue
            try:
                text = alert_templates.validate(kind, request.form.get(field, ""))
            except ValueError as exc:
                flash(f"{exc} Nothing was saved.", "danger")
                return redirect(url_for("settings.index"))
            templates[field] = "" if text == alert_templates.TEMPLATES[kind]["default"] else text
        from ..services import auto_notifications
        try:
            automatic = auto_notifications.parse_form(tid, request.form)
        except auto_notifications.ScheduleError as exc:
            flash(f"{exc} Nothing was saved.", "danger")
            return redirect(url_for("settings.index"))
        # Handle password clear checkbox
        if request.form.get("clear_email_password") == "1":
            from ..tenant_db import delete_setting
            delete_setting(tid, "email_password")
            flash("Gmail App Password cleared.", "success")
        if request.form.get("clear_callmebot_api_key") == "1":
            from ..tenant_db import delete_setting
            delete_setting(tid, "callmebot_api_key")
            flash("CallMeBot API key cleared.", "success")

        for key in ALL_KEYS:
            if key not in request.form:
                continue
            value = request.form.get(key, "")
            if key == "email_password":
                value = value.strip()
                if not value or set(value) <= set("*•●"):
                    continue
                value = value.replace(" ", "")
            if key == "callmebot_api_key":      # secret: never shown again; blank keeps the saved key
                value = value.strip()
                if not value or set(value) <= set("*•●"):
                    continue
            save_setting(tid, key, value)
            # Log (without exposing password)
            if key == "email_password" and value:
                print(f"[SETTINGS] Saved {key} (length: {len(value)} chars)")
            elif key == "email_sender" and value:
                print(f"[SETTINGS] Saved {key}: {value}")
        for field, text in templates.items():
            save_setting(tid, field, text)
        # Switching automatic sending on needs a passed test with the details just saved; otherwise it stays off.
        if automatic:
            groups = [("alerts", [k for k in automatic if k.startswith("auto_alert_") and k.endswith("_enabled")]),
                      ("reminders", ["auto_reminders_enabled"])]
            for name, keys in groups:
                if not any(automatic[k] == "1" for k in keys):
                    continue
                try:
                    auto_notifications.check_activation(tid, {k: automatic[k] for k in keys})
                except auto_notifications.ScheduleError as exc:
                    for k in keys:
                        automatic[k] = "0"
                    flash(str(exc), "warning")
            for key, value in automatic.items():
                save_setting(tid, key, value)
        from ..tenant_db import get_all_debtors, calculate_next_reminder
        for debtor in get_all_debtors(tid):
            if debtor.get("reminder_mode", "default") == "default":
                try:
                    calculate_next_reminder(tid, debtor["id"])
                except (ValueError, TypeError):
                    # Invalid date_of_purchase (None or unparseable) should not crash settings save
                    flash("A debtor has an invalid purchase date; its reminder was not changed.", "warning")
        flash("Settings saved.", "success")
        return redirect(url_for("settings.index"))
    settings = get_all_settings(tid)
    from ..services import alert_templates
    from ..services.shop_alerts import test_channels
    templates = [{"kind": kind, "field": alert_templates.setting_key(kind), "label": info["label"],
                  "text": alert_templates.saved(tid, kind), "default": info["default"], "required": info["required"]}
                 for kind, info in alert_templates.TEMPLATES.items()]
    from ..services.auto_notifications import settings_view
    return render_template("settings.html", s=settings, alert_templates=templates,
                           placeholders=alert_templates.PLACEHOLDERS, test_channels=test_channels(tid),
                           auto=settings_view(tid))


@settings_bp.route("/test-message", methods=["POST"])
@login_required
def test_message():
    """Send a short test to the shop's own saved email addresses or WhatsApp number. Never to customers."""
    from ..services.shop_alerts import AlertError, send_test
    data = request.get_json(silent=True) or {}
    try:
        result = send_test(current_user.tenant_id, str(data.get("channel", "")))
    except AlertError as exc:
        return jsonify(ok=False, msg=str(exc)), 400
    return jsonify(ok=result["ok"], status=result["status"], msg=result["message"], recipients=result["recipients"])


@settings_bp.route("/test-email", methods=["POST"])
@login_required
def test_email():
    """Test email connection with provided credentials."""
    tid = current_user.tenant_id
    data = request.get_json(silent=True) or {}

    email_from_form = data.get("email", "").strip()
    password_from_form = data.get("password", "").strip()

    # Load saved settings
    settings = get_all_settings(tid)
    email_from_db = settings.get("email_sender", "").strip()
    password_from_db = settings.get("email_password", "").strip()

    # Use form values if provided, otherwise fall back to database
    email = email_from_form or email_from_db
    password = password_from_form or password_from_db

    # Diagnostic logging (NO PASSWORD LOGGING)
    print(f"[TEST-EMAIL] Form email: {email_from_form}, DB email: {email_from_db}, Using: {email}")
    print(f"[TEST-EMAIL] Form pass provided: {bool(password_from_form)}, DB pass exists: {bool(password_from_db)}, Using pass: {bool(password)}")

    if not email:
        print(f"[TEST-EMAIL] FAIL: No email configured")
        return jsonify(ok=False, msg="No sender email found. Save your email address in Settings > Email Settings.")
    if not password:
        print(f"[TEST-EMAIL] FAIL: No password configured")
        return jsonify(ok=False, msg="No Gmail App Password found. Save your App Password in Settings > Email Settings.")

    try:
        import smtplib
        import ssl
        smtp_host = settings.get("email_smtp_host", "smtp.gmail.com")
        smtp_port = int(settings.get("email_smtp_port", "587"))

        print(f"[TEST-EMAIL] Connecting to {smtp_host}:{smtp_port}")
        # Create secure SSL context that verifies certificates
        context = ssl.create_default_context()
        server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
        server.starttls(context=context)
        print(f"[TEST-EMAIL] Authenticating as {email}")
        server.login(email, password)
        server.quit()

        print(f"[TEST-EMAIL] SUCCESS")
        return jsonify(ok=True, msg="Email connection successful!")

    except smtplib.SMTPAuthenticationError as e:
        print(f"[TEST-EMAIL] Auth error: {e}")
        return jsonify(ok=False, msg="Authentication failed. Check your App Password (16 characters).")
    except smtplib.SMTPException as e:
        error_str = str(e)
        print(f"[TEST-EMAIL] SMTP error: {error_str}")
        if "Connection refused" in error_str:
            return jsonify(ok=False, msg="Cannot connect to Gmail. Check internet connection.")
        return jsonify(ok=False, msg=f"SMTP error: {error_str}")
    except Exception as e:
        print(f"[TEST-EMAIL] Exception: {e}")
        return jsonify(ok=False, msg=f"Error: {str(e)}")


@settings_bp.route("/send-reminders", methods=["POST"])
@login_required
def send_reminders():
    """Manually trigger reminder dispatch for this business."""
    tid = current_user.tenant_id

    try:
        from ..reminder_scheduler import check_and_send_reminders
        stats = check_and_send_reminders(tid)

        if isinstance(stats.get("skipped"), str):
            return jsonify(ok=False, msg=stats["skipped"])

        message = f"Sent {stats['sent']} reminder(s)"
        if stats["failed"] > 0:
            message += f", {stats['failed']} failed"
        if stats["errors"]:
            message += f"\nErrors: {'; '.join(stats['errors'][:3])}"

        return jsonify(ok=True, msg=message, stats=stats)

    except Exception as e:
        return jsonify(ok=False, msg=f"Error sending reminders: {str(e)}")
