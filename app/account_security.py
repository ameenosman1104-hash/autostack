"""Account & Security: change or set your own password, and reset a forgotten one by email.

One password per account (the same one used to sign in, cancel a debt and waive a debt). Passwords are hashed with
Werkzeug's generate_password_hash and never stored, shown, emailed or logged in plain text.

Sessions are signed cookies, so each session carries a fingerprint of the account's password hash, taken from the
same hash the password was checked against. Changing the password changes the hash, so every other session stops
working at once, without a server-side session store. Sessions from before this feature carry no fingerprint; they
are accepted (and stamped) only until the account's first recorded password change.

Reset links are random tokens stored only as SHA-256 hashes, valid for 30 minutes, used once and consumed in the
same database transaction that saves the new password. They are emailed only by the platform's own sender
(PLATFORM_SMTP_* settings) and built only from the configured PUBLIC_BASE_URL; without both, email recovery is off.
"""
import hashlib
import hmac
import os
import secrets
import smtplib
import ssl
import time
from email.message import EmailMessage
from urllib.parse import urlsplit

from flask import (Blueprint, current_app, flash, redirect, render_template, request, session, url_for)
from flask_login import current_user, login_required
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
    """Bind the signed-in session to the password hash the sign-in was checked against."""
    session["auth_fp"] = _fingerprint(user_row["password_hash"])


class PasswordChangedElsewhere(ValueError):
    """The password changed between checking it and saving the new one."""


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


def _save_password(conn, uid, new_hash, method):
    """Inside the caller's transaction: new hash, change record, and every outstanding reset link voided."""
    conn.execute("UPDATE password_reset_tokens SET used_at=? WHERE tenant_id=? AND used_at IS NULL",
                 (int(time.time()), int(uid)))
    conn.execute("INSERT INTO password_events (tenant_id, method) VALUES (?, ?)", (int(uid), method))


def set_password(uid, new, method, expected_hash):
    """Replace the password only if it is still the one that was checked (expected_hash). Returns the new account row
    as saved. Raises PasswordChangedElsewhere if another change got there first."""
    new_hash = generate_password_hash(new)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("UPDATE tenants SET password_hash=? WHERE id=? AND password_hash=?",
                           (new_hash, int(uid), expected_hash))
        if cur.rowcount != 1:
            raise PasswordChangedElsewhere("Your password was changed somewhere else. Sign in again.")
        _save_password(conn, uid, new_hash, method)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    current_app.logger.info("Password %s for account %s", method, uid)
    return {"id": int(uid), "password_hash": new_hash}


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
    """Confirmed with Google in this session, for this account, in the last 10 minutes."""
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
    try:
        stamp_session(set_password(user["id"], new, "changed", user["password_hash"]))
    except PasswordChangedElsewhere as exc:
        flash(f"Password not changed: {exc}", "danger")
        return redirect(url_for("auth.login"))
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
    try:
        stamp_session(set_password(user["id"], new, "set after Google confirmation", user["password_hash"]))
    except PasswordChangedElsewhere as exc:
        flash(f"Password not set: {exc}", "danger")
        return redirect(url_for("auth.login"))
    flash("Password set. You can now sign in with it or with Google; other devices are signed out.", "success")
    return redirect(url_for("account_security.account"), code=303)


# ── Forgotten password (email link) ────────────────────────────────────────

def recovery_config():
    """The platform email sender and trusted site address, or None when email recovery is off."""
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    parts = urlsplit(base)
    trusted = (parts.scheme == "https" and parts.hostname and not parts.path and not parts.query) or \
              (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1") and not parts.path)
    host = os.environ.get("PLATFORM_SMTP_HOST", "").strip()
    sender = os.environ.get("PLATFORM_EMAIL_FROM", "").strip()
    if not (trusted and host and sender):
        return None
    try:
        port = int(os.environ.get("PLATFORM_SMTP_PORT", "587") or 587)
    except ValueError:
        return None
    return {"base": base, "host": host, "port": port, "sender": sender,
            "username": os.environ.get("PLATFORM_SMTP_USERNAME", "").strip(),
            "password": os.environ.get("PLATFORM_SMTP_PASSWORD", "")}


def _send_platform_email(config, to, subject, body):
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = subject, config["sender"], to
    message.set_content(body)
    context = ssl.create_default_context()
    if config["port"] == 465:
        server = smtplib.SMTP_SSL(config["host"], 465, context=context, timeout=15)
    else:
        server = smtplib.SMTP(config["host"], config["port"], timeout=15)
        server.starttls(context=context)
    with server:
        if config["username"]:
            server.login(config["username"], config["password"])
        server.send_message(message)


def _token_hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def create_reset_token(uid):
    """A new random reset token. Only its hash is stored."""
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM password_reset_tokens WHERE expires_at < ?", (now - 86400,))
        conn.execute("INSERT INTO password_reset_tokens (tenant_id, token_hash, created_at, expires_at) "
                     "VALUES (?, ?, ?, ?)", (int(uid), _token_hash(token), now, now + RESET_MAX_AGE))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return token


def account_for_reset_token(token):
    """The account an unused, unexpired reset token belongs to, or None. Does not use the token up."""
    conn = get_conn()
    try:
        row = conn.execute("""SELECT t.* FROM password_reset_tokens r JOIN tenants t ON t.id = r.tenant_id
                              WHERE r.token_hash=? AND r.used_at IS NULL AND r.expires_at > ?
                              AND t.is_active=1 AND t.is_admin=0""", (_token_hash(token), int(time.time()))).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def reset_with_token(token, new):
    """Use the token and save the new password in one transaction. False if the token was already used or expired
    (for example by a second submission at the same moment)."""
    new_hash = generate_password_hash(new)
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT r.tenant_id FROM password_reset_tokens r JOIN tenants t ON t.id = r.tenant_id
                              WHERE r.token_hash=? AND r.used_at IS NULL AND r.expires_at > ?
                              AND t.is_active=1 AND t.is_admin=0""", (_token_hash(token), int(time.time()))).fetchone()
        if not row:
            conn.rollback()
            return False
        uid = row["tenant_id"]
        conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (new_hash, uid))
        _save_password(conn, uid, new_hash, "reset by email link")   # uses up this token and voids the others
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    current_app.logger.info("Password reset by email link for account %s", uid)
    return True


def _send_reset_email(config, user):
    link = config["base"] + url_for("account_security.reset_password", token=create_reset_token(user["id"]))
    body = (f"Someone asked to reset the password for the AutoStack account \"{user['username']}\".\n\n"
            f"To choose a new password, open this link within 30 minutes:\n{link}\n\n"
            "The link works once. If you did not ask for this, ignore this email: your password stays the same.")
    try:
        _send_platform_email(config, user["email"], "Reset your AutoStack password", body)
    except Exception:
        current_app.logger.warning("Password reset email could not be sent for account %s", user["id"])


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    config = recovery_config()
    if config is None:
        return render_template("forgot_password.html", recovery_enabled=False)
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()[:200]
        key = f"reset:{identifier.lower()}"
        try:
            check_login_rate_limit(key)
        except TooManyRequests:
            flash("Too many reset requests. Wait 15 minutes and try again.", "danger")
            return render_template("forgot_password.html", recovery_enabled=True)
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
                _send_reset_email(config, user)
        # The same answer whether or not an account matched, so the page does not reveal accounts.
        flash("If that matches an AutoStack account with an email address, a reset link has been sent to it. "
              "It works for 30 minutes.", "info")
        return redirect(url_for("account_security.forgot_password"), code=303)
    return render_template("forgot_password.html", recovery_enabled=True)


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = account_for_reset_token(token)
    if not user:
        flash("This reset link is invalid, expired or already used. Ask for a new one.", "danger")
        return redirect(url_for("account_security.forgot_password"))
    if request.method == "POST":
        new = request.form.get("new_password", "")
        problem = password_problem(new, request.form.get("confirm_password", ""), user)
        if problem:
            flash(f"Password not changed: {problem}", "danger")
            return render_template("reset_password.html", token=token, min_length=MIN_LENGTH)
        if not reset_with_token(token, new):
            flash("This reset link is invalid, expired or already used. Ask for a new one.", "danger")
            return redirect(url_for("account_security.forgot_password"))
        session.clear()
        flash("Password changed. Sign in with your new password.", "success")
        return redirect(url_for("auth.login"), code=303)
    return render_template("reset_password.html", token=token, min_length=MIN_LENGTH)
