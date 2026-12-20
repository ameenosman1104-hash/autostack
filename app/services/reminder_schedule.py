"""One payment reminder schedule per debt, shared by every screen and by manual and automatic sending.

Each debt stores its own schedule:
- next_reminder_date: the next scheduled reminder (reminder_mode 'scheduled'). Empty means no further reminders.
- repeat_days: days between reminders while unpaid; 0 means remind once only.
- reminder_method: 'internal' (remind me only), 'auto' (automatically remind the customer by email), 'both' or
  'none'. Empty on debts that existed before this change, which keep behaving as they did (shown to the owner and
  emailed automatically only when they were already eligible).

The shop's defaults are copied onto a debt when it is created, so changing the defaults later never moves existing
debts. A successful reminder moves the schedule to the day it succeeded plus the repeat; a failed or uncertain one
moves nothing. Scheduled dates are kept as they are: automatic emails go out at the next permitted run (Monday to
Saturday, 08:00-18:00, South African time), which may be after the date.
"""
from datetime import date, timedelta

METHODS = {"internal": "Remind me only", "auto": "Automatically remind customer", "both": "Both",
           "none": "No reminders"}
METHOD_HELP = {
    "internal": "AutoStack shows the reminder to you. Nothing is sent to the customer automatically.",
    "auto": "AutoStack emails the customer automatically, if they agreed and automatic reminders are on.",
    "both": "AutoStack shows the reminder to you and emails the customer automatically, on the same schedule.",
    "none": "No scheduled reminders. You can still send one yourself.",
}
LEGACY_METHOD = "both"
NEW_SHOP_METHOD = "internal"
FIRST_CHOICES = (7, 14, 21, 28, 30, 60)
REPEAT_CHOICES = (3, 7, 14, 21, 28, 30, 60)
MIN_DAYS, MAX_DAYS = 1, 365
MAX_AHEAD = timedelta(days=5 * 366)
AUTOMATIC = ("auto", "both")
SHOWN_TO_OWNER = ("internal", "both")


class ScheduleError(ValueError):
    pass


def _days(value, what):
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        raise ScheduleError(f"Enter the {what} as a whole number of days from {MIN_DAYS} to {MAX_DAYS}.")
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ScheduleError(f"Enter the {what} as a whole number of days from {MIN_DAYS} to {MAX_DAYS}.")
    return days


def _days_or(value, fallback):
    try:
        return _days(value, "")
    except ScheduleError:
        return fallback


def _date(value, what):
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except (TypeError, ValueError):
        raise ScheduleError(f"Choose a valid {what}.")


def repeat_text(days):
    if days is None:
        return "—"
    return "Remind once only" if int(days) == 0 else f"Every {int(days)} day{'s' if int(days) != 1 else ''}"


# ── Shop defaults ───────────────────────────────────────────────────────────

def defaults(tid, conn=None):
    """The shop's saved defaults. With conn, read through that connection (inside a sale's transaction)."""
    if conn is not None:
        def get_setting(_tid, key, default=""):
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row[0] if row and row[0] is not None else default
    else:
        from app.tenant_db import get_setting
    first = _days_or(get_setting(tid, "default_reminder_days", "28"), 28)
    raw = str(get_setting(tid, "reminder_repeat_days", "") or "").strip()
    repeat = 0 if raw == "0" else _days_or(raw, first)
    method = get_setting(tid, "reminder_default_method", "") or NEW_SHOP_METHOD
    return {"first_days": first, "repeat_days": repeat,
            "method": method if method in METHODS else NEW_SHOP_METHOD}


def parse_defaults(form):
    """Settings form → settings to save. Raises ScheduleError; nothing is saved then."""
    first = form.get("default_reminder_days", "28")
    if first == "custom":
        first = form.get("default_reminder_days_custom", "")
    first = _days(first, "first reminder")
    repeat = form.get("reminder_repeat_days", str(first))
    if repeat == "custom":
        repeat = form.get("reminder_repeat_days_custom", "")
    repeat = 0 if str(repeat) == "0" else _days(repeat, "repeat interval")
    method = form.get("reminder_default_method", NEW_SHOP_METHOD)
    if method not in METHODS:
        raise ScheduleError("Choose a default reminder method.")
    return {"default_reminder_days": str(first), "reminder_repeat_days": str(repeat),
            "reminder_default_method": method}


# ── One debt ────────────────────────────────────────────────────────────────

def method_of(debtor):
    method = debtor.get("reminder_method")
    return method if method in METHODS else LEGACY_METHOD


def is_legacy(debtor):
    return debtor.get("reminder_method") not in METHODS


def repeat_of(tid, debtor):
    value = debtor.get("repeat_days")
    if value is None or str(value).strip() == "":
        return defaults(tid)["repeat_days"]
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return defaults(tid)["repeat_days"]


def next_of(tid, debtor):
    """The next scheduled reminder date (ISO) or None."""
    from app.tenant_db import reminder_date
    try:
        value = reminder_date(debtor, defaults(tid)["first_days"])
        return str(value)[:10] if value else None
    except (ValueError, TypeError):
        return None


def choice_from(data, prefix="rem_"):
    """Read the reminder panel's fields from a form or a JSON object."""
    if data is None:
        return None
    get = data.get
    choice = {key: get(prefix + key) for key in ("first", "first_date", "next_date", "repeat", "repeat_days",
                                                  "method")}
    choice["consent"] = str(get(prefix + "consent", "") or "").lower() in ("1", "true", "on", "yes")
    if not any(v for k, v in choice.items() if k != "consent") and not choice["consent"]:
        return None
    return choice


def _repeat_choice(tid, choice, fallback):
    kind = (choice.get("repeat") or "default").strip()
    if kind == "default":
        return defaults(tid)["repeat_days"] if fallback is None else fallback
    if kind == "once":
        return 0
    if kind == "custom":
        return _days(choice.get("repeat_days"), "repeat interval")
    raise ScheduleError("Choose how often to remind again if still unpaid.")


def _method_choice(tid, choice, fallback):
    method = (choice.get("method") or "").strip() or fallback or defaults(tid)["method"]
    if method not in METHODS:
        raise ScheduleError("Choose a reminder method.")
    return method


def build(tid, purchase_date, choice=None, conn=None):
    """Schedule columns for a new debt. Without a choice, the shop's defaults are copied."""
    choice = choice or {}
    shop = defaults(tid, conn)
    purchase = _date(purchase_date, "purchase date")
    first = (choice.get("first") or "default").strip()
    if first == "default":
        due = purchase + timedelta(days=shop["first_days"])
    elif first == "date":
        due = _date(choice.get("first_date"), "first reminder date")
        if due < purchase:
            raise ScheduleError("The first reminder cannot be before the purchase date.")
        if due > purchase + MAX_AHEAD:
            raise ScheduleError("Choose a first reminder date within five years of the purchase.")
    else:
        raise ScheduleError("Choose when to send the first reminder.")
    return {"reminder_mode": "scheduled", "next_reminder_date": due.isoformat(),
            "repeat_days": _repeat_choice(tid, choice, shop["repeat_days"]),
            "reminder_method": _method_choice(tid, choice, shop["method"])}


def legacy_choice(purchase_date, kwargs):
    """Imports and older callers may pass the old reminder fields; turn them into a choice for build()."""
    mode = kwargs.get("reminder_mode")
    nxt = kwargs.get("next_reminder_date")
    if mode in ("manual", "custom") and nxt:
        return {"first": "date", "first_date": nxt}
    if mode == "custom_interval" and kwargs.get("reminder_interval_days"):
        days = _days(kwargs["reminder_interval_days"], "reminder interval")
        first = _date(purchase_date, "purchase date") + timedelta(days=days)
        return {"first": "date", "first_date": first.isoformat(), "repeat": "custom", "repeat_days": days}
    return {}


def change(tid, debtor, choice):
    """Schedule columns after the owner edits an existing debt's reminders. The purchase date never changes."""
    changes = {"reminder_mode": "scheduled"}
    if choice.get("next_date") not in (None, ""):
        due = _date(choice.get("next_date"), "next reminder date")
        try:
            purchase = date.fromisoformat(str(debtor.get("date_of_purchase"))[:10])
        except (TypeError, ValueError):
            purchase = None
        if purchase and due < purchase:
            raise ScheduleError("The next reminder cannot be before the purchase date.")
        changes["next_reminder_date"] = due.isoformat()
    elif choice.get("next") == "none":
        changes["next_reminder_date"] = None
    else:
        changes["next_reminder_date"] = next_of(tid, debtor)
    if choice.get("repeat"):
        changes["repeat_days"] = _repeat_choice(tid, choice, repeat_of(tid, debtor))
    if choice.get("method"):
        changes["reminder_method"] = _method_choice(tid, choice, method_of(debtor))
    return changes


def advance(tid, did, day, conn=None):
    """After a successful reminder on `day`: next = day + repeat, or no further reminders when once only."""
    from app.tenant_db import get_conn, get_debtor
    debtor = get_debtor(tid, did)
    if not debtor:
        return None
    repeat = repeat_of(tid, debtor)
    nxt = (date.fromisoformat(str(day)[:10]) + timedelta(days=repeat)).isoformat() if repeat else None
    own = conn is None
    conn = conn or get_conn(tid)
    try:
        conn.execute("""UPDATE debtors SET reminder_mode='scheduled', next_reminder_date=?,
                        repeat_days=COALESCE(repeat_days, ?) WHERE id=? AND COALESCE(status,'')<>'CANCELLED'""",
                     (nxt, repeat, int(did)))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()
    return nxt


def panel(tid, debtor=None):
    """What the shared reminder panel needs: the shop defaults, and this debt's schedule when editing."""
    return {"defaults": defaults(tid), "methods": METHODS, "method_help": METHOD_HELP,
            "first_choices": FIRST_CHOICES, "repeat_choices": REPEAT_CHOICES,
            "current": describe(tid, debtor) if debtor else None}


# ── History ────────────────────────────────────────────────────────────────

def record(tid, did, kind, outcome=None, source=None, due=None, detail=None, by=None, day=None, conn=None):
    from app.services import shop_time
    from app.tenant_db import get_conn
    own = conn is None
    conn = conn or get_conn(tid)
    try:
        if day is None:
            day = shop_time.today_business_date(conn)
        conn.execute("""INSERT INTO reminder_events (debtor_id, day, kind, outcome, source, due_date, detail,
                        recorded_by, created_at_utc) VALUES (?,?,?,?,?,?,?,?,?)""",
                     (int(did), day, kind, outcome, source, due, (detail or "")[:500] or None, by,
                      shop_time.utc_timestamp()))
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()


def events(tid, did, kinds=None, limit=20):
    from app.tenant_db import get_conn
    conn = get_conn(tid)
    try:
        sql = "SELECT * FROM reminder_events WHERE debtor_id=?"
        args = [int(did)]
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            args += list(kinds)
        return [dict(r) for r in conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit])]
    except Exception:
        return []
    finally:
        conn.close()


def acknowledged(tid, debtor, due):
    """True when the owner already acknowledged this due date for a debt set to Both."""
    if not due:
        return False
    return any(e["due_date"] == due for e in events(tid, debtor["id"], ("acknowledged",), limit=5))


OUTCOME_WORDS = {"accepted": "Sent (accepted by the email service)", "failed": "Failed — not sent",
                 "uncertain": "Not sure if it was sent", "skipped": "Not sent"}


def last_outcome(tid, did):
    rows = events(tid, did, ("email", "marked", "acknowledged"), limit=1)
    if not rows:
        return None
    e = rows[0]
    if e["kind"] == "email":
        words = OUTCOME_WORDS.get(e["outcome"], e["outcome"] or "")
        how = "automatic email" if e["source"] == "automatic" else "email sent by you"
        return {"day": e["day"], "text": f"{words} ({how})", "detail": e["detail"], "outcome": e["outcome"]}
    if e["kind"] == "marked":
        return {"day": e["day"], "text": "Marked as reminded by you (nothing sent)", "detail": e["detail"],
                "outcome": "marked"}
    return {"day": e["day"], "text": "Seen by you; the customer email is still due", "detail": e["detail"],
            "outcome": "acknowledged"}


def describe(tid, debtor):
    """Everything the screens show about one debt's reminders."""
    method = method_of(debtor)
    nxt = next_of(tid, debtor)
    repeat = repeat_of(tid, debtor)
    paused = debtor.get("reminders_paused_until")
    return {"method": method, "method_label": METHODS[method], "method_help": METHOD_HELP[method],
            "legacy": is_legacy(debtor), "next": nxt,
            "next_text": date.fromisoformat(nxt).strftime("%d %b %Y") if nxt else "No further reminders",
            "repeat": repeat, "repeat_text": repeat_text(repeat), "paused_until": paused,
            "last": last_outcome(tid, debtor["id"])}
