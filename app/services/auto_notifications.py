"""Automatic notifications: scheduled business alerts and automatic debtor reminders.

This only decides WHEN to send. What is sent, to whom and how is the existing manual code (shop_alerts.send and
debtor_reminders.send), so wording, recipients, checks and the Notification Log are the same as a manual send.

Safety
- Everything is off until the owner switches it on, and switching on needs a successful test of each channel it uses,
  with the same saved details. If those details change later, automatic sending stops until tested again.
- Times are the shop's (Africa/Johannesburg).
- Each send is claimed first with one database insert into scheduled_sends (UNIQUE job + slot). Only one of Render's
  app processes can win a claim, and the row survives restarts, so a slot is never sent twice.
- A claim left as "claimed" (the process stopped mid-send) counts as "not sure" and is never sent again. Failed and
  not-sure results are never retried automatically.
- Only today's slot is considered, and only for GRACE after its time. A slot missed for longer is recorded as missed
  and skipped; nothing is caught up later, so nobody gets a burst of messages.
- Customer reminders: email only, only customers who agreed (opt-in), Monday to Saturday 08:00-18:00, at most the
  daily limit per shop (counted from the database, so across both processes), oldest reminder date first. Consent,
  balance, pause, address and email setup are checked again immediately before each send.
"""
import hashlib
import json
from datetime import date, datetime, timedelta

from app.services import alert_templates, shop_time
from app.tenant_db import get_all_debtors, get_conn, get_setting, reminder_date, save_setting

ALERT_KINDS = alert_templates.ORDER
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
ALERT_DEFAULTS = {
    "low_stock": ("daily", 0, "08:00"), "out_of_stock": ("daily", 0, "08:00"), "daily_sales": ("daily", 0, "19:00"),
    "debtors": ("weekly", 0, "08:00"), "overdue": ("weekly", 0, "08:00"), "purchase_order": ("weekly", 0, "08:00"),
}
ALERT_TIMES = tuple(f"{h:02d}:{m:02d}" for h in range(6, 21) for m in (0, 30) if (h, m) <= (20, 0))
REMINDER_TIMES = tuple(f"{h:02d}:{m:02d}" for h in range(8, 18) for m in (0, 30))   # 08:00-17:30; none at 18:00
REMINDER_LAST_HOUR = (18, 0)            # customer reminders are only sent before 18:00
DEFAULT_LIMIT, MIN_LIMIT, MAX_LIMIT = 20, 1, 100
GRACE = timedelta(hours=2)
RUN_BUDGET = timedelta(minutes=10)      # one reminder run never holds the scheduler longer than this
FINAL = ("sent", "failed", "uncertain", "nothing", "missed", "skipped", "done")


class ScheduleError(ValueError):
    pass


# ── Settings ────────────────────────────────────────────────────────────────

def _key(kind, part):
    return f"auto_alert_{kind}_{part}"


def alert_schedule(tid, kind):
    frequency, weekday, time = ALERT_DEFAULTS[kind]
    freq = get_setting(tid, _key(kind, "frequency"), "") or frequency
    try:
        day = int(get_setting(tid, _key(kind, "weekday"), "") or weekday)
    except ValueError:
        day = weekday
    at = get_setting(tid, _key(kind, "time"), "") or time
    return {"kind": kind, "label": alert_templates.TEMPLATES[kind]["label"],
            "enabled": get_setting(tid, _key(kind, "enabled"), "0") == "1",
            "frequency": freq if freq in ("daily", "weekly") else frequency,
            "weekday": day if 0 <= day <= 6 else weekday, "time": at if at in ALERT_TIMES else time}


def reminder_schedule(tid):
    try:
        limit = int(get_setting(tid, "auto_reminders_daily_limit", "") or DEFAULT_LIMIT)
    except ValueError:
        limit = DEFAULT_LIMIT
    at = get_setting(tid, "auto_reminders_time", "") or "09:00"
    return {"enabled": get_setting(tid, "auto_reminders_enabled", "0") == "1",
            "time": at if at in REMINDER_TIMES else "09:00",
            "daily_limit": min(MAX_LIMIT, max(MIN_LIMIT, limit))}


def parse_form(tid, form):
    """Check the Automatic Notifications fields. Returns {setting: value} or raises ScheduleError (nothing saved)."""
    if "auto_settings_present" not in form:
        return {}
    values = {}
    for kind in ALERT_KINDS:
        label = alert_templates.TEMPLATES[kind]["label"]
        frequency = form.get(_key(kind, "frequency"), ALERT_DEFAULTS[kind][0])
        time = form.get(_key(kind, "time"), ALERT_DEFAULTS[kind][2])
        weekday = form.get(_key(kind, "weekday"), str(ALERT_DEFAULTS[kind][1]))
        if frequency not in ("daily", "weekly"):
            raise ScheduleError(f"Choose daily or weekly for the {label.lower()}.")
        if time not in ALERT_TIMES:
            raise ScheduleError(f"Choose a sending time between 06:00 and 20:00 for the {label.lower()}.")
        if weekday not in tuple(str(d) for d in range(7)):
            raise ScheduleError(f"Choose a weekday for the {label.lower()}.")
        values.update({_key(kind, "enabled"): "1" if form.get(_key(kind, "enabled")) == "1" else "0",
                       _key(kind, "frequency"): frequency, _key(kind, "time"): time, _key(kind, "weekday"): weekday})
    time = form.get("auto_reminders_time", "09:00")
    if time not in REMINDER_TIMES:
        raise ScheduleError("Choose a reminder time between 08:00 and 17:30 (reminders stop at 18:00).")
    limit = str(form.get("auto_reminders_daily_limit", DEFAULT_LIMIT)).strip()
    if not limit.isdigit() or not MIN_LIMIT <= int(limit) <= MAX_LIMIT:
        raise ScheduleError(f"The daily reminder limit must be a whole number from {MIN_LIMIT} to {MAX_LIMIT}.")
    values.update({"auto_reminders_enabled": "1" if form.get("auto_reminders_enabled") == "1" else "0",
                   "auto_reminders_time": time,
                   "auto_reminders_daily_limit": str(int(limit))})
    return values


def check_activation(tid, values, method=None):
    """Refuse switching anything on without a successful test of the channels it would use."""
    if any(values.get(_key(kind, "enabled")) == "1" for kind in ALERT_KINDS):
        problem = alert_requirement(tid, method)
        if problem:
            raise ScheduleError("Automatic business alerts were not switched on. " + problem)
    if values.get("auto_reminders_enabled") == "1":
        problem = reminder_requirement(tid)
        if problem:
            raise ScheduleError("Automatic debtor reminders were not switched on. " + problem)


# ── Tested providers ───────────────────────────────────────────────────────

def _digest(tid, *parts):
    """A one-way fingerprint with a random per-shop salt, so saved details (including passwords) are never stored
    in a readable or guessable form."""
    import secrets
    salt = get_setting(tid, "provider_test_salt", "")
    if not salt:
        salt = secrets.token_hex(16)
        save_setting(tid, "provider_test_salt", salt)
    return hashlib.sha256(json.dumps([salt, *parts]).encode()).hexdigest()[:24]


def _fingerprints(tid):
    """What a test proves: which sending account, which alert recipients, which WhatsApp number and key."""
    from app.services.delivery import gmail_address, whatsapp_phone
    from app.services.notifier import email_recipients
    gmail = gmail_address(tid)
    sender = _digest(tid, "gmail", gmail) if gmail else _digest(
        tid, "smtp", get_setting(tid, "email_smtp_host", ""), get_setting(tid, "email_smtp_port", ""),
        get_setting(tid, "email_sender", ""), get_setting(tid, "email_password", ""))
    return {"email_sender": sender, "email_recipients": _digest(tid, sorted(r.lower() for r in email_recipients(tid))),
            "whatsapp": _digest(tid, whatsapp_phone(tid), get_setting(tid, "callmebot_api_key", ""))}


def forget_email_test(tid):
    """The email account changed (Gmail connected or disconnected): automatic sending waits for a new test."""
    save_setting(tid, "provider_test_email", "")


def record_successful_test(tid, channel):
    """Called after a test message was accepted by the provider."""
    prints = _fingerprints(tid)
    saved = {"at": shop_time.utc_timestamp()}
    if channel == "email":
        saved.update(sender=prints["email_sender"], recipients=prints["email_recipients"])
    else:
        saved.update(whatsapp=prints["whatsapp"])
    save_setting(tid, f"provider_test_{channel}", json.dumps(saved))


def _test(tid, channel):
    try:
        return json.loads(get_setting(tid, f"provider_test_{channel}", "") or "{}")
    except ValueError:
        return {}


def _email_tested(tid, recipients_too):
    saved, prints = _test(tid, "email"), _fingerprints(tid)
    if saved.get("sender") != prints["email_sender"]:
        return False
    return not recipients_too or saved.get("recipients") == prints["email_recipients"]


def alert_requirement(tid, method=None):
    """Why automatic business alerts cannot run, or None."""
    method = method or get_setting(tid, "notification_method", "email") or "email"
    needs = {"email": ["email"], "callmebot": ["whatsapp"], "both": ["email", "whatsapp"]}.get(method, ["email"])
    missing = []
    if "email" in needs and not _email_tested(tid, recipients_too=True):
        missing.append("email")
    if "whatsapp" in needs and _test(tid, "whatsapp").get("whatsapp") != _fingerprints(tid)["whatsapp"]:
        missing.append("WhatsApp")
    if missing:
        return (f"Send a successful test {' and '.join(missing)} with the saved details first (Test messages, above). "
                "A test is needed again whenever those details change.")
    return None


def reminder_requirement(tid):
    if not _email_tested(tid, recipients_too=False):
        return ("Send a successful test email with the saved email account first (Test messages, under Business "
                "Notifications). A test is needed again whenever the email account changes.")
    return None


# ── Claims ──────────────────────────────────────────────────────────────────

def claim(tid, job, slot, status="claimed", detail=""):
    """Insert the slot's row. True only for the one caller whose insert succeeded."""
    conn = get_conn(tid)
    try:
        cur = conn.execute("""INSERT OR IGNORE INTO scheduled_sends (job, slot, status, detail, claimed_at_utc,
                              finished_at_utc) VALUES (?,?,?,?,?,?)""",
                           (job, slot, status, detail[:500], shop_time.utc_timestamp(),
                            None if status == "claimed" else shop_time.utc_timestamp()))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def finish(tid, job, slot, status, detail=""):
    conn = get_conn(tid)
    try:
        conn.execute("UPDATE scheduled_sends SET status=?, detail=?, finished_at_utc=? WHERE job=? AND slot=?",
                     (status, (detail or "")[:500], shop_time.utc_timestamp(), job, slot))
        conn.commit()
    finally:
        conn.close()


def claim_reminder(tid, group, slot, limit):
    """Claim one customer's reminder email within today's limit (group: a customer group key, or a debt id). The
    count and the insert happen under one write lock, so two processes together can never pass the limit. Returns
    'claimed', 'limit' or 'taken'."""
    group = f"debt:{int(group)}" if isinstance(group, int) or str(group).isdigit() else str(group)
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        used = conn.execute("""SELECT COUNT(*) FROM scheduled_sends WHERE slot=? AND job LIKE 'reminder:%'
                               AND status NOT IN ('skipped')""", (slot,)).fetchone()[0]
        if used >= limit:
            conn.rollback()
            return "limit"
        cur = conn.execute("""INSERT OR IGNORE INTO scheduled_sends (job, slot, status, claimed_at_utc)
                              VALUES (?,?, 'claimed', ?)""", (f"reminder:{group}", slot,
                                                              shop_time.utc_timestamp()))
        conn.commit()
        return "claimed" if cur.rowcount == 1 else "taken"
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def last_run(tid, job):
    conn = get_conn(tid)
    try:
        row = conn.execute("SELECT * FROM scheduled_sends WHERE job=? ORDER BY slot DESC, id DESC LIMIT 1",
                           (job,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# ── When ────────────────────────────────────────────────────────────────────

def shop_now():
    return shop_time.utc_now().astimezone(shop_time.zone())


def _at(now, hhmm):
    hour, minute = (int(x) for x in hhmm.split(":"))
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _sent_this_period(tid, kind, channel_name, since_local):
    """True when this alert already went (or may have gone) through this channel since the period began, manually
    or automatically."""
    label = alert_templates.TEMPLATES[kind]["label"]
    since = shop_time.utc_timestamp(since_local)
    conn = get_conn(tid)
    try:
        return conn.execute("""SELECT 1 FROM notification_log WHERE notification_type=? AND created_at >= ?
                               AND (outcome IN ('accepted', 'uncertain') OR status LIKE 'SUCCESS%') LIMIT 1""",
                            (f"{label} ({channel_name})", since)).fetchone() is not None
    finally:
        conn.close()


# ── Business alerts ────────────────────────────────────────────────────────

def run_alerts(tid, now=None):
    from app.services import shop_alerts
    now = now or shop_now()
    done = {}
    for kind in ALERT_KINDS:
        schedule = alert_schedule(tid, kind)
        if not schedule["enabled"]:
            continue
        if schedule["frequency"] == "weekly" and now.weekday() != schedule["weekday"]:
            continue
        due = _at(now, schedule["time"])
        if now < due:
            continue
        job, slot = f"alert:{kind}", now.date().isoformat()
        if now >= due + GRACE:
            claim(tid, job, slot, "missed", f"Not sent: AutoStack was not running between {schedule['time']} and "
                                             f"{(due + GRACE).strftime('%H:%M')}. It is not sent late.")
            continue
        problem = alert_requirement(tid)
        if problem:
            claim(tid, job, slot, "skipped", "Not sent: " + problem)
            continue
        if not claim(tid, job, slot):
            continue                                   # the other process, or an earlier run, has this slot
        done[kind] = _send_alert(tid, kind, job, slot, schedule, now, shop_alerts)
    return done


def _send_alert(tid, kind, job, slot, schedule, now, shop_alerts):
    try:
        preview = shop_alerts.preview(tid, kind)
        if preview["empty"]:
            finish(tid, job, slot, "nothing", preview["empty_reason"])
            return "nothing"
        if not preview["can_send"]:
            finish(tid, job, slot, "skipped", "Not sent: " + " ".join(c["problem"] or "" for c in preview["channels"]))
            return "skipped"
        period_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if schedule["frequency"] == "weekly":
            period_start -= timedelta(days=6)
        skip = [c["channel"] for c in preview["channels"]
                if c["ready"] and _sent_this_period(tid, kind, c["name"], period_start)]
        if len(skip) == len([c for c in preview["channels"] if c["ready"]]):
            finish(tid, job, slot, "skipped", "Not sent again: it was already sent "
                   + ("today." if schedule["frequency"] == "daily" else "in the last 7 days."))
            return "skipped"
        result = shop_alerts.send(tid, kind, preview["token"], source="automatic", skip_channels=skip)
        if result.get("changed"):                      # stock or sales changed in the same moment: send the latest
            result = shop_alerts.send(tid, kind, result["preview"]["token"], source="automatic", skip_channels=skip)
        statuses = [r["status"] for r in result.get("results", []) if r["channel"] not in skip]
        if any(s in ("uncertain", "already_uncertain") for s in statuses):
            status = "uncertain"
        elif "sent" in statuses:
            status = "sent"
        else:
            status = "failed"
        detail = " ".join(f"{r['name']}: {r['message']}" for r in result.get("results", []))
        finish(tid, job, slot, status, detail)
        return status
    except Exception as exc:                           # unknown whether anything went: never resend
        finish(tid, job, slot, "uncertain", f"Stopped with {type(exc).__name__}; not sent again.")
        return "uncertain"


# ── Customer reminders ─────────────────────────────────────────────────────

def reminder_problem(tid, debtor, today, repeat_days=None, conn=None):
    """Why this debt must not get an automatic email today, or None. Checked when choosing who to remind and again
    immediately before sending."""
    from app.services import consent, reminder_schedule as rs
    from app.services.debt_notifier import _extract_email
    from app.services.debtor_reminders import refusal
    from app.services.delivery import email_sender_problem
    closed = refusal(debtor)
    if closed:
        return closed
    method = rs.method_of(debtor)
    if method not in rs.AUTOMATIC:
        return f"This debt is set to {rs.METHODS[method]}, so it is not emailed automatically."
    if (debtor.get("notify_method") or "email") != "email":
        return "The customer prefers WhatsApp or SMS; automatic reminders are email only for now."
    paused = debtor.get("reminders_paused_until")
    if paused and str(paused)[:10] >= today.isoformat():
        return f"Reminders are paused until {paused}."
    address = _extract_email(debtor.get("email") or "")
    if "@" not in address:
        return "No email address is saved."
    if not consent.has_consent(tid, debtor, "email", address, conn):
        return "The customer has not agreed to automatic email reminders."
    due = rs.next_of(tid, debtor)
    if not due:
        return "No further reminders are scheduled."
    if date.fromisoformat(due) > today:
        return "The reminder date has not arrived."
    unsure = _last_unsure_attempt(debtor["id"], today, conn, tid, rs.repeat_of(tid, debtor))
    if unsure:
        return (f"An earlier reminder on {unsure} may have been sent; it is not sent again automatically. Check with "
                "the customer, then send it yourself if needed.")
    problem = email_sender_problem(tid)
    if problem:
        return problem
    return None


def _legacy_unsure_day(conn, debtor_id, today):
    """The latest unconfirmed reminder recorded by the previous release (its per-debt job and fingerprint)."""
    days = [r[0] for r in conn.execute(
        """SELECT MAX(slot) FROM scheduled_sends WHERE job=?
           AND (status='uncertain' OR (status='claimed' AND slot < ?))""",
        (f"reminder:{int(debtor_id)}", today.isoformat()))]
    try:
        days += [r[0].split(":")[2] for r in conn.execute(
            """SELECT fingerprint FROM alert_dispatch WHERE fingerprint LIKE ?
               AND (status='uncertain' OR (status='sending' AND fingerprint NOT LIKE ?))""",
            (f"debtor:{int(debtor_id)}:%", f"%:{today.isoformat()}"))]
    except Exception:
        pass
    return max([d for d in days if d] or [""])


def _last_unsure_attempt(debtor_id, today, conn=None, tid=None, repeat=0):
    """The day of an earlier email to this debt that may have gone without confirmation (not sure, or stopped while
    sending), when nothing has settled it since. It blocks automatic emails for the repeat interval (indefinitely
    for remind once only), so an unsure send never turns into repeated emails. Records from the previous release
    count too."""
    own = conn is None
    conn = conn or get_conn(tid)
    try:
        row = conn.execute("""SELECT day, kind, outcome FROM reminder_events WHERE debtor_id=?
                              AND (kind='marked' OR kind='schedule' OR (kind='email' AND outcome IN
                                   ('accepted', 'uncertain', 'sending')))
                              ORDER BY id DESC LIMIT 1""", (int(debtor_id),)).fetchone()
        unsure = ""
        settled = ""
        if row:
            if row[1] == "email" and row[2] in ("uncertain", "sending"):
                if not (row[2] == "sending" and row[0] == today.isoformat()):   # the send in progress right now
                    unsure = row[0]
            else:
                settled = row[0]
        legacy = _legacy_unsure_day(conn, debtor_id, today)
        if legacy and legacy > settled and legacy > unsure:
            unsure = legacy
        if not unsure:
            return ""
        if repeat and (today - date.fromisoformat(unsure)).days >= repeat:
            return ""
        return unsure
    finally:
        if own:
            conn.close()


def eligible_reminders(tid, today=None):
    """(eligible debts, oldest reminder date first; counts of those left out by reason)."""
    from app.services import reminder_schedule as rs
    today = today or shop_now().date()
    chosen, left_out = [], {"not_agreed": 0, "other_channel": 0, "not_due": 0, "not_automatic": 0, "other": 0}
    conn = get_conn(tid)
    try:
        for debtor in get_all_debtors(tid, show_paid=False):
            problem = reminder_problem(tid, debtor, today, conn=conn)
            if problem is None:
                chosen.append((rs.next_of(tid, debtor), debtor["id"], debtor))
            elif "not agreed" in problem:
                left_out["not_agreed"] += 1
            elif "prefers WhatsApp" in problem:
                left_out["other_channel"] += 1
            elif "not arrived" in problem or "No further" in problem:
                left_out["not_due"] += 1
            elif "not emailed automatically" in problem:
                left_out["not_automatic"] += 1
            else:
                left_out["other"] += 1
    finally:
        conn.close()
    chosen.sort(key=lambda item: (item[0], item[1]))
    return [d for _, _, d in chosen], left_out


def eligible_groups(tid, today=None):
    """Eligible debts grouped into one email per customer, oldest reminder date first."""
    from app.services.debtor_reminders import group_key
    debts, _ = eligible_reminders(tid, today)
    seen, groups = set(), []
    for debtor in debts:
        key = group_key(debtor)
        if key not in seen:
            seen.add(key)
            groups.append((key, debtor))
    return groups


def in_customer_hours(now):
    return now.weekday() <= 5 and (8, 0) <= (now.hour, now.minute) < REMINDER_LAST_HOUR


def run_reminders(tid, now=None):
    from app.services import debtor_reminders
    now = now or shop_now()
    schedule = reminder_schedule(tid)
    if not schedule["enabled"] or now.weekday() > 5:
        return None
    due = _at(now, schedule["time"])
    if now < due:
        return None
    slot = now.date().isoformat()
    if now >= due + GRACE or not in_customer_hours(now):
        claim(tid, "reminders", slot, "missed", f"Not sent: AutoStack was not running in time after "
                                                f"{schedule['time']}. Reminders are not sent late or after 18:00.")
        return "missed"
    problem = reminder_requirement(tid)
    if problem:
        claim(tid, "reminders", slot, "skipped", "Not sent: " + problem)
        return "skipped"
    if not claim(tid, "reminders", slot):
        return None
    counts = {"sent": 0, "failed": 0, "uncertain": 0, "skipped": 0}
    stopped = ""
    started = shop_time.utc_now()
    try:
        for group, debtor in eligible_groups(tid, now.date()):
            if shop_time.utc_now() - started > RUN_BUDGET:
                stopped = " Stopped after 10 minutes; the rest wait for the next run."
                break
            if not in_customer_hours(shop_now()):
                stopped = " Stopped at 18:00; the rest wait for the next run."
                break
            taken = claim_reminder(tid, group, slot, schedule["daily_limit"])
            if taken == "limit":
                stopped = f" Daily limit of {schedule['daily_limit']} reached; the rest wait for the next run."
                break
            if taken == "taken":
                continue
            status, detail = _send_reminder(tid, debtor["id"], group, slot, debtor_reminders)
            counts[status] = counts.get(status, 0) + 1
    except Exception as exc:
        stopped = f" Stopped with {type(exc).__name__}."
    summary = (f"{counts['sent']} sent, {counts['failed']} failed, {counts['uncertain']} not sure, "
               f"{counts['skipped']} skipped.{stopped}")
    finish(tid, "reminders", slot, "done", summary)
    return counts


def _send_reminder(tid, debtor_id, group, slot, debtor_reminders):
    job = f"reminder:{group}"
    try:
        result = debtor_reminders.send_automatic(tid, debtor_id)
    except (debtor_reminders.ReminderError, debtor_reminders.NotFound) as exc:
        finish(tid, job, slot, "skipped", str(exc))
        return "skipped", str(exc)
    except Exception as exc:
        finish(tid, job, slot, "uncertain", f"Stopped with {type(exc).__name__}; not sent again.")
        return "uncertain", ""
    status = {"accepted": "sent", "failed": "failed", "uncertain": "uncertain",
              "already_uncertain": "uncertain"}.get(result["status"], "skipped")
    finish(tid, job, slot, status, result["msg"])
    return status, result["msg"]


# ── For the Settings page ──────────────────────────────────────────────────

STATUS_WORDS = {"sent": "Sent", "failed": "Failed", "uncertain": "Not sure", "nothing": "Nothing to send",
                "missed": "Missed", "skipped": "Not sent", "done": "Done", "claimed": "Not sure (stopped while sending)"}


def _describe_run(row):
    if not row:
        return None
    return {"slot": row["slot"], "status": STATUS_WORDS.get(row["status"], row["status"]), "detail": row["detail"]}


def settings_view(tid):
    alerts = [dict(alert_schedule(tid, kind), last=_describe_run(last_run(tid, f"alert:{kind}")))
              for kind in ALERT_KINDS]
    reminders = reminder_schedule(tid)
    _, left_out = eligible_reminders(tid)
    groups = eligible_groups(tid)
    reminders.update(
        last=_describe_run(last_run(tid, "reminders")), eligible=len(groups),
        first_day=min(len(groups), reminders["daily_limit"]),
        backlog=max(0, len(groups) - reminders["daily_limit"]), left_out=left_out)
    return {"alerts": alerts, "reminders": reminders, "alert_problem": alert_requirement(tid),
            "reminder_problem": reminder_requirement(tid), "weekdays": WEEKDAYS, "alert_times": ALERT_TIMES,
            "reminder_times": REMINDER_TIMES, "min_limit": MIN_LIMIT,
            "max_limit": MAX_LIMIT}


# ── The background loop ────────────────────────────────────────────────────

def run_due(tid, now=None):
    """Everything due for one shop now. Each part is separate so one failing never stops the other."""
    out = {}
    for name, step in (("alerts", run_alerts), ("reminders", run_reminders)):
        try:
            out[name] = step(tid, now)
        except Exception as exc:
            out[name] = f"error: {type(exc).__name__}"
    return out


def has_anything_enabled(tid):
    return get_setting(tid, "auto_reminders_enabled", "0") == "1" or any(
        get_setting(tid, _key(kind, "enabled"), "0") == "1" for kind in ALERT_KINDS)


TICK_SECONDS = 60


def run_all_shops(app):
    """One pass over every active shop that has something switched on."""
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    try:
        tenants = [row[0] for row in conn.execute("SELECT id FROM tenants WHERE is_active=1").fetchall()]
    finally:
        conn.close()
    with app.app_context():
        for tid in tenants:
            try:
                if has_anything_enabled(tid):
                    run_due(tid)
            except Exception as exc:
                print(f"[AUTO-NOTIFY-ERROR] Tenant {tid}: {type(exc).__name__}")


def start_scheduler(app):
    """Its own background thread, separate from the spreadsheet import thread, so slow email never delays imports.
    Both Render processes run it; the database claims make sure each message goes once."""
    import threading
    import time

    def worker():
        while True:
            time.sleep(TICK_SECONDS)
            try:
                run_all_shops(app)
            except Exception as exc:
                print(f"[AUTO-NOTIFY-WORKER-ERROR] {type(exc).__name__}")

    threading.Thread(target=worker, daemon=True, name="autostack-notifications").start()
    print("[AUTO-NOTIFY] Scheduler started")
