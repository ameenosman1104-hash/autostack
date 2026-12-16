"""Account & Security: change or set your own password, and reset a forgotten one by email.

One password per account (the same one used to sign in, cancel a debt and waive a debt). Passwords are hashed with
Werkzeug's generate_password_hash and never stored, shown, emailed or logged in plain text.

Sessions are signed cookies, so each session carries a fingerprint of the account's password hash. Changing the
password changes the hash: every other session and every outstanding reset link stops working at once, without a
server-side session store. Sessions from before this feature carry no fingerprint; they are accepted (and stamped)
only until the account's first recorded password change.
"""
import hashlib
import hmac
import os
import time

from flask import (Blueprint, current_app, flash, redirect, render_template, request, session, url_for)
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.exceptions import TooManyRequests
from werkzeug.security import check_password_hash, generate_password_hash

from .main_db import get_conn, get_user_by_id
from .rate_limit import check_login_rate_limit, record_login_attempt

bp = Blueprint("account_security", __name__)

MIN_LENGTH, MAX_LENGTH = 10, 128
RESET_MAX_AGE = 30 * 60
GOOGLE_VERIFIED_FOR = 10 * 60
_COMMON = {"password", "password1", "password12", "password123", "1234567890", "12345678910", "qwertyuiop",
           "qwerty1234", "1q2w3e4r5t", "iloveyou12", "letmein123", "welcome123", "admin12345", "autostack",
           "autostack1", "autostack123", "abcdefghij", "0123456789", "1111111111", "passw0rd12", "changeme12"}


# ── Sessions ───────────────────────────────────────────────────────────────

def _fingerprint(password_hash):
    key = (current_app.secret_key or "").encode()
    return hmac.new(key, str(password_hash or "").encode(), hashlib.sha256).hexdigest()[:40]


def stamp_session(user_row):
    """Bind the signed-in session to the account's current password."""
    session["auth_fp"] = _fingerprint(user_row["password_hash"])


def _password_ever_changed(uid):
    conn = get_conn()
    try:
        return conn.execute("SELECT 1 FROM password_events WHERE tenant_id=? LIMIT 1", (int(uid),)).fetchone() is not None
    finally:
        conn.close()


def session_is_current(user_row):
    """False when the password changed after this session signed in (the session is then signed out)."""
    held = session.get("auth_fp")
    current = _fingerprint(user_row["password_hash"])
    if held is None:
        if _password_ever_changed(user_row["id"]):
            return False
        session["auth_fp"] = current                      # a session from before this feature
        return True
    return hmac.compare_digest(str(held), current)


# ── Passwords ──────────────────────────────────────────────────────────────

def password_problem(new, confirm, user):
    """Why this new password is not acceptable, or None."""
    if new != confirm:
        return "The new passwords do not match."
    if len(new) < MIN_LENGTH:
        return f"Use at least {MIN_LENGTH} characters."
    if len(new) > MAX_LENGTH:
        return f"Use at most {MAX_LENGTH} characters."
    lowered = new.lower()
    if len(set(new)) < 4 or lowered in _COMMON:
        return "That password is too easy to guess. Try a longer phrase of a few unrelated words."
    for value in (user.get("username"), (user.get("email") or "").split("@")[0], user.get("business_name")):
        value = (value or "").strip().lower()
        if len(value) >= 4 and value in lowered:
            return "Do not use your username, email or business name in your password."
    if user.get("password_hash") and check_password_hash(user["password_hash"], new):
        return "Choose a password you are not using now."
    return None


def set_password(uid, new, method):
    """Save a new password hash and record the change (never the password). Returns the updated account row."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(new), int(uid)))
        conn.execute("INSERT INTO password_events (tenant_id, method) VALUES (?, ?)", (int(uid), method))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    current_app.logger.info("Password %s for account %s", method, uid)
    return get_user_by_id(int(uid))


def record_password_event(uid, method):
    """For password changes made elsewhere (an administrator setting a shop's password)."""
    conn = get_conn()
    try:
        conn.execute("INSERT INTO password_events (tenant_id, method) VALUES (?, ?)", (int(uid), method))
        conn.commit()
    finally:
        conn.close()


def _own_account():
    """The signed-in person's own account (an administrator's own, also while viewing a shop)."""
    return get_user_by_id(int(current_user.id))


def _google_linked(uid):
    conn = get_conn()
    try:
        return conn.execute("SELECT 1 FROM google_identities WHERE tenant_id=?", (int(uid),)).fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def _google_verified(uid):
    proof = session.get("google_verified") or {}
    return str(proof.get("uid")) == str(uid) and proof.get("until", 0) > time.time()


# ── Account & Security page ────────────────────────────────────────────────

@bp.route("/settings/account")
@login_required
def account():
    user = _own_account()
    conn = get_conn()
    try:
        last = conn.execute("SELECT method, created_at FROM password_events WHERE tenant_id=? ORDER BY id DESC LIMIT 1",
                            (user["id"],)).fetchone()
    finally:
        conn.close()
    from .google_auth import configured
    return render_template("account_security.html", account=user, google_linked=_google_linked(user["id"]),
                           google_enabled=configured(), google_verified=_google_verified(user["id"]),
                           last_change=dict(last) if last else None, min_length=MIN_LENGTH)


@bp.route("/settings/account/password", methods=["POST"])
@login_required
def change_password():
    """Change your own password: current password, new password and confirmation."""
    user = _own_account()
    key = f"reauth:{user['username']}"
    try:
        check_login_rate_limit(key)
    except TooManyRequests:
        flash("Too many incorrect passwords. Wait 15 minutes and try again.", "danger")
        return redirect(url_for("account_security.account"))
    current = request.form.get("current_password", "")
    if not current or len(current) > 1024 or not check_password_hash(user["password_hash"], current):
        record_login_attempt(key, False)
        flash("Password not changed: your current password is incorrect.", "danger")
        return redirect(url_for("account_security.account"))
    record_login_attempt(key, True)
    new = request.form.get("new_password", "")
    problem = password_problem(new, request.form.get("confirm_password", ""), user)
    if problem:
        flash(f"Password not changed: {problem}", "danger")
        return redirect(url_for("account_security.account"))
    stamp_session(set_password(user["id"], new, "changed"))
    flash("Password changed. You stay signed in here; other devices are signed out.", "success")
    return redirect(url_for("account_security.account"), code=303)


@bp.route("/settings/account/verify-google")
@login_required
def verify_google():
    """Re-confirm who you are with the Google account connected to AutoStack, then set a password."""
    from .google_auth import configured
    if not configured() or not _google_linked(current_user.id):
        flash("No Google account is connected to this AutoStack account.", "warning")
        return redirect(url_for("account_security.account"))
    return redirect(url_for("google_auth.start", intent="reauth"))


@bp.route("/settings/account/set-password", methods=["POST"])
@login_required
def set_password_after_google():
    """Set a new password without the current one, within 10 minutes of confirming with Google."""
    user = _own_account()
    if not _google_verified(user["id"]):
        flash("Confirm with Google first (it is valid for 10 minutes).", "warning")
        return redirect(url_for("account_security.account"))
    new = request.form.get("new_password", "")
    problem = password_problem(new, request.form.get("confirm_password", ""), user)
    if problem:
        flash(f"Password not set: {problem}", "danger")
        return redirect(url_for("account_security.account"))
    session.pop("google_verified", None)
    stamp_session(set_password(user["id"], new, "set after Google confirmation"))
    flash("Password set. You can now sign in with it or with Google; other devices are signed out.", "success")
    return redirect(url_for("account_security.account"), code=303)


# ── Forgotten password (email link) ────────────────────────────────────────

def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="autostack-password-reset-v1")


def make_reset_token(user):
    return _serializer().dumps({"u": int(user["id"]), "f": _fingerprint(user["password_hash"])[:20]})


def account_for_reset_token(token):
    """The account a reset link belongs to, or None if it is invalid, expired, used or replaced by a later change."""
    try:
        data = _serializer().loads(token, max_age=RESET_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    user = get_user_by_id(int(data.get("u", 0))) if isinstance(data, dict) else None
    if not user or not user["is_active"] or user["is_admin"]:
        return None
    if not hmac.compare_digest(str(data.get("f", "")), _fingerprint(user["password_hash"])[:20]):
        return None
    return user


def _reset_link(token):
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base:
        base = request.url_root.rstrip("/")
        if base.startswith("http://") and request.host.split(":")[0] not in ("localhost", "127.0.0.1"):
            base = "https://" + base[len("http://"):]
    return base + url_for("account_security.reset_password", token=token)


def _send_reset_email(user):
    from .services.debt_notifier import _via_email
    link = _reset_link(make_reset_token(user))
    message = (f"Someone asked to reset the password for the AutoStack account \"{user['username']}\".\n\n"
               f"To choose a new password, open this link within 30 minutes:\n{link}\n\n"
               "The link works once. If you did not ask for this, ignore this email: your password stays the same.")
    ok, _detail = _via_email(user["id"], {"name": user["username"], "email": user["email"]}, message,
                             subject="Reset your AutoStack password")
    if not ok:
        current_app.logger.warning("Password reset email could not be sent for account %s", user["id"])


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()[:200]
        key = f"reset:{identifier.lower()}"
        try:
            check_login_rate_limit(key)
        except TooManyRequests:
            flash("Too many reset requests. Wait 15 minutes and try again.", "danger")
            return render_template("forgot_password.html")
        record_login_attempt(key, False)                  # every request counts towards the limit
        if identifier:
            conn = get_conn()
            try:
                rows = [dict(r) for r in conn.execute(
                    """SELECT * FROM tenants WHERE is_active=1 AND is_admin=0 AND email<>''
                       AND (username=? OR LOWER(email)=LOWER(?)) ORDER BY id LIMIT 3""", (identifier, identifier))]
            finally:
                conn.close()
            for user in rows:
                _send_reset_email(user)
        # The same answer whether or not an account matched, so the page does not reveal accounts.
        flash("If that matches an AutoStack account with an email address, a reset link has been sent to it. "
              "It works for 30 minutes.", "info")
        return redirect(url_for("account_security.forgot_password"), code=303)
    return render_template("forgot_password.html")


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = account_for_reset_token(token)
    if not user:
        flash("This reset link is invalid, expired or already used. Ask for a new one.", "danger")
        return redirect(url_for("account_security.forgot_password"))
    if request.method == "POST":
        problem = password_problem(request.form.get("new_password", ""), request.form.get("confirm_password", ""),
                                   user)
        if problem:
            flash(f"Password not changed: {problem}", "danger")
            return render_template("reset_password.html", token=token, min_length=MIN_LENGTH)
        set_password(user["id"], request.form["new_password"], "reset by email link")
        session.clear()
        flash("Password changed. Sign in with your new password.", "success")
        return redirect(url_for("auth.login"), code=303)
    return render_template("reset_password.html", token=token, min_length=MIN_LENGTH)
