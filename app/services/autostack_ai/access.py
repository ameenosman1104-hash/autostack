"""Tenant-local owner-code gate for the AutoStack advisor."""
import hashlib
import hmac
import time
import json
import secrets
from contextlib import closing

from flask import abort, current_app, session
from flask_login import user_logged_in, user_logged_out
from flask_login import current_user
from werkzeug.security import check_password_hash, generate_password_hash

from ...tenant_db import get_conn, get_setting

ENABLED_SETTING = "ai_enabled"
CODE_SETTING = "ai_owner_code_hash"
UNLOCK_SECONDS = 30 * 60
CODE_MIN = 6
CODE_MAX = 64
ATTEMPT_WINDOW = 15 * 60
ATTEMPT_LIMIT = 5
ATTEMPTS_SETTING = "ai_owner_attempts"
GRANT_PREFIX = "ai_owner_grant:"


class AccessError(ValueError):
    pass


def _key(tid):
    return f"ai_unlock_{tid}"


def _binding(code_hash):
    secret = current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, f"advisor-owner-v2:{code_hash}".encode(), hashlib.sha256).hexdigest()


def platform_access_denied():
    """True unless the signed-in account is working in its own shop.

    Platform admins may use the advisor for their own shop, never while viewing as another one. Both sides come from
    the server's account record and signed session; nothing the browser sends as a tenant id is considered.
    """
    if not current_user.is_authenticated:
        return False
    return session.get("impersonate_id") is not None or str(current_user.tenant_id) != str(current_user.id)


def reject_platform_access():
    if platform_access_denied():
        abort(403)


def can_view(tid):
    return not platform_access_denied() and is_enabled(tid) and is_unlocked(tid)


def has_owner_code(tid):
    return bool(get_setting(tid, CODE_SETTING, ""))


def is_enabled(tid):
    return get_setting(tid, ENABLED_SETTING, "") == "1" and has_owner_code(tid)


def _matches_session(tid, code_hash):
    held = session.get(_key(tid))
    if not (code_hash and isinstance(held, dict) and held.get("until", 0) > time.time()
            and hmac.compare_digest(str(held.get("binding", "")), _binding(code_hash))):
        return False
    grant = held.get("grant")
    return bool(grant and float(get_setting(tid, GRANT_PREFIX + grant, "0")) > time.time())


def is_unlocked(tid):
    return _matches_session(tid, get_setting(tid, CODE_SETTING, ""))


def unlocked_minutes_left(tid):
    held = session.get(_key(tid)) or {}
    return max(0, int((held.get("until", 0) - time.time()) // 60))


def reserve_attempt(tid):
    """Reserve before checking credentials so simultaneous workers also share the limit."""
    now = time.time()
    with closing(get_conn(tid)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        attempts = [t for t in json.loads(_read(conn, ATTEMPTS_SETTING) or "[]") if t > now - ATTEMPT_WINDOW]
        if len(attempts) >= ATTEMPT_LIMIT:
            abort(429, description="Too many owner verification attempts. Try again in 15 minutes.")
        _write(conn, ATTEMPTS_SETTING, json.dumps([*attempts, now]))


def _read(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def _write(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, value))


def _check_code_format(code, confirm):
    code = str(code or "")
    if len(code) < CODE_MIN:
        raise AccessError(f"The owner code must be at least {CODE_MIN} characters")
    if len(code) > CODE_MAX:
        raise AccessError(f"The owner code must be at most {CODE_MAX} characters")
    if code != str(confirm or ""):
        raise AccessError("The two owner codes do not match")
    return code


def check_account_password(password, account_row):
    password = str(password or "")
    return bool(account_row and account_row["password_hash"] and password) and len(password) <= 1024 and check_password_hash(account_row["password_hash"], password)


def enable(tid, code, confirm):
    code_hash = generate_password_hash(_check_code_format(code, confirm))
    with closing(get_conn(tid)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _read(conn, CODE_SETTING):
            raise AccessError("An owner code already exists. Use it to open AutoStack AI.")
        _write(conn, CODE_SETTING, code_hash)
        _write(conn, ENABLED_SETTING, "1")
    _unlock(tid, code_hash)


def update_owner_access(tid, current_code, *, code=None, confirm=None, disable=False):
    current_code = str(current_code or "")
    existing = get_setting(tid, CODE_SETTING, "")
    if (not _matches_session(tid, existing) or not current_code or len(current_code) > CODE_MAX
            or not check_password_hash(existing, current_code)):
        raise AccessError("Enter the current owner code from an unlocked owner session.")
    replacement = None if disable else generate_password_hash(_check_code_format(code, confirm))
    with closing(get_conn(tid)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _read(conn, CODE_SETTING) != existing or _read(conn, ENABLED_SETTING) != "1":
            raise AccessError("Owner access changed. Unlock again before retrying.")
        if disable:
            _write(conn, ENABLED_SETTING, "0")
        else:
            _write(conn, CODE_SETTING, replacement)
    if disable:
        lock(tid)
    else:
        _unlock(tid, replacement)


def try_unlock(tid, code):
    code_hash = get_setting(tid, CODE_SETTING, "")
    code = str(code or "")
    if not code_hash or not code or len(code) > CODE_MAX or not check_password_hash(code_hash, code):
        return False
    with closing(get_conn(tid)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if _read(conn, CODE_SETTING) != code_hash:
            return False
        if _read(conn, ENABLED_SETTING) != "1":
            # Rotate the hash on reopening so sessions from before disabling cannot regain access.
            code_hash = generate_password_hash(code)
            _write(conn, CODE_SETTING, code_hash)
            _write(conn, ENABLED_SETTING, "1")
    _unlock(tid, code_hash)
    return True


def _unlock(tid, code_hash):
    lock(tid)
    grant = secrets.token_urlsafe(24)
    until = int(time.time()) + UNLOCK_SECONDS
    with closing(get_conn(tid)) as conn, conn:
        conn.execute("DELETE FROM settings WHERE key GLOB ? AND CAST(value AS INTEGER) <= ?",
                     (GRANT_PREFIX + "*", int(time.time())))
        _write(conn, GRANT_PREFIX + grant, str(until))
    session[_key(tid)] = {"until": until, "binding": _binding(code_hash), "grant": grant}


def lock(tid):
    held = session.pop(_key(tid), None)
    if isinstance(held, dict) and held.get("grant"):
        with closing(get_conn(tid)) as conn, conn:
            conn.execute("DELETE FROM settings WHERE key=?", (GRANT_PREFIX + held["grant"],))


@user_logged_in.connect
@user_logged_out.connect
def clear_owner_session(sender, user):
    """Shop sign-in and logout delimit advisor grants without changing account authentication."""
    if user is not None:
        lock(user.id)
