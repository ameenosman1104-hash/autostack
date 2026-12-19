"""One place that sends email and WhatsApp for the shop, and says clearly what happened.

Every send returns an outcome with one of three statuses:
- "accepted": the provider (Gmail, the email server or CallMeBot) took the message. None of these providers tells us
  whether it was delivered, so AutoStack never claims delivery.
- "failed": the provider definitely did not take it (not set up, wrong password, refused). Safe to try again.
- "uncertain": the connection broke after the message was handed over, so it may or may not have gone. Callers must
  not send it again automatically, to avoid duplicates.

Email goes through the shop's connected Gmail account when there is one, otherwise through the SMTP settings.
Business WhatsApp goes only to the shop's own WhatsApp number through CallMeBot. Secrets (passwords, tokens, API keys)
are never put in a message, result or log.
"""
import base64
import calendar
import re
import smtplib
import socket
import ssl
import time
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from app.tenant_db import get_setting

ACCEPTED, FAILED, UNCERTAIN = "accepted", "failed", "uncertain"
WHATSAPP_LIMIT = 3000   # CallMeBot sends the text in the request address, which must stay short
SMTP_AUTH_FAILED = "Gmail auth failed — check App Password in Settings."


def outcome(status, message, provider=""):
    return {"status": status, "ok": status == ACCEPTED, "message": message, "provider": provider}


# ── Email ────────────────────────────────────────────────────────────────────

def gmail_address(tid):
    """The connected Gmail account, or None."""
    try:
        from app.gmail_oauth import get_authorized_email
        return get_authorized_email(tid) or None
    except Exception:
        return None


def email_provider(tid):
    return "gmail" if gmail_address(tid) else "smtp"


def email_provider_name(tid):
    address = gmail_address(tid)
    return f"Gmail ({address})" if address else "Email server (SMTP)"


def email_sender_problem(tid):
    """Why this shop cannot send email at all, or None."""
    if gmail_address(tid):
        return None
    if not get_setting(tid, "email_sender", ""):
        return "Sender email not configured in Settings. Connect Gmail or fill in the SMTP settings."
    if not get_setting(tid, "email_password", ""):
        return "Email password not configured in Settings. Connect Gmail or add the App Password."
    return None


def _mime(sender, to, subject, text, pdf_bytes=None, pdf_name=None):
    msg = MIMEMultipart("mixed")
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    msg.attach(MIMEText(text, "plain", "utf-8"))
    if pdf_bytes:
        part = MIMEApplication(pdf_bytes, _subtype="pdf")
        part.add_header("Content-Disposition", "attachment", filename=pdf_name or "alert.pdf")
        msg.attach(part)
    return msg


def _summary(accepted, failed, uncertain, provider_label):
    """One outcome for several recipients. Any doubt makes the whole send uncertain, so nobody gets it twice."""
    parts = []
    if accepted:
        parts.append(f"Accepted by {provider_label} for {', '.join(accepted)}")
    if failed:
        parts.append("Not sent to " + "; ".join(f"{to} ({why})" for to, why in failed))
    if uncertain:
        parts.append("Not sure if it reached " + "; ".join(f"{to} ({why})" for to, why in uncertain))
    message = ". ".join(parts) + "."
    if uncertain or (accepted and failed):
        return outcome(UNCERTAIN, message + " Check before sending again.", provider_label)
    if failed:
        return outcome(FAILED, message, provider_label)
    return outcome(ACCEPTED, message, provider_label)


def smtp_send(tid, recipients, subject, text, pdf_bytes=None, pdf_name=None):
    """Send through the shop's SMTP settings with a verified TLS connection."""
    host = get_setting(tid, "email_smtp_host", "smtp.gmail.com") or "smtp.gmail.com"
    try:
        port = int(get_setting(tid, "email_smtp_port", "587") or 587)
    except ValueError:
        return outcome(FAILED, "The SMTP port in Settings is not a number.", "smtp")
    sender = get_setting(tid, "email_sender", "")
    password = get_setting(tid, "email_password", "")
    if not sender or not password:
        return outcome(FAILED, email_sender_problem(tid) or "Email is not set up in Settings.", "smtp")
    try:                                               # nothing has been handed over yet: any error is a failure
        context = ssl.create_default_context()
        server = smtplib.SMTP(host, port, timeout=15)
        server.starttls(context=context)
        server.login(sender, password)
    except smtplib.SMTPAuthenticationError:
        return outcome(FAILED, SMTP_AUTH_FAILED, "smtp")
    except Exception as exc:
        return outcome(FAILED, f"Could not connect to the email server ({type(exc).__name__}).", "smtp")
    accepted, failed, uncertain = [], [], []
    for index, to in enumerate(recipients):
        try:
            server.sendmail(sender, to, _mime(sender, to, subject, text, pdf_bytes, pdf_name).as_string())
            accepted.append(to)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
            failed.append((to, f"refused by the email server: {type(exc).__name__}"))
        except Exception as exc:                       # the connection broke mid-send: it may have gone
            uncertain.append((to, f"connection lost: {type(exc).__name__}"))
            failed += [(rest, "not tried after the connection was lost") for rest in recipients[index + 1:]]
            break
    try:
        server.quit()
    except Exception:
        pass
    return _summary(accepted, failed, uncertain, "the email server")


def _gmail_credentials(tid):
    """Gmail credentials, renewed with the refresh token when expired. Returns (credentials, problem). A problem means
    nothing was handed to Gmail."""
    from flask import current_app
    from app.gmail_oauth import GMAIL_SEND, get_gmail_token, update_access_token
    token = get_gmail_token(tid)
    if not token or not token.get("access_token"):
        return None, "Gmail is not connected. Connect Gmail in Settings."
    from google.oauth2.credentials import Credentials
    creds = Credentials(token=token["access_token"], refresh_token=token.get("refresh_token"),
                        token_uri="https://oauth2.googleapis.com/token", scopes=[GMAIL_SEND],
                        client_id=current_app.config.get("GMAIL_CLIENT_ID"),
                        client_secret=current_app.config.get("GMAIL_CLIENT_SECRET"))
    if token.get("expires_at") and token["expires_at"] > int(time.time()) + 60:
        return creds, None
    if not token.get("refresh_token"):
        return None, "Gmail access has expired. Reconnect Gmail in Settings."
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    try:
        creds.refresh(Request())
    except RefreshError:
        return None, "Gmail access was removed or has expired. Reconnect Gmail in Settings."
    except Exception:
        return None, "Could not reach Google to renew Gmail access. Try again later."
    expires_at = int(calendar.timegm(creds.expiry.utctimetuple())) if creds.expiry else int(time.time()) + 3600
    new_refresh = creds.refresh_token if creds.refresh_token != token.get("refresh_token") else None
    update_access_token(tid, token["authorized_email"], creds.token, new_refresh, expires_at)
    return creds, None


def gmail_send_raw(creds, raw):
    """Hand one raw message to the Gmail API. Separate so tests can replace it."""
    from googleapiclient.discovery import build
    build("gmail", "v1", credentials=creds, cache_discovery=False).users().messages().send(
        userId="me", body={"raw": raw}).execute()


def gmail_send(tid, recipients, subject, text, pdf_bytes=None, pdf_name=None):
    sender = gmail_address(tid)
    label = f"Gmail ({sender})"
    try:
        creds, problem = _gmail_credentials(tid)
    except ImportError:
        return outcome(FAILED, "The Gmail sending library is not installed.", label)
    if problem:
        return outcome(FAILED, problem, label)
    accepted, failed, uncertain = [], [], []
    for index, to in enumerate(recipients):
        raw = base64.urlsafe_b64encode(_mime(sender, to, subject, text, pdf_bytes, pdf_name).as_bytes()).decode()
        try:
            gmail_send_raw(creds, raw)
            accepted.append(to)
        except Exception as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            try:
                status = int(status) if status is not None else None
            except (TypeError, ValueError):
                status = None
            if status is not None and status < 500:   # Gmail answered and refused: definitely not sent
                why = {401: "Gmail access expired, reconnect Gmail in Settings",
                       403: "Gmail refused permission, reconnect Gmail in Settings"}.get(status, f"Gmail error {status}")
                failed.append((to, why))
                continue
            uncertain.append((to, f"no clear answer from Gmail: {type(exc).__name__}"))
            failed += [(rest, "not tried after the connection problem") for rest in recipients[index + 1:]]
            break
    return _summary(accepted, failed, uncertain, label)


def send_email(tid, recipients, subject, text, pdf_bytes=None, pdf_name=None):
    """Send to each recipient through Gmail when connected, otherwise SMTP."""
    recipients = [r for r in (recipients or []) if r]
    if not recipients:
        return outcome(FAILED, "No email address to send to.", email_provider(tid))
    if gmail_address(tid):
        return gmail_send(tid, recipients, subject, text, pdf_bytes, pdf_name)
    return smtp_send(tid, recipients, subject, text, pdf_bytes, pdf_name)


# ── WhatsApp (the shop's own number, through CallMeBot) ─────────────────────

def whatsapp_phone(tid):
    return re.sub(r"\D", "", get_setting(tid, "whatsapp_number", ""))


def whatsapp_problem(tid):
    """Why business WhatsApp alerts cannot be sent, or None when Settings has everything needed."""
    phone = whatsapp_phone(tid)
    if not phone:
        return "WhatsApp is not set up: add your WhatsApp number (with country code) in Settings."
    if not (8 <= len(phone) <= 15):
        return "WhatsApp is not set up: the WhatsApp number in Settings is not a valid number with country code."
    if not get_setting(tid, "callmebot_api_key", "").strip():
        return ("WhatsApp is not set up: add the CallMeBot API key for this number in Settings "
                "(CallMeBot sends it to you on WhatsApp after you allow it).")
    return None


def send_business_whatsapp(tid, message):
    """Send to the shop's own WhatsApp number. Accepted only when CallMeBot says it took the message."""
    problem = whatsapp_problem(tid)
    if problem:
        return outcome(FAILED, problem, "callmebot")
    api_key = get_setting(tid, "callmebot_api_key", "").strip()
    if len(message) > WHATSAPP_LIMIT:
        message = message[:WHATSAPP_LIMIT - 40].rstrip() + "\n… (shortened; see email for the full alert)"
    import requests
    try:
        resp = requests.get("https://api.callmebot.com/whatsapp.php",
                            params={"phone": whatsapp_phone(tid), "text": message, "apikey": api_key}, timeout=20)
    except requests.exceptions.ReadTimeout:
        return outcome(UNCERTAIN, "CallMeBot did not answer in time, so it may or may not have sent the message. "
                                  "Check WhatsApp before sending again.", "callmebot")
    except (socket.timeout, TimeoutError):
        return outcome(UNCERTAIN, "CallMeBot did not answer in time, so it may or may not have sent the message. "
                                  "Check WhatsApp before sending again.", "callmebot")
    except Exception as exc:
        return outcome(FAILED, f"WhatsApp could not reach CallMeBot ({type(exc).__name__}). Try again.", "callmebot")
    text = re.sub(r"<[^>]+>", " ", resp.text or "")
    text = " ".join(text.replace(api_key, "***").split())
    lowered = text.lower()
    if resp.status_code == 200 and ("message queued" in lowered or "message sent" in lowered) and "error" not in lowered:
        return outcome(ACCEPTED, "WhatsApp accepted by CallMeBot", "callmebot")
    if "apikey" in lowered and ("invalid" in lowered or "not" in lowered):
        return outcome(FAILED, "CallMeBot rejected the API key. Check the CallMeBot API key and WhatsApp number in "
                               "Settings.", "callmebot")
    return outcome(FAILED, f"CallMeBot did not accept the message (HTTP {resp.status_code}): {text[:160] or 'no reply'}",
                   "callmebot")


# ── WhatsApp links for a person to send by hand ─────────────────────────────

def whatsapp_link_number(phone):
    """International digits for a wa.me link. A South African number starting with 0 gets the 27 country code."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 10:
        digits = "27" + digits[1:]
    return digits if 8 <= len(digits) <= 15 else None


def whatsapp_link(phone, text):
    from urllib.parse import quote
    number = whatsapp_link_number(phone)
    return f"https://wa.me/{number}?text={quote(text)}" if number else None
