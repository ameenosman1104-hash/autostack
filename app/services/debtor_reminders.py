"""Individual payment reminders to one debtor, using that debtor's own contact details.

- Preview first: the exact message, who it goes to and how.
- Closed debts (paid, cancelled or fully written off) and debts with nothing owed get no reminder. The amount is what
  is still owed after payments and discounts.
- One reminder per debtor per channel per shop day. A send whose result is uncertain is not repeated unless the owner
  confirms they checked it did not arrive.
- Every attempt goes to the Notification Log. "Open in WhatsApp" only opens WhatsApp with the message ready; it is
  logged as opened, never as sent.
- Nothing here ever includes the shop's stock or financial reports.
"""
import hashlib
import json

from app.services import delivery, shop_time
from app.services.debt_notifier import _build_message, _extract_email
from app.tenant_db import (calculate_next_reminder, get_conn, get_debtor, get_setting, log_notification,
                           outstanding_balance, update_debtor)

CHANNEL_NAMES = {"email": "Email", "whatsapp": "WhatsApp (send it yourself)", "sms": "SMS"}
WHATSAPP_BY_HAND = ("This customer prefers WhatsApp. AutoStack does not send WhatsApp reminders automatically yet: "
                    "use Open in WhatsApp to send it yourself.")
CLOSED_STATUSES = {"CANCELLED", "WRITTEN_OFF"}
CANCELLED_MESSAGE = "This debt was cancelled, so no reminder is sent."
CLOSED_MESSAGE = "This debt is paid or written off, so no reminder is sent."
NOTHING_OWED = "Nothing is owed on this debt, so no reminder is sent."


class ReminderError(ValueError):
    pass


class NotFound(LookupError):
    pass


def _shop_today(tid):
    conn = get_conn(tid)
    try:
        return shop_time.today_business_date(conn)
    finally:
        conn.close()


def _shop_today_date(tid):
    from datetime import date
    return date.fromisoformat(_shop_today(tid))


def refusal(debtor):
    """Why this debt must not get a reminder, or None."""
    status = str(debtor.get("status") or "").upper()
    if status == "CANCELLED":
        return CANCELLED_MESSAGE
    if debtor.get("is_paid") or status in CLOSED_STATUSES:
        return CLOSED_MESSAGE
    if outstanding_balance(debtor) <= 0:
        return NOTHING_OWED
    return None


def _contact(tid, debtor):
    """(channel, recipient, problem) for this debtor's chosen contact method."""
    method = debtor.get("notify_method") or "email"
    if method == "whatsapp":                           # the preference is kept for the official WhatsApp service
        phone = (debtor.get("phone") or "").strip()
        problem = WHATSAPP_BY_HAND if phone else f"No phone number is saved for {debtor['name']}."
        return "whatsapp", phone, problem
    if method == "sms":
        phone = (debtor.get("phone") or "").strip()
        ready = all(get_setting(tid, k, "") for k in ("twilio_account_sid", "twilio_auth_token", "twilio_sms_number"))
        problem = (f"No phone number is saved for {debtor['name']}." if not phone else
                   None if ready else "SMS sending is not set up.")
        return "sms", phone, problem
    to = _extract_email(debtor.get("email") or "")
    to = to if "@" in to else ""
    problem = (f"No email address is saved for {debtor['name']}." if not to else delivery.email_sender_problem(tid))
    return "email", to, problem


def _fingerprint(did, day):
    return f"debtor:{int(did)}:{day}"


def _today_status(tid, did, channel, day):
    conn = get_conn(tid)
    try:
        row = conn.execute("""SELECT status, updated_at FROM alert_dispatch WHERE fingerprint=? AND channel=?
                              ORDER BY id DESC LIMIT 1""", (_fingerprint(did, day), channel)).fetchone()
    except Exception:
        row = None
    finally:
        conn.close()
    return row["status"] if row else None


def preview(tid, did):
    debtor = get_debtor(tid, did)
    if not debtor:
        raise NotFound("Debtor not found.")
    blocked = refusal(debtor)
    business = get_setting(tid, "business_name", "Inventory Tracker") or "Inventory Tracker"
    result = {"debtor_id": debtor["id"], "name": debtor["name"], "refusal": blocked,
              "amount": f"R {outstanding_balance(debtor):,.2f}", "subject": f"Payment Reminder — {business}",
              "message": "", "channel": None, "channel_name": None, "recipient": "", "problem": None,
              "whatsapp_link": None, "today": None, "can_send": False, "token": "", "consent": None}
    from app.services import consent
    email_address = _extract_email(debtor.get("email") or "")
    if "@" in email_address:
        result["consent"] = consent.describe(tid, debtor, email_address)
    if blocked:
        return result
    try:
        message = _build_message(tid, debtor)
    except (ValueError, KeyError, IndexError):
        result["problem"] = "The reminder template or the purchase date is not valid. Check Settings and the debt."
        return result
    channel, recipient, problem = _contact(tid, debtor)
    day = _shop_today(tid)
    today = _today_status(tid, debtor["id"], channel, day)
    result.update({"message": message, "channel": channel, "channel_name": CHANNEL_NAMES[channel],
                   "recipient": recipient, "problem": problem,
                   "whatsapp_link": delivery.whatsapp_link(debtor.get("phone"), message),
                   "today": {"sent": "already_sent", "uncertain": "uncertain"}.get(today),
                   "can_send": problem is None})
    result["token"] = hashlib.sha256(json.dumps([message, channel, recipient]).encode()).hexdigest()[:32]
    return result


def _deliver(tid, debtor, channel, recipient, subject, message):
    from app.services import debt_notifier
    try:
        if channel == "email":
            return delivery.send_email(tid, [recipient], subject, message)
        if channel == "sms":
            ok, msg = debt_notifier._via_sms(tid, debtor, message)
            return delivery.outcome(delivery.ACCEPTED if ok else delivery.FAILED, msg, "sms")
        return delivery.outcome(delivery.FAILED, WHATSAPP_BY_HAND)      # never sent automatically
    except Exception as exc:
        return delivery.outcome(delivery.FAILED, f"{type(exc).__name__}: could not send.")


def send(tid, did, token=None, confirm_resend=False, source="manual", automatic=False, repeat_days=14):
    """Send the reminder once. Returns a dict with ok, status and msg (plain words). automatic=True also requires
    consent, an email preference, no pause and a due reminder date, all checked again right here before sending."""
    from app.services.shop_alerts import _claim, _finish, log_attempt
    p = preview(tid, did)
    if p["refusal"]:
        raise ReminderError(p["refusal"])
    if automatic:
        from app.services.auto_notifications import reminder_problem
        problem = reminder_problem(tid, get_debtor(tid, did), _shop_today_date(tid), repeat_days)
        if problem:
            raise ReminderError(problem)
    if token and token != p["token"]:
        return {"ok": False, "status": "changed", "msg": "The reminder changed since the preview. Check it again.",
                "preview": p}
    if not p["can_send"]:
        raise ReminderError(p["problem"] or "This reminder cannot be sent.")
    debtor = get_debtor(tid, did)
    day = _shop_today(tid)
    claimed, skipped = _claim(tid, _fingerprint(did, day), "debtor_reminder", [p["channel"]], window=None,
                              allow_after_uncertain=bool(confirm_resend))
    if p["channel"] in skipped:
        skip = skipped[p["channel"]]
        text = ("A reminder was already sent to this customer today, so it was not sent again."
                if skip["status"] == "already_sent" else
                "An earlier reminder today may have gone through, so it was not sent again. If you checked and the "
                "customer did not get it, tick the box to send it again." if skip["status"] == "already_uncertain"
                else skip["message"])
        return {"ok": False, "status": skip["status"], "msg": text}
    result = _deliver(tid, debtor, p["channel"], p["recipient"], p["subject"], p["message"])
    _finish(tid, claimed[p["channel"]], result["status"], result["message"])
    log_attempt(tid, f"Payment reminder — {p['name']}", p["channel"], [p["recipient"]], p["subject"], result, source)
    if result["status"] == delivery.ACCEPTED:
        update_debtor(tid, did, last_reminded=day)
        try:
            calculate_next_reminder(tid, did)
        except (ValueError, TypeError):
            pass
    message = result["message"]
    if result["status"] == delivery.ACCEPTED:
        message = message.rstrip(".") + ". Delivery is not confirmed by the provider."
    return {"ok": result["ok"], "status": result["status"], "msg": message}


def opened_in_whatsapp(tid, did):
    """Log that the owner opened WhatsApp with the reminder ready. This is not proof that it was sent."""
    p = preview(tid, did)
    if p["refusal"]:
        raise ReminderError(p["refusal"])
    if not p["whatsapp_link"]:
        raise ReminderError("No valid phone number is saved for this customer.")
    phone = delivery.whatsapp_link_number(get_debtor(tid, did).get("phone"))
    log_notification(tid, f"Payment reminder — {p['name']}", "+" + phone, p["message"],
                     "OPENED: WhatsApp opened; not confirmed sent", channel="whatsapp_link", source="manual",
                     outcome="opened", detail="WhatsApp was opened with the message ready. AutoStack cannot see "
                                              "whether you pressed send.", provider="WhatsApp (sent by you)")
    return {"ok": True, "msg": "WhatsApp opened. AutoStack cannot see whether you sent it, so it is logged as "
                               "opened, not sent."}
