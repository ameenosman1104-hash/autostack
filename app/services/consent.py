"""Customer consent for automatic reminders.

- Opt-in only: nobody has consent until the shop records that the customer agreed. Existing customers start with none.
- Consent belongs to the customer (or to the debt when it is not linked to a customer), for one channel (email for
  now) and one address. If the customer's email address changes, the old consent no longer counts.
- Every change is kept as a new row with when and by whom it was recorded, so the history stays. Withdrawing is a
  new row too, and takes effect at once.
"""
from datetime import datetime, timezone

from app.services import shop_time
from app.tenant_db import get_conn

CHANNELS = ("email",)


class ConsentError(ValueError):
    pass


def subject_for(debtor):
    """Consent is held on the linked customer when there is one, otherwise on the debt itself."""
    if debtor.get("customer_id"):
        return "customer", int(debtor["customer_id"])
    return "debtor", int(debtor["id"])


def _clean(address):
    return (address or "").strip().lower()


def current(tid, debtor, channel="email", conn=None):
    """The latest consent row for this debtor's customer and channel, or None."""
    subject_type, subject_id = subject_for(debtor)
    own = conn is None
    conn = conn or get_conn(tid)
    try:
        row = conn.execute("""SELECT * FROM contact_consent WHERE subject_type=? AND subject_id=? AND channel=?
                              ORDER BY id DESC LIMIT 1""", (subject_type, subject_id, channel)).fetchone()
        return dict(row) if row else None
    finally:
        if own:
            conn.close()


def has_consent(tid, debtor, channel, address, conn=None):
    """True only when the latest answer is 'given' for this exact address."""
    row = current(tid, debtor, channel, conn)
    return bool(row and row["status"] == "given" and _clean(row["address"]) == _clean(address) and _clean(address))


def record(tid, debtor, channel, status, address, recorded_by):
    if channel not in CHANNELS:
        raise ConsentError("Only email reminders can be agreed to for now.")
    if status not in ("given", "withdrawn"):
        raise ConsentError("Choose whether the customer agreed or withdrew.")
    address = _clean(address)
    if status == "given" and "@" not in address:
        raise ConsentError("Save the customer's email address first.")
    subject_type, subject_id = subject_for(debtor)
    conn = get_conn(tid)
    try:
        conn.execute("""INSERT INTO contact_consent (subject_type, subject_id, channel, status, address,
                        recorded_at_utc, recorded_by) VALUES (?,?,?,?,?,?,?)""",
                     (subject_type, subject_id, channel, status, address, shop_time.utc_timestamp(),
                      str(recorded_by or "")[:100]))
        conn.commit()
    finally:
        conn.close()
    return current(tid, debtor, channel)


def describe(tid, debtor, address):
    """Plain words for the reminder window."""
    row = current(tid, debtor, "email")
    if not row:
        return {"status": "none", "text": "Not agreed. Automatic email reminders are not sent to this customer."}
    recorded = datetime.strptime(row["recorded_at_utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    when = recorded.astimezone(shop_time.zone()).strftime("%d %b %Y")
    if row["status"] == "withdrawn":
        return {"status": "withdrawn", "text": f"Withdrawn on {when}. Automatic email reminders are not sent."}
    if _clean(row["address"]) != _clean(address):
        return {"status": "old_address",
                "text": f"Agreed on {when} for {row['address']}, but the email address has changed since. "
                        "Ask the customer again."}
    return {"status": "given", "text": f"Agreed on {when} for {row['address']}."}
