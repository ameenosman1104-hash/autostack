"""Alerts the shop sends to itself from the Send Alert menu: build exactly the selected alert, preview it with its
real recipients and delivery method, and send it once.

- Only the selected alert's content is included ("All applicable alerts" includes every alert that has something
  to report).
- Recipients are only the business addresses in Settings (alert email recipients and the shop's WhatsApp number),
  never a customer or debtor. A configured address that belongs to a customer or debtor is refused for debtor,
  sales and purchase reports.
- Each channel (email, WhatsApp) is claimed in a locked ledger before sending, so a double click or two requests at
  once send only once. The same alert is not sent again through a channel that already succeeded within
  DUPLICATE_WINDOW; a channel that failed can be retried.
"""
import hashlib
import json
import re
import time
from datetime import date, datetime, timedelta

from app.tenant_db import (get_all_debtors, get_conn, get_low_stock_products, get_setting, log_notification,
                           next_reminder, outstanding_balance)

TYPES = {
    "low_stock": "Low stock alert",
    "out_of_stock": "Out of stock alert",
    "debtors": "Outstanding debtors report",
    "overdue": "Overdue payments alert",
    "purchase_order": "Suggested purchase order",
    "daily_sales": "Daily sales summary",
    "all": "All applicable alerts",
}
FINANCIAL = {"debtors", "overdue", "purchase_order", "daily_sales", "all"}
STOCK = {"low_stock", "out_of_stock", "purchase_order"}
SERVICE_CATEGORIES = {"service", "services"}   # products filed under a service category hold no stock
DUPLICATE_WINDOW = timedelta(minutes=15)
STALE_SENDING = timedelta(minutes=3)
MAX_LINES = 40
CHANNEL_NAMES = {"email": "Email", "whatsapp": "WhatsApp"}


class AlertError(ValueError):
    pass


def _money(value):
    return f"R {float(value or 0):,.2f}"


def _stock_items(tid):
    """Low and out-of-stock products, without non-stock services."""
    return [p for p in get_low_stock_products(tid)
            if str(p.get("category") or "").strip().lower() not in SERVICE_CATEGORIES]


def _capped(lines):
    return lines if len(lines) <= MAX_LINES else lines[:MAX_LINES] + [f"  … and {len(lines) - MAX_LINES} more"]


def _qty(value):
    value = float(value or 0)
    return f"{value:g}"


def _low(tid, items):
    rows = [p for p in items if p["current_stock"] > 0]
    return ("LOW STOCK", [f"  ! {p['name']} [{p['code']}] - Stock: {_qty(p['current_stock'])}, "
                          f"Min: {_qty(p['reorder_level'])}" for p in rows]) if rows else None, rows


def _out(tid, items):
    rows = [p for p in items if p["current_stock"] <= 0]
    return ("OUT OF STOCK", [f"  x {p['name']} [{p['code']}] - Stock: {_qty(p['current_stock'])}"
                             for p in rows]) if rows else None, rows


def _purchase_order(tid, items):
    """The Purchase Orders screen's suggested quantities and estimates."""
    if not items:
        return None, []
    lines, total = [], 0.0
    for p in items:
        qty = max(1.0, p["reorder_level"] * 2 - p["current_stock"])
        est = qty * float(p.get("previous_cost_price") or 0)
        total += est
        supplier = f" ({p['supplier']})" if p.get("supplier") else ""
        lines.append(f"  - {p['name']} [{p['code']}]{supplier} - Order {_qty(qty)}, est. {_money(est)}")
    return ("SUGGESTED PURCHASE ORDER", _capped(lines) + [f"  Estimated total: {_money(total)}"]), items


def _debtors(tid):
    rows = sorted(((d, outstanding_balance(d)) for d in get_all_debtors(tid, show_paid=False)),
                  key=lambda pair: -pair[1])
    rows = [(d, owed) for d, owed in rows if owed > 0]
    if not rows:
        return None
    lines = [f"  {len(rows)} debtor(s) owe {_money(sum(owed for _, owed in rows))}"]
    lines += _capped([f"  - {d['name']} - {_money(owed)} (since {d.get('date_of_purchase') or 'unknown'})"
                      for d, owed in rows])
    return "OUTSTANDING DEBTORS", lines


def _overdue(tid):
    rows = []
    for d in get_all_debtors(tid, show_paid=False):
        owed = outstanding_balance(d)
        if owed > 0:
            due, status = next_reminder(d, tid)
            if status == "overdue":
                rows.append((d, owed, due))
    if not rows:
        return None
    rows.sort(key=lambda r: -r[1])
    lines = [f"  {len(rows)} overdue payment(s) totalling {_money(sum(r[1] for r in rows))}"]
    lines += _capped([f"  - {d['name']} - {_money(owed)} (payment reminder was due {due})" for d, owed, due in rows])
    return "OVERDUE PAYMENTS", lines


def _daily_sales(tid, include_empty):
    today = date.today().isoformat()
    conn = get_conn(tid)
    try:
        count, total = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(total),0) FROM invoices WHERE DATE(sale_date)=? AND status='completed'",
            (today,)).fetchone()
        methods = conn.execute(
            """SELECT COALESCE(NULLIF(payment_method,''),'Other') AS method, COUNT(*), COALESCE(SUM(total),0)
               FROM invoices WHERE DATE(sale_date)=? AND status='completed' GROUP BY 1 ORDER BY 3 DESC""",
            (today,)).fetchall()
    finally:
        conn.close()
    if not count and not include_empty:
        return None
    lines = [f"  Date: {date.today().strftime('%d %b %Y')}",
             f"  Completed sales: {count}", f"  Total: {_money(total)}"]
    lines += [f"  - {m[0]}: {m[1]} sale(s), {_money(m[2])}" for m in methods]
    if not count:
        lines.append("  No completed sales yet today.")
    return "DAILY SALES SUMMARY", lines


def compose(tid, kind):
    """The alert's content for this shop: sections, text, and the stock items for the PDF."""
    if kind not in TYPES:
        raise AlertError("Choose an alert to send.")
    items = _stock_items(tid)
    sections, pdf_items = [], []

    def add(section, rows=()):
        if section:
            sections.append(section)
            for row in rows:
                if row not in pdf_items:
                    pdf_items.append(row)

    if kind in ("low_stock", "all"):
        add(*_low(tid, items))
    if kind in ("out_of_stock", "all"):
        add(*_out(tid, items))
    if kind in ("purchase_order", "all"):
        add(*_purchase_order(tid, items))
    if kind in ("debtors", "all"):
        add(_debtors(tid))
    if kind in ("overdue", "all"):
        add(_overdue(tid))
    if kind in ("daily_sales", "all"):
        add(_daily_sales(tid, include_empty=kind == "daily_sales"))

    business = get_setting(tid, "business_name", "") or "Your Business"
    label = TYPES[kind]
    body = []
    for title, lines in sections:
        body += [f"{title}:"] + (_capped(lines) if title != "SUGGESTED PURCHASE ORDER" else lines) + [""]
    if pdf_items and kind in STOCK | {"all"}:
        body.append("Please generate a Purchase Order in AutoStack.")
    text = "\n".join([f"{label.upper()} - {business}", f"Generated: {time.strftime('%d %b %Y, %I:%M %p')}", ""]
                     + body).rstrip()
    empty_reason = {
        "low_stock": "No products are low on stock. Nothing to send.",
        "out_of_stock": "No products are out of stock. Nothing to send.",
        "debtors": "No debtors have an outstanding balance. Nothing to send.",
        "overdue": "No payments are overdue. Nothing to send.",
        "purchase_order": "No products need reordering. Nothing to send.",
        "all": "Stock, debtors and today's sales have nothing to report. Nothing to send.",
    }.get(kind)
    return {"kind": kind, "label": label, "subject": f"{label} — {business}", "text": text,
            "sections": [title for title, _ in sections], "pdf_items": pdf_items if kind in STOCK | {"all"} else [],
            "empty": not sections, "empty_reason": empty_reason if not sections else None}


def _digits(value):
    digits = re.sub(r"\D", "", value or "")
    return digits[-9:] if len(digits) >= 9 else None


def _customer_contacts(tid):
    """Email addresses and phone numbers of this shop's customers and debtors."""
    emails, phones = set(), set()
    conn = get_conn(tid)
    try:
        for table in ("customers", "debtors"):
            try:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            except Exception:
                continue
            for row in rows:
                row = dict(row)
                for key in ("email", "email_address"):
                    for found in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", str(row.get(key) or "")):
                        emails.add(found.lower())
                for key in ("phone", "mobile", "cell", "whatsapp", "phone_number"):
                    if _digits(str(row.get(key) or "")):
                        phones.add(_digits(str(row.get(key))))
    finally:
        conn.close()
    return emails, phones


def channels(tid, kind):
    """Where this alert would go: each channel with its real recipients, or why it cannot be used."""
    from app.services.notifier import email_problem, email_recipients, whatsapp_phone, whatsapp_problem
    method = get_setting(tid, "notification_method", "email") or "email"
    wanted = {"email": ["email"], "callmebot": ["whatsapp"], "both": ["email", "whatsapp"]}.get(method, ["email"])
    emails, phones = _customer_contacts(tid) if kind in FINANCIAL else (set(), set())
    out = []
    for channel in wanted:
        if channel == "email":
            recipients = email_recipients(tid)
            problem = email_problem(tid)
            blocked = [r for r in recipients if r.lower() in emails]
        else:
            phone = whatsapp_phone(tid)
            recipients = ["+" + phone] if phone else []
            problem = whatsapp_problem(tid)
            blocked = [r for r in recipients if _digits(r) in phones]
        allowed = [r for r in recipients if r not in blocked]
        note = None
        if blocked:
            note = (f"{', '.join(blocked)} belongs to a customer or debtor. Debtor, sales and purchase reports only go "
                    "to the business's own alert recipients, so " + ("it will be skipped." if allowed else
                                                                      "this alert cannot be sent this way."))
        ready = problem is None and bool(allowed)
        out.append({"channel": channel, "name": CHANNEL_NAMES[channel], "recipients": allowed, "blocked": blocked,
                    "ready": ready, "problem": problem or (note if not allowed else None),
                    "warning": note if allowed else None})
    return method, out


def _fingerprint(kind, content, chans):
    body = content["text"].split("\n", 2)
    stable = body[0] + "\n" + (body[2] if len(body) > 2 else "")    # without the "Generated:" time
    blob = json.dumps({"kind": kind, "text": stable,
                       "to": [(c["channel"], c["recipients"]) for c in chans if c["ready"]]}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


def preview(tid, kind):
    content = compose(tid, kind)
    method, chans = channels(tid, kind)
    attachment = None
    if content["pdf_items"] and any(c["channel"] == "email" and c["ready"] for c in chans):
        attachment = f"PDF list of {len(content['pdf_items'])} stock item(s), attached to the email"
    return {"type": kind, "label": content["label"], "subject": content["subject"], "message": content["text"],
            "empty": content["empty"], "empty_reason": content["empty_reason"], "method": method,
            "channels": chans, "attachment": attachment,
            "can_send": not content["empty"] and any(c["ready"] for c in chans),
            "token": _fingerprint(kind, content, chans)}


def _ledger(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS alert_dispatch (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fingerprint TEXT NOT NULL,
        alert_type TEXT NOT NULL,
        channel TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_dispatch_lookup ON alert_dispatch(fingerprint, channel)")


def _now():
    return datetime.now()


def _claim(tid, fingerprint, kind, wanted):
    """Atomically claim each channel that may send now. Returns ({channel: row id}, {channel: skip result})."""
    conn = get_conn(tid)
    claimed, skipped = {}, {}
    try:
        _ledger(conn)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        now = _now()
        for channel in wanted:
            row = conn.execute("""SELECT * FROM alert_dispatch WHERE fingerprint=? AND channel=?
                                  ORDER BY id DESC LIMIT 1""", (fingerprint, channel)).fetchone()
            if row:
                updated = datetime.fromisoformat(row["updated_at"])
                if row["status"] == "sent" and now - updated < DUPLICATE_WINDOW:
                    skipped[channel] = {"status": "already_sent",
                                        "message": f"Already sent at {updated.strftime('%H:%M')}; not sent again."}
                    continue
                if row["status"] == "sending" and now - updated < STALE_SENDING:
                    skipped[channel] = {"status": "in_progress", "message": "Already being sent; not sent again."}
                    continue
            claimed[channel] = conn.execute(
                """INSERT INTO alert_dispatch (fingerprint, alert_type, channel, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?)""", (fingerprint, kind, channel, "sending", now.isoformat(), now.isoformat())
            ).lastrowid
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return claimed, skipped


def _finish(tid, row_id, ok, detail):
    conn = get_conn(tid)
    try:
        conn.execute("UPDATE alert_dispatch SET status=?, detail=?, updated_at=? WHERE id=?",
                     ("sent" if ok else "failed", detail[:500], _now().isoformat(), row_id))
        conn.commit()
    finally:
        conn.close()


def send(tid, kind, token):
    """Send the previewed alert. Refuses when the alert changed since the preview, so what was shown is what goes."""
    from app.services.notifier import _build_pdf, send_email, send_whatsapp
    current = preview(tid, kind)
    if current["empty"]:
        raise AlertError(current["empty_reason"])
    if token != current["token"]:
        return {"changed": True, "preview": current, "results": []}
    content = compose(tid, kind)
    ready = [c for c in current["channels"] if c["ready"]]
    if not ready:
        raise AlertError("No delivery method is set up. " + " ".join(c["problem"] or "" for c in current["channels"]))
    claimed, skipped = _claim(tid, current["token"], kind, [c["channel"] for c in ready])
    results = []
    for chan in current["channels"]:
        name = chan["channel"]
        if not chan["ready"]:
            results.append({"channel": name, "name": chan["name"], "status": "not_configured", "ok": False,
                            "message": chan["problem"], "recipients": chan["recipients"]})
            continue
        if name in skipped:
            results.append({"channel": name, "name": chan["name"], "ok": skipped[name]["status"] == "already_sent",
                            "recipients": chan["recipients"], **skipped[name]})
            continue
        try:
            if name == "email":
                pdf = None
                if content["pdf_items"]:
                    try:
                        pdf = _build_pdf(tid, content["pdf_items"])
                    except Exception:
                        pdf = None
                ok, message = send_email(tid, content["subject"], content["text"], pdf,
                                         f"{kind.replace('_', '-')}-{time.strftime('%Y%m%d-%H%M')}.pdf",
                                         recipients=chan["recipients"])
            else:
                ok, message = send_whatsapp(tid, content["text"])
        except Exception as exc:                       # never leave a channel claimed as "sending"
            ok, message = False, f"{type(exc).__name__}: could not send."
        _finish(tid, claimed[name], ok, message)
        log_notification(tid, f"{current['label']} ({chan['name']})", ", ".join(chan["recipients"]),
                         current["subject"], "SUCCESS" if ok else f"FAILED: {message}")
        results.append({"channel": name, "name": chan["name"], "status": "sent" if ok else "failed", "ok": ok,
                        "message": message, "recipients": chan["recipients"]})
    return {"changed": False, "results": results, "label": current["label"]}
