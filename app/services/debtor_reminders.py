"""Individual payment reminders to one debtor, using that debtor's own contact details.

- Preview first: the exact message, who it goes to and how.
- Closed debts (paid, cancelled or fully written off) and debts with nothing owed get no reminder. The amount is what
  is still owed after payments and discounts.
- One reminder email per customer per shop day, shared by manual and automatic sending. Several due debts of the same
  customer record (same email address) go in one email, each with what is still owed. A send whose result is
  uncertain is not repeated unless the owner confirms they checked it did not arrive.
- A successful reminder moves each included debt's schedule on; failed or uncertain ones move nothing.
- Every attempt goes to the Notification Log. "Open in WhatsApp" only opens WhatsApp with the message ready; it is
  logged as opened, never as sent.
- Nothing here ever includes the shop's stock or financial reports.
"""
import hashlib
import json
from datetime import date

from app.services import delivery, reminder_schedule, shop_time
from app.services.debt_notifier import _build_message, _extract_email, build_combined_message, business_name
from app.tenant_db import get_conn, get_debtor, get_setting, log_notification, outstanding_balance, update_debtor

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


def group_key(debtor):
    """Debts are only ever combined for the same verified customer record; a debt without one stands alone, even when
    another debt has the same email address."""
    return f"customer:{int(debtor['customer_id'])}" if debtor.get("customer_id") else f"debt:{int(debtor['id'])}"


def _fingerprint(debtor, day):
    return f"reminder:{group_key(debtor)}:{day}"


def _legacy_fingerprint(did, day):
    """The previous release's per-debt fingerprint, still honoured so a reminder sent before the update is seen."""
    return f"debtor:{int(did)}:{day}"


def _today_status(tid, debts, channel, day):
    """'sent', 'uncertain' or None for today: this customer's reminder, or a reminder for any of these debts sent by
    the previous release earlier today. A send that stopped part-way ('sending', not finished) counts as uncertain."""
    prints = [_fingerprint(debts[0], day)] + [_legacy_fingerprint(d["id"], day) for d in debts]
    conn = get_conn(tid)
    try:
        rows = conn.execute(f"""SELECT status FROM alert_dispatch WHERE channel=? AND fingerprint IN
                                ({','.join('?' * len(prints))})""", [channel] + prints).fetchall()
    except Exception:
        rows = []
    finally:
        conn.close()
    found = {r["status"] for r in rows}
    if "sent" in found:
        return "sent"
    if found & {"uncertain", "sending"}:
        return "uncertain"
    return None


def _address(debtor):
    to = _extract_email(debtor.get("email") or "")
    return to.lower() if "@" in to else ""


def _scheduled_due(tid, debtor, today):
    """Open, not paused, scheduled (method is not 'none') and due on or before today."""
    if refusal(debtor):
        return False
    paused = debtor.get("reminders_paused_until")
    if paused and str(paused)[:10] >= today:
        return False
    if reminder_schedule.method_of(debtor) == "none":
        return False
    due = reminder_schedule.next_of(tid, debtor)
    return bool(due) and due <= today


def companions(tid, debtor, today, automatic=False):
    """The same customer's other debts that are due now and may go in the same email (same customer record and
    same email address). Each is checked on its own; nothing from another customer is ever included."""
    if not debtor.get("customer_id") or (debtor.get("notify_method") or "email") != "email" or not _address(debtor):
        return []
    from app.services.auto_notifications import reminder_problem
    conn = get_conn(tid)
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM debtors WHERE customer_id=? AND id<>? AND is_paid=0",
                                              (debtor["customer_id"], debtor["id"]))]
    finally:
        conn.close()
    chosen = []
    for other in rows:
        if _address(other) != _address(debtor) or (other.get("notify_method") or "email") != "email":
            continue
        if automatic:
            if reminder_problem(tid, other, date.fromisoformat(today)) is None:
                chosen.append(other)
        elif _scheduled_due(tid, other, today):
            chosen.append(other)
    return sorted(chosen, key=lambda d: (reminder_schedule.next_of(tid, d) or "", d["id"]))


def _subject(tid):
    business = business_name(tid)
    return f"Payment Reminder — {business}" if business else "Payment Reminder"


def _debt_rows(tid, debts):
    return [{"id": d["id"], "date": d["date_of_purchase"], "amount": f"R {outstanding_balance(d):,.2f}",
             "due": reminder_schedule.next_of(tid, d)} for d in debts]


def preview(tid, did, automatic=False):
    debtor = get_debtor(tid, did)
    if not debtor:
        raise NotFound("Debtor not found.")
    blocked = refusal(debtor)
    result = {"debtor_id": debtor["id"], "name": debtor["name"], "refusal": blocked,
              "amount": f"R {outstanding_balance(debtor):,.2f}", "subject": _subject(tid),
              "message": "", "channel": None, "channel_name": None, "recipient": "", "problem": None,
              "whatsapp_link": None, "today": None, "can_send": False, "token": "", "consent": None,
              "debts": [], "total": "", "schedule": reminder_schedule.describe(tid, debtor)}
    from app.services import consent
    email_address = _extract_email(debtor.get("email") or "")
    if "@" in email_address:
        result["consent"] = consent.describe(tid, debtor, email_address)
    if blocked:
        return result
    day = _shop_today(tid)
    channel, recipient, problem = _contact(tid, debtor)
    debts = [debtor] + (companions(tid, debtor, day, automatic) if channel == "email" else [])
    try:
        message = build_combined_message(tid, debts) if len(debts) > 1 else _build_message(tid, debtor)
    except (ValueError, KeyError, IndexError):
        result["problem"] = "The reminder template or the purchase date is not valid. Check Settings and the debt."
        return result
    today = _today_status(tid, debts, channel, day)
    result.update({"message": message, "channel": channel, "channel_name": CHANNEL_NAMES[channel],
                   "recipient": recipient, "problem": problem,
                   "whatsapp_link": delivery.whatsapp_link(debtor.get("phone"), message) if len(debts) == 1 else None,
                   "today": {"sent": "already_sent", "uncertain": "uncertain"}.get(today),
                   "can_send": problem is None, "debts": _debt_rows(tid, debts),
                   "total": f"R {sum(outstanding_balance(d) for d in debts):,.2f}"})
    ids = [d["id"] for d in debts]
    result["token"] = hashlib.sha256(json.dumps([message, channel, recipient, ids]).encode()).hexdigest()[:32]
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


def _begin_events(tid, debts, day, source):
    """Write down, before sending, that a reminder is going out. If the process stops mid-send these stay 'sending',
    which counts as not sure: never resent automatically."""
    conn = get_conn(tid)
    try:
        ids = []
        for d in debts:
            cur = conn.execute("""INSERT INTO reminder_events (debtor_id, day, kind, outcome, source, due_date,
                                  created_at_utc) VALUES (?,?, 'email', 'sending', ?, ?, ?)""",
                               (d["id"], day, source, reminder_schedule.next_of(tid, d), shop_time.utc_timestamp()))
            ids.append(cur.lastrowid)
        conn.commit()
        return ids
    finally:
        conn.close()


def _end_events(tid, ids, outcome, detail):
    conn = get_conn(tid)
    try:
        conn.executemany("UPDATE reminder_events SET outcome=?, detail=? WHERE id=?",
                         [(outcome, (detail or "")[:500], i) for i in ids])
        conn.commit()
    finally:
        conn.close()


def _send(tid, debts, p, source, confirm_resend=False):
    """Claim this customer's reminder for today (shared by manual and automatic sending), send once, record it, and
    move on the schedule of every included debt only when the email service accepted it."""
    from app.services.shop_alerts import _claim, _finish, log_attempt
    day = _shop_today(tid)
    earlier = _today_status(tid, debts, p["channel"], day)       # includes the previous release's records
    if earlier == "sent":
        skipped = {p["channel"]: {"status": "already_sent"}}
    elif earlier == "uncertain" and not confirm_resend:
        skipped = {p["channel"]: {"status": "already_uncertain"}}
    else:
        claimed, skipped = _claim(tid, _fingerprint(debts[0], day), "debtor_reminder", [p["channel"]], window=None,
                                  allow_after_uncertain=bool(confirm_resend))
    if p["channel"] in skipped:
        skip = skipped[p["channel"]]
        text = ("A reminder was already sent to this customer today, so it was not sent again."
                if skip["status"] == "already_sent" else
                "An earlier reminder today may have gone through, so it was not sent again. If you checked and the "
                "customer did not get it, tick the box to send it again." if skip["status"] == "already_uncertain"
                else skip["message"])
        return {"ok": False, "status": skip["status"], "msg": text, "debts": []}
    events = _begin_events(tid, debts, day, source)
    result = _deliver(tid, debts[0], p["channel"], p["recipient"], p["subject"], p["message"])
    _finish(tid, claimed[p["channel"]], result["status"], result["message"])
    _end_events(tid, events, result["status"], result["message"])
    log_attempt(tid, f"Payment reminder — {p['name']}", p["channel"], [p["recipient"]], p["subject"], result, source)
    if result["status"] == delivery.ACCEPTED:
        for d in debts:
            update_debtor(tid, d["id"], last_reminded=day)
            reminder_schedule.advance(tid, d["id"], day)
    message = result["message"]
    if result["status"] == delivery.ACCEPTED:
        message = message.rstrip(".") + ". Delivery is not confirmed by the provider."
    return {"ok": result["ok"], "status": result["status"], "msg": message, "debts": [d["id"] for d in debts]}


def send(tid, did, token=None, confirm_resend=False, source="manual"):
    """Send a reminder now, by hand. It includes this debt and the same customer's other debts that are due (shown in
    the preview). Returns a dict with ok, status and msg (plain words)."""
    p = preview(tid, did)
    if p["refusal"]:
        raise ReminderError(p["refusal"])
    if token and token != p["token"]:
        return {"ok": False, "status": "changed", "msg": "The reminder changed since the preview. Check it again.",
                "preview": p}
    if not p["can_send"]:
        raise ReminderError(p["problem"] or "This reminder cannot be sent.")
    debts = [get_debtor(tid, row["id"]) for row in p["debts"]]
    return _send(tid, debts, p, source, confirm_resend)


def send_automatic(tid, did):
    """The automatic reminder for this debt and the same customer's other eligible due debts. Consent, balance,
    pause, method, address and email setup are checked again here, immediately before sending."""
    from app.services.auto_notifications import reminder_problem
    debtor = get_debtor(tid, did)
    if not debtor:
        raise NotFound("Debtor not found.")
    problem = reminder_problem(tid, debtor, _shop_today_date(tid))
    if problem:
        raise ReminderError(problem)
    p = preview(tid, did, automatic=True)
    if p["refusal"] or not p["can_send"]:
        raise ReminderError(p["refusal"] or p["problem"] or "This reminder cannot be sent.")
    debts = [get_debtor(tid, row["id"]) for row in p["debts"]]
    return _send(tid, debts, p, "automatic")


def mark_reminded(tid, did, by=""):
    """The owner dealt with a due reminder without AutoStack sending anything.

    - Remind me only (or automatic email not possible for this debt): recorded and the schedule moves on from today.
    - Both, with the automatic email still able to go: recorded as seen only. The schedule does not move, so the
      customer email is not silently skipped; it moves on when the email succeeds."""
    debtor = get_debtor(tid, did)
    if not debtor:
        raise NotFound("Debtor not found.")
    blocked = refusal(debtor)
    if blocked:
        raise ReminderError(blocked)
    day = _shop_today(tid)
    due = reminder_schedule.next_of(tid, debtor)
    if not due or due > day:
        raise ReminderError("This reminder is not due yet.")
    method = reminder_schedule.method_of(debtor)
    email_still_due = automatic_status(tid, debtor, date.fromisoformat(day))["ready"]
    if method == "both" and email_still_due:
        reminder_schedule.record(tid, did, "acknowledged", source="manual", due=due, by=by, day=day)
        return {"ok": True, "advanced": False,
                "msg": "Noted. The automatic customer email is still due and will go at the next sending time."}
    reminder_schedule.record(tid, did, "marked", source="manual", due=due, by=by, day=day,
                             detail="Marked as reminded; nothing was sent by AutoStack.")
    nxt = reminder_schedule.advance(tid, did, day)
    return {"ok": True, "advanced": True, "next": nxt,
            "msg": "Marked as reminded. " + (f"Next reminder: {date.fromisoformat(nxt).strftime('%d %b %Y')}."
                                             if nxt else "No further reminders are scheduled.")}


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


def automatic_status(tid, debtor, today=None):
    """Plain words on whether this debt's reminder will be emailed automatically, and if not, why."""
    from app.services.auto_notifications import reminder_problem, reminder_requirement, reminder_schedule as auto_cfg
    method = reminder_schedule.method_of(debtor)
    if method not in reminder_schedule.AUTOMATIC:
        return {"ready": False, "text": "Not emailed automatically (" + reminder_schedule.METHODS[method] + ")."}
    today = today or _shop_today_date(tid)
    cfg = auto_cfg(tid)
    if not cfg["enabled"]:
        return {"ready": False, "text": "Automatic customer emails are switched off in Settings."}
    problem = reminder_requirement(tid)
    if problem:
        return {"ready": False, "text": problem}
    problem = reminder_problem(tid, debtor, today)
    if problem and "has not arrived" not in problem:
        return {"ready": False, "text": problem}
    return {"ready": True, "text": f"Emailed automatically at {cfg['time']} on the next sending day "
                                   "(Monday to Saturday) on or after the reminder date."}


def due_for_owner(tid, today=None):
    """Reminders the owner should see today: Remind me only and Both debts that are due (Both until seen), and
    automatic ones that cannot be emailed, with the reason."""
    from app.tenant_db import get_all_debtors
    today = today or _shop_today(tid)
    rows = []
    for debtor in get_all_debtors(tid, show_paid=False):
        if not _scheduled_due(tid, debtor, today):
            continue
        method = reminder_schedule.method_of(debtor)
        due = reminder_schedule.next_of(tid, debtor)
        auto = automatic_status(tid, debtor, date.fromisoformat(today))
        if method == "auto" and auto["ready"]:
            continue
        if method == "both" and auto["ready"] and reminder_schedule.acknowledged(tid, debtor, due):
            continue
        rows.append({"id": debtor["id"], "name": debtor["name"], "due": due,
                     "due_text": date.fromisoformat(due).strftime("%d %b %Y"),
                     "overdue_days": (date.fromisoformat(today) - date.fromisoformat(due)).days,
                     "balance": f"R {outstanding_balance(debtor):,.2f}", "method": method,
                     "method_label": reminder_schedule.METHODS[method], "automatic": auto})
    return sorted(rows, key=lambda r: (r["due"], r["id"]))
