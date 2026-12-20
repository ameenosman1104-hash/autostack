import re, smtplib
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from ..tenant_db import get_setting, outstanding_balance

DEFAULT_TEMPLATE = (
    "Hi {name},\n\n"
    "This is a friendly reminder that you have an outstanding balance of {amount} with {business}.\n\n"
    "Purchase date: {date}\n"
    "Amount due:    {amount}\n"
    "{products_line}"
    "\nPlease arrange payment at your earliest convenience.\n\n"
    "Thank you,\n{business}"
)


COMBINED_TEMPLATE = (
    "Hi {name},\n\n"
    "This is a friendly reminder that you have outstanding balances with {business}:\n\n"
    "{debts_list}\n"
    "Total due:     {amount}\n"
    "\nPlease arrange payment at your earliest convenience.\n\n"
    "Thank you,\n{business}"
)


def business_name(tid):
    """The saved business name, or "" when none is set. Never a made-up name."""
    return (get_setting(tid, "business_name", "") or "").strip()


def _fill(template, business, **values):
    """Format a reminder. Without a business name the wording drops it instead of leaving "with ." behind."""
    if not business:
        template = (template.replace(" with {business}:", ":").replace(" with {business}.", ".")
                    .replace(" with {business}", "").replace("Thank you,\n{business}", "Thank you")
                    .replace("{business}", ""))
    return template.format(business=business, **values)


def _build_message(tid, debtor):
    date_str  = datetime.strptime(debtor["date_of_purchase"], "%Y-%m-%d").strftime("%d %b %Y")
    amount    = f"R {outstanding_balance(debtor):,.2f}"
    products  = (debtor.get("products_owed") or "").strip()
    notes     = (debtor.get("notes") or "").strip()
    products_line = f"Products:      {products}\n" if products else ""

    template = get_setting(tid, "debt_reminder_template", "").strip() or DEFAULT_TEMPLATE
    template = template.replace("{Products Owed}", "{products_line}")
    template = template.replace("{products owed}", "{products_line}")

    return _fill(template, business_name(tid),
                 name=debtor["name"], amount=amount, date=date_str,
                 products=products or notes or "",
                 products_line=products_line, notes=notes, debts_list="")


def build_combined_message(tid, debts):
    """One reminder for several of the same customer's debts: each debt with what is still owed, and the total."""
    if len(debts) == 1:
        return _build_message(tid, debts[0])
    rows = []
    for d in debts:
        when = datetime.strptime(d["date_of_purchase"], "%Y-%m-%d").strftime("%d %b %Y")
        what = (d.get("products_owed") or "").strip()
        rows.append(f"  - Purchase {when}: R {outstanding_balance(d):,.2f}" + (f" ({what})" if what else ""))
    debts_list = "\n".join(rows) + "\n"
    total = f"R {sum(outstanding_balance(d) for d in debts):,.2f}"
    custom = get_setting(tid, "debt_reminder_template", "").strip()
    if custom:
        template = custom.replace("{Products Owed}", "{products_line}").replace("{products owed}", "{products_line}")
        first = min(d["date_of_purchase"] for d in debts)
        return _fill(template, business_name(tid), name=debts[0]["name"], amount=total,
                     date=datetime.strptime(first, "%Y-%m-%d").strftime("%d %b %Y"), products="",
                     products_line="Debts:\n" + debts_list, notes="", debts_list=debts_list)
    return _fill(COMBINED_TEMPLATE, business_name(tid), name=debts[0]["name"], amount=total,
                 debts_list=debts_list)


def send_reminder(tid, debtor):
    if outstanding_balance(debtor) <= 0:
        return False, "No outstanding balance; reminder not sent."
    try:
        message = _build_message(tid, debtor)
    except (ValueError, KeyError):
        return False, "Invalid reminder template or purchase date. Check Settings."
    method  = debtor.get("notify_method", "email")
    if method == "email":
        return _via_email(tid, debtor, message)
    elif method == "sms":
        return _via_sms(tid, debtor, message)
    elif method == "whatsapp":                 # not sent automatically; the owner sends it from WhatsApp by hand
        return False, ("This customer prefers WhatsApp. AutoStack does not send WhatsApp reminders automatically "
                       "yet: use Open in WhatsApp to send it yourself.")
    return False, f"Unknown method: {method}"


def _extract_email(raw):
    m = re.search(r'[\w.+\-]+@[\w.\-]+\.[a-zA-Z]{2,}', raw)
    return m.group(0) if m else raw.strip()


def _via_email(tid, debtor, message):
    """Email the debtor through the shared sender: the connected Gmail account, otherwise the SMTP settings."""
    from .delivery import send_email
    to_email = _extract_email(debtor.get("email", "") or "")
    if "@" not in to_email:
        return False, f"No email address for {debtor['name']}."
    business = get_setting(tid, "business_name", "Inventory Tracker")
    result = send_email(tid, [to_email], f"Payment Reminder — {business}", message)
    return result["ok"], result["message"]


# The shared SMTP sender (verified TLS), kept under its old name.
from .delivery import smtp_send as _via_smtp  # noqa: E402


def _via_sms(tid, debtor, message):
    try:
        from twilio.rest import Client
        sid     = get_setting(tid, "twilio_account_sid", "")
        token   = get_setting(tid, "twilio_auth_token", "")
        from_no = get_setting(tid, "twilio_sms_number", "")
        phone   = debtor.get("phone", "").strip()
        if not sid or not token or not from_no:
            return False, "Twilio not configured."
        client = Client(sid, token)
        result = client.messages.create(body=message, from_=from_no, to=phone)
        return True, f"SMS sent (SID: {result.sid})"
    except Exception as e:
        return False, str(e)
