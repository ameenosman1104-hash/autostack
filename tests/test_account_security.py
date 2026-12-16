"""Account & Security: change your own password, set one after confirming with Google, reset a forgotten one by an
emailed link. One password per account: it signs in and confirms debt cancellations and waivers. A change signs out
other sessions and voids outstanding reset links. Passwords are never shown, emailed or logged."""
import logging
import re
from uuid import uuid4

import pytest

from app import create_app
from app.main_db import create_tenant, get_conn as main_conn, get_user_by_id, update_tenant
from app.tenant_db import add_debtor, get_debtor, init_tenant_db

OLD = "old-password-for-tests"
NEW = "brave kettle orbit lantern"


def _token(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)


@pytest.fixture
def app():
    app = create_app()
    app.config.update(TESTING=True)
    return app


@pytest.fixture
def account():
    username = "sec_" + uuid4().hex[:10]
    tid, err = create_tenant("Lantern Tyres", username, f"{username}@example.com", OLD)
    assert not err
    init_tenant_db(tid)
    return {"tid": tid, "username": username, "email": f"{username}@example.com"}


def sign_in(app, username, password):
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    response = client.post("/login", data={"username": username, "password": password, "csrf_token": _token(page)},
                           follow_redirects=True)
    meta = re.search(r'name="csrf-token" content="([^"]+)"', response.get_data(as_text=True))
    if meta:
        client.environ_base["HTTP_X_CSRFTOKEN"] = meta.group(1)
    return client, response


def signed_in(client):
    response = client.get("/settings/account")
    return response.status_code == 200


def change(client, current=OLD, new=NEW, confirm=None, **extra):
    data = {"current_password": current, "new_password": new, "confirm_password": new if confirm is None else confirm}
    data.update(extra)
    return client.post("/settings/account/password", data=data, follow_redirects=True).get_data(as_text=True)


def hash_of(tid):
    return get_user_by_id(tid)["password_hash"]


# ── Page ──────────────────────────────────────────────────────────────────

def test_settings_links_to_account_and_security(app, account):
    client, _ = sign_in(app, account["username"], OLD)
    assert 'id="accountSecurityCard"' in client.get("/settings/").get_data(as_text=True)
    page = client.get("/settings/account").get_data(as_text=True)
    assert account["username"] in page and 'id="changePasswordForm"' in page
    assert 'id="confirmWithGoogle"' not in page                       # no Google account connected
    assert OLD not in page


# ── Changing a password ───────────────────────────────────────────────────

def test_changing_the_password_and_using_it_everywhere(app, account):
    tid = account["tid"]
    other_device, _ = sign_in(app, account["username"], OLD)
    client, _ = sign_in(app, account["username"], OLD)
    page = change(client)
    assert "Password changed" in page
    assert signed_in(client)                                         # this session stays signed in
    assert not signed_in(other_device)                               # every other session is signed out
    assert sign_in(app, account["username"], OLD)[1].request.path == "/login"
    fresh, response = sign_in(app, account["username"], NEW)
    assert response.request.path != "/login" and signed_in(fresh)

    did = add_debtor(tid, "Cancel Me", "", "", 100, "2026-12-01", "email", 28, "")
    fresh.post(f"/debtors/{did}/cancel", data={"reason": "Captured twice", "password": OLD, "confirm": "1"})
    assert get_debtor(tid, did)["status"] != "CANCELLED"             # the old password no longer authorises
    fresh.post(f"/debtors/{did}/cancel", data={"reason": "Captured twice", "password": NEW, "confirm": "1"})
    assert get_debtor(tid, did)["status"] == "CANCELLED"
    other = add_debtor(tid, "Waive Me", "", "", 100, "2026-12-01", "email", 28, "")
    fresh.post(f"/debtors/{other}/waive", data={"amount": "100", "waiver_type": "discount", "reason": "Goodwill",
                                                "password": NEW, "confirm": "1", "request_key": uuid4().hex})
    assert get_debtor(tid, other)["status"] == "WRITTEN_OFF"


@pytest.mark.parametrize("change_args, message", [
    ({"current": "wrong-password"}, "current password is incorrect"),
    ({"current": ""}, "current password is incorrect"),
    ({"confirm": "something else entirely"}, "do not match"),
    ({"new": "short1", "confirm": "short1"}, "at least 10 characters"),
    ({"new": "password123", "confirm": "password123"}, "too easy to guess"),
    ({"new": "aaaaaaaaaaaa", "confirm": "aaaaaaaaaaaa"}, "too easy to guess"),
    ({"new": "x" * 129, "confirm": "x" * 129}, "at most 128"),
    ({"new": OLD, "confirm": OLD}, "not using now"),
])
def test_refused_changes_keep_the_old_password(app, account, change_args, message):
    client, _ = sign_in(app, account["username"], OLD)
    before = hash_of(account["tid"])
    assert message in change(client, **change_args)
    assert hash_of(account["tid"]) == before and signed_in(client)


def test_the_username_cannot_be_in_the_password(app, account):
    client, _ = sign_in(app, account["username"], OLD)
    weak = account["username"] + "-garden"
    assert "Do not use your username" in change(client, new=weak)


def test_wrong_current_passwords_are_rate_limited(app, account):
    client, _ = sign_in(app, account["username"], OLD)
    for _ in range(5):
        change(client, current="wrong-password")
    assert "Too many incorrect passwords" in change(client)          # even the right one waits now
    assert sign_in(app, account["username"], NEW)[1].request.path == "/login"     # nothing was changed


def test_csrf_and_sign_in_are_required(app, account):
    anonymous = app.test_client()
    assert anonymous.post("/settings/account/password", data={"current_password": OLD}).status_code == 400
    response = anonymous.get("/settings/account")
    assert response.status_code == 302 and "/login" in response.headers["Location"]
    client, _ = sign_in(app, account["username"], OLD)
    client.environ_base.pop("HTTP_X_CSRFTOKEN", None)
    assert client.post("/settings/account/password", data={"current_password": OLD, "new_password": NEW,
                                                           "confirm_password": NEW}).status_code == 400


def test_only_your_own_password_can_change(app, account):
    victim_name = "victim_" + uuid4().hex[:8]
    victim, _ = create_tenant("Other Shop", victim_name, "", "victim-password-1")
    before = hash_of(victim)
    client, _ = sign_in(app, account["username"], OLD)
    change(client, user_id=str(victim), username=victim_name, tenant_id=str(victim))
    assert hash_of(victim) == before
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"


def test_passwords_are_hashed_and_never_logged(app, account, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    client, _ = sign_in(app, account["username"], OLD)
    change(client)
    stored = hash_of(account["tid"])
    assert NEW not in stored and stored.startswith(("scrypt:", "pbkdf2:"))
    out = capsys.readouterr()
    assert NEW not in caplog.text + out.out + out.err and OLD not in caplog.text + out.out + out.err


# ── Sessions from before this feature, administrator resets ───────────────

def test_old_sessions_last_only_until_the_first_password_change(app, account):
    legacy = app.test_client()
    with legacy.session_transaction() as s:
        s["_user_id"] = str(account["tid"]); s["_fresh"] = True       # no password fingerprint
    assert signed_in(legacy)
    update_tenant(account["tid"], password=NEW)                       # an administrator sets a new password
    assert not signed_in(legacy)
    unstamped = app.test_client()
    with unstamped.session_transaction() as s:
        s["_user_id"] = str(account["tid"]); s["_fresh"] = True
    assert not signed_in(unstamped)                                   # once changed, unstamped sessions are refused


# ── Google accounts ───────────────────────────────────────────────────────

def _link_google(tid, subject):
    conn = main_conn()
    conn.execute("INSERT INTO google_identities (subject, tenant_id) VALUES (?, ?)", (subject, tid))
    conn.commit(); conn.close()


@pytest.fixture
def google(app, monkeypatch):
    from app import google_auth
    app.config.update(GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret",
                      GOOGLE_REDIRECT_URI="http://localhost/auth/google/callback")
    identity = {"sub": None}

    class FakeGoogle:
        def authorize_redirect(self, uri, **kwargs):
            from flask import redirect
            return redirect(uri)

        def authorize_access_token(self):
            return {"id_token": "signed", "userinfo": {"sub": identity["sub"], "email": "owner@gmail.com",
                                                       "email_verified": True}}
    monkeypatch.setattr(google_auth, "provider", lambda: FakeGoogle())
    return identity


def test_a_google_user_sets_a_password_after_confirming_with_google(app, account, google):
    tid = account["tid"]
    _link_google(tid, "google-sub-owner")
    client, _ = sign_in(app, account["username"], OLD)
    page = client.get("/settings/account").get_data(as_text=True)
    assert 'id="confirmWithGoogle"' in page and 'id="setPasswordForm"' not in page

    before = hash_of(tid)
    refused = client.post("/settings/account/set-password", data={"new_password": NEW, "confirm_password": NEW},
                          follow_redirects=True).get_data(as_text=True)
    assert "Confirm with Google first" in refused and hash_of(tid) == before

    google["sub"] = "someone-elses-google"                           # the wrong Google account
    page = client.get("/settings/account/verify-google", follow_redirects=True).get_data(as_text=True)
    assert "not the one connected" in page and 'id="setPasswordForm"' not in page
    assert signed_in(client)                                         # still signed in as themselves

    google["sub"] = "google-sub-owner"
    page = client.get("/settings/account/verify-google", follow_redirects=True).get_data(as_text=True)
    assert "Confirmed with Google" in page and 'id="setPasswordForm"' in page
    page = client.post("/settings/account/set-password", data={"new_password": NEW, "confirm_password": NEW},
                       follow_redirects=True).get_data(as_text=True)
    assert "Password set" in page and signed_in(client)
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"
    again = client.post("/settings/account/set-password", data={"new_password": NEW + "x", "confirm_password": NEW + "x"},
                        follow_redirects=True).get_data(as_text=True)
    assert "Confirm with Google first" in again                      # the confirmation is used up

    # Google sign-in still works after the password was set.
    fresh = app.test_client()
    fresh.get("/auth/google", follow_redirects=True)
    assert signed_in(fresh)
    conn = main_conn()
    assert conn.execute("SELECT tenant_id FROM google_identities WHERE subject='google-sub-owner'").fetchone()[0] == tid
    conn.close()


def test_google_confirmation_cannot_be_started_signed_out(app, account, google):
    anonymous = app.test_client()
    response = anonymous.get("/auth/google?intent=reauth")
    assert "/login" in response.headers["Location"]


# ── Forgotten password ────────────────────────────────────────────────────

@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def fake_via_email(tid, recipient, message, subject=None):
        sent.append({"tid": tid, "to": recipient["email"], "message": message, "subject": subject})
        return True, "sent"
    monkeypatch.setattr("app.services.debt_notifier._via_email", fake_via_email)
    return sent


def _link_from(mail):
    return re.search(r"(/reset-password/\S+)", mail["message"]).group(1)


def test_the_forgot_password_page_never_reveals_accounts(app, account, outbox):
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    assert 'id="forgotPasswordLink"' in page
    token = _token(client.get("/forgot-password").get_data(as_text=True))
    unknown = client.post("/forgot-password", data={"identifier": "nobody-here", "csrf_token": token},
                          follow_redirects=True).get_data(as_text=True)
    known = client.post("/forgot-password", data={"identifier": account["username"], "csrf_token": token},
                        follow_redirects=True).get_data(as_text=True)
    message = "If that matches an AutoStack account with an email address, a reset link has been sent"
    assert message in unknown and message in known
    assert len(outbox) == 1 and outbox[0]["to"] == account["email"] and outbox[0]["tid"] == account["tid"]
    assert outbox[0]["subject"] == "Reset your AutoStack password"
    assert OLD not in outbox[0]["message"] and "password_hash" not in outbox[0]["message"]


def test_resetting_by_email_link(app, account, outbox):
    other_device, _ = sign_in(app, account["username"], OLD)
    client = app.test_client()
    token = _token(client.get("/forgot-password").get_data(as_text=True))
    client.post("/forgot-password", data={"identifier": account["email"].upper(), "csrf_token": token})
    link = _link_from(outbox[0])
    form = client.get(link).get_data(as_text=True)
    assert 'id="resetForm"' in form and 'no-referrer' in form
    weak = client.post(link, data={"new_password": "short", "confirm_password": "short",
                                   "csrf_token": _token(form)}).get_data(as_text=True)
    assert "at least 10 characters" in weak
    done = client.post(link, data={"new_password": NEW, "confirm_password": NEW, "csrf_token": _token(form)},
                       follow_redirects=True).get_data(as_text=True)
    assert "Sign in with your new password" in done
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"
    assert not signed_in(other_device)
    reused = client.get(link, follow_redirects=True).get_data(as_text=True)
    assert "invalid, expired or already used" in reused               # a link works once


def test_a_password_change_voids_outstanding_reset_links(app, account, outbox):
    client = app.test_client()
    token = _token(client.get("/forgot-password").get_data(as_text=True))
    client.post("/forgot-password", data={"identifier": account["username"], "csrf_token": token})
    link = _link_from(outbox[0])
    owner, _ = sign_in(app, account["username"], OLD)
    change(owner)
    assert "invalid, expired or already used" in client.get(link, follow_redirects=True).get_data(as_text=True)


def test_expired_and_tampered_links_are_refused(app, account, outbox, monkeypatch):
    from app import account_security
    client = app.test_client()
    token = _token(client.get("/forgot-password").get_data(as_text=True))
    client.post("/forgot-password", data={"identifier": account["username"], "csrf_token": token})
    link = _link_from(outbox[0])
    assert "invalid" in client.get(link[:-3] + "abc", follow_redirects=True).get_data(as_text=True)
    monkeypatch.setattr(account_security, "RESET_MAX_AGE", -1)
    assert "invalid" in client.get(link, follow_redirects=True).get_data(as_text=True)


def test_reset_requests_are_rate_limited_and_skip_admin_accounts(app, account, outbox):
    client = app.test_client()
    token = _token(client.get("/forgot-password").get_data(as_text=True))
    for _ in range(5):
        client.post("/forgot-password", data={"identifier": account["username"], "csrf_token": token})
    page = client.post("/forgot-password", data={"identifier": account["username"], "csrf_token": token},
                       follow_redirects=True).get_data(as_text=True)
    assert "Too many reset requests" in page and len(outbox) == 5
    client.post("/forgot-password", data={"identifier": "admin", "csrf_token": token})
    assert all(mail["to"] != "admin@inventorytracker.com" for mail in outbox)
