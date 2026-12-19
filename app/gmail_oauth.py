"""Gmail connection for sending shop email (alerts and debtor reminders) without an SMTP password.

Separate from Google sign-in: its own OAuth client settings (GMAIL_*), its own consent and its own encrypted storage.
Signing in with Google never grants Gmail access, and connecting Gmail never signs anyone in.

- Permission asked: send email only (gmail.send), plus the account's email address. No reading or deleting mail.
- Offline access is requested so Google returns a refresh token; access is renewed automatically. When Google renews
  access without a new refresh token, the saved one is kept.
- One connection per shop, stored in that shop's own database with the tokens encrypted. A new connection replaces
  the old one in a single transaction, and only after Google has confirmed the new one completely, so a failed or
  cancelled reconnection leaves a working connection as it was.
- Connecting or disconnecting clears the shop's last successful test email, so automatic sending pauses until the
  account now in use has been tested.
"""
import os
import time
from urllib.parse import urlsplit

from flask import Blueprint, current_app, flash, jsonify, redirect, request, session, url_for
from flask_login import current_user, login_required

bp = Blueprint("gmail_oauth", __name__)

GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
SCOPES = f"{GMAIL_SEND} https://www.googleapis.com/auth/userinfo.email openid"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
STATE_SECONDS = 600
NOTHING_CHANGED = "Nothing was changed."


class ConnectError(ValueError):
    """A plain-English reason the connection was not saved."""


def configured():
    """Check if Gmail OAuth is configured in environment."""
    return all(current_app.config.get(k) for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REDIRECT_URI"))


def init_gmail_oauth(app):
    """Initialize Gmail OAuth client."""
    for key in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REDIRECT_URI"):
        app.config[key] = os.environ.get(key, "")

    from authlib.integrations.flask_client import OAuth
    oauth = OAuth(app)

    if app.config.get("GMAIL_CLIENT_ID"):
        oauth.register(
            "gmail",
            client_id=app.config["GMAIL_CLIENT_ID"],
            client_secret=app.config["GMAIL_CLIENT_SECRET"],
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": SCOPES, "code_challenge_method": "S256"},
            # Sent on the link to Google: offline gives a refresh token, consent makes Google return one every time.
            authorize_params={"access_type": "offline", "prompt": "consent"},
        )

    app.extensions["autostack_gmail_oauth"] = oauth
    app.register_blueprint(bp)
    app.context_processor(lambda: {"gmail_oauth_enabled": configured()})


def provider():
    """Get Gmail OAuth provider."""
    return current_app.extensions.get("autostack_gmail_oauth", {}).gmail if configured() else None


# ── Storage (the shop's own database, tokens encrypted) ────────────────────

def get_gmail_token(tid):
    """The shop's connection with decrypted tokens, or None."""
    from .credential_store import decrypt_value
    from .tenant_db import get_conn

    conn = get_conn(tid)
    try:
        row = conn.execute("""SELECT authorized_email, access_token, refresh_token, expires_at
                              FROM gmail_oauth_tokens ORDER BY id DESC LIMIT 1""").fetchone()
        if not row:
            return None
        return {"authorized_email": row[0], "access_token": decrypt_value(row[1]),
                "refresh_token": decrypt_value(row[2]) if row[2] else None, "expires_at": row[3]}
    except Exception:
        return None
    finally:
        conn.close()


def gmail_token_refresh(tid):
    saved = get_gmail_token(tid)
    return saved["refresh_token"] if saved else None


def _expires_at(expires_in):
    try:
        return int(time.time()) + int(expires_in) if expires_in else None
    except (TypeError, ValueError):
        return None


def save_gmail_token(tid, authorized_email, access_token, refresh_token, expires_in):
    """Make this the shop's only connection, in one transaction. Without a new refresh token, the saved one for the
    same account is kept."""
    from .credential_store import encrypt_value
    from .tenant_db import get_conn

    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if not refresh_token:
            row = conn.execute("SELECT refresh_token FROM gmail_oauth_tokens WHERE lower(authorized_email)=lower(?)",
                               (authorized_email,)).fetchone()
            kept = row[0] if row and row[0] else None
        conn.execute("DELETE FROM gmail_oauth_tokens")
        conn.execute("""INSERT INTO gmail_oauth_tokens (authorized_email, access_token, refresh_token, expires_at,
                        updated_at) VALUES (?, ?, ?, ?, datetime('now'))""",
                     (authorized_email, encrypt_value(access_token),
                      encrypt_value(refresh_token) if refresh_token else kept, _expires_at(expires_in)))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_access_token(tid, authorized_email, access_token, refresh_token, expires_at):
    """Save renewed access for the account that is still connected. Keeps the refresh token unless Google sent a
    new one, and does nothing if the shop connected another account in the meantime."""
    from .credential_store import encrypt_value
    from .tenant_db import get_conn

    conn = get_conn(tid)
    try:
        conn.execute("""UPDATE gmail_oauth_tokens SET access_token=?, refresh_token=COALESCE(?, refresh_token),
                        expires_at=?, updated_at=datetime('now') WHERE authorized_email=?""",
                     (encrypt_value(access_token), encrypt_value(refresh_token) if refresh_token else None,
                      expires_at, authorized_email))
        conn.commit()
    finally:
        conn.close()


def delete_gmail_token(tid):
    """Remove the shop's connection. Raises if it could not be removed."""
    from .tenant_db import get_conn

    conn = get_conn(tid)
    try:
        conn.execute("DELETE FROM gmail_oauth_tokens")
        conn.commit()
    finally:
        conn.close()


def get_authorized_email(tid):
    """Get the authorized Gmail email address for a tenant."""
    from .tenant_db import get_conn

    conn = get_conn(tid)
    try:
        row = conn.execute("SELECT authorized_email FROM gmail_oauth_tokens ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def has_gmail_token(tid):
    """Check if a tenant has Gmail OAuth connected."""
    return bool(get_authorized_email(tid))


def revoke(token):
    """Ask Google to cancel a token. Best effort: the local connection is removed whatever Google answers."""
    if not token:
        return False
    try:
        import requests
        return requests.post(REVOKE_URL, data={"token": token}, timeout=5).status_code == 200
    except Exception:
        return False


def _forget_test(tid):
    from .services.auto_notifications import forget_email_test
    forget_email_test(tid)


# ── Routes ──────────────────────────────────────────────────────────────────

@bp.route("/settings/gmail-oauth/start")
@login_required
def start_oauth():
    """Start Gmail OAuth flow."""
    if not configured():
        flash("Gmail OAuth is not configured.", "danger")
        return redirect(url_for("settings.index"))
    if session.get("impersonate_id"):
        flash("Gmail can only be connected by the shop owner, not while viewing a shop as admin.", "warning")
        return redirect(url_for("settings.index"))

    tid = current_user.tenant_id
    uri = current_app.config["GMAIL_REDIRECT_URI"]
    parsed = urlsplit(uri)

    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1")):
        flash("Gmail OAuth configuration error.", "danger")
        return redirect(url_for("settings.index"))

    # Which shop and user started it; checked again in the callback together with Authlib's state and nonce.
    session["gmail_oauth_tid"] = tid
    session["gmail_oauth_uid"] = current_user.id
    session["gmail_oauth_state_time"] = time.time()

    try:
        return provider().authorize_redirect(uri)
    except Exception as e:
        current_app.logger.warning(f"Gmail OAuth start failed: {type(e).__name__}")
        flash("Gmail OAuth connection failed. Please try again.", "danger")
        return redirect(url_for("settings.index"))


def _confirmed_connection():
    """Check everything about Google's answer before anything is saved. Returns (tid, email, token)."""
    started = session.pop("gmail_oauth_state_time", 0)
    tid = session.pop("gmail_oauth_tid", None)
    uid = session.pop("gmail_oauth_uid", None)
    if request.args.get("error"):
        raise ConnectError("Gmail was not connected: permission was not given on Google's page.")
    if not tid or time.time() - started > STATE_SECONDS:
        raise ConnectError("The Gmail connection took too long or was not started here. Please try again.")
    if (not current_user.is_authenticated or current_user.tenant_id != tid or current_user.id != uid
            or session.get("impersonate_id")):
        raise ConnectError("You were signed out or switched account while connecting Gmail. Please try again.")
    try:
        token = provider().authorize_access_token()    # checks Authlib's state, PKCE and the ID token's nonce
    except Exception as e:
        current_app.logger.warning(f"Gmail OAuth callback error: {type(e).__name__}")
        raise ConnectError("Google did not confirm the connection. Please try again.")
    if not token or not token.get("access_token"):
        raise ConnectError("Google did not confirm the connection. Please try again.")
    if GMAIL_SEND not in str(token.get("scope", "")).split():
        raise ConnectError("Google did not give permission to send email. On Google's page, tick the box to send "
                           "email on your behalf, then try again.")
    info = token.get("userinfo") or {}
    email = str(info.get("email") or "").strip()
    if not email or info.get("email_verified") is False:
        raise ConnectError("Google did not confirm the Gmail address. Please try again.")
    if not token.get("refresh_token"):
        saved = get_gmail_token(tid)
        if not (saved and saved["refresh_token"] and saved["authorized_email"].lower() == email.lower()):
            raise ConnectError("Google did not give lasting access, so automatic emails would stop within an hour. "
                               "Please try again.")
    return tid, email, token


@bp.route("/settings/gmail-oauth/callback")
def gmail_callback():
    """Gmail OAuth callback."""
    if not configured():
        flash("Gmail OAuth is not configured.", "danger")
        return redirect(url_for("auth.login"))
    try:
        tid, email, token = _confirmed_connection()
    except ConnectError as e:
        flash(f"{e} {NOTHING_CHANGED}", "danger")
        return redirect(url_for("settings.index") if current_user.is_authenticated else url_for("auth.login"))

    previous = get_gmail_token(tid)
    try:
        save_gmail_token(tid, email, token["access_token"], token.get("refresh_token"), token.get("expires_in"))
    except Exception as e:
        current_app.logger.warning(f"Gmail token save failed: {type(e).__name__}")
        flash(f"Gmail could not be saved. {NOTHING_CHANGED}", "danger")
        return redirect(url_for("settings.index"))
    _forget_test(tid)
    still_used = token.get("refresh_token") or gmail_token_refresh(tid)   # kept for the same account
    if previous and previous.get("refresh_token") and previous["refresh_token"] != still_used:
        revoke(previous["refresh_token"])               # the replaced connection no longer has access
    flash(f"Gmail connected: {email}. Send a test email before automatic sending can run.", "success")
    return redirect(url_for("settings.index"))


@bp.route("/settings/gmail-oauth/disconnect", methods=["POST"])
@login_required
def disconnect():
    """Disconnect Gmail OAuth."""
    tid = current_user.tenant_id
    previous = get_gmail_token(tid)
    try:
        delete_gmail_token(tid)
    except Exception as e:
        current_app.logger.warning(f"Gmail disconnect failed: {type(e).__name__}")
        flash("Failed to disconnect Gmail. Please try again.", "danger")
        return redirect(url_for("settings.index"))
    _forget_test(tid)
    if previous:
        revoke(previous.get("refresh_token") or previous.get("access_token"))
    flash("Gmail disconnected. Automatic sending is paused until a test email succeeds with the email account now "
          "in use.", "success")
    return redirect(url_for("settings.index"))


@bp.route("/settings/gmail-oauth/status")
@login_required
def status():
    """Get Gmail OAuth connection status."""
    tid = current_user.tenant_id
    email = get_authorized_email(tid)
    return jsonify({"connected": bool(email), "email": email})
