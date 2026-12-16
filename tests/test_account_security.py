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
    import time
    from app import google_auth
    app.config.update(GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret",
                      GOOGLE_REDIRECT_URI="http://localhost/auth/google/callback")
    identity = {"sub": None, "auth_time": "fresh", "requests": []}

    class FakeGoogle:
        def authorize_redirect(self, uri, **kwargs):
            from flask import redirect
            identity["requests"].append(kwargs)
            return redirect(uri)

        def authorize_access_token(self):
            info = {"sub": identity["sub"], "email": "owner@gmail.com", "email_verified": True}
            if identity["auth_time"] == "fresh":
                info["auth_time"] = int(time.time())
            elif identity["auth_time"] is not None:
                info["auth_time"] = identity["auth_time"]
            return {"id_token": "signed", "userinfo": info}
    monkeypatch.setattr(google_auth, "provider", lambda: FakeGoogle())
    return identity


def confirm_with_google(client):
    return client.get("/settings/account/verify-google", follow_redirects=True).get_data(as_text=True)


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
    page = confirm_with_google(client)
    assert "not the one connected" in page and 'id="setPasswordForm"' not in page
    assert signed_in(client)                                         # still signed in as themselves

    google["sub"] = "google-sub-owner"
    page = confirm_with_google(client)
    import json
    asked = google["requests"][-1]                                    # Google is asked for the sign-in time
    assert json.loads(asked["claims"]) == {"id_token": {"auth_time": {"essential": True}}}
    assert "Confirmed with Google" in page and 'id="setPasswordForm"' in page
    page = client.post("/settings/account/set-password", data={"new_password": NEW, "confirm_password": NEW},
                       follow_redirects=True).get_data(as_text=True)
    assert "Password set" in page and signed_in(client)
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"
    again = client.post("/settings/account/set-password", data={"new_password": NEW + "x", "confirm_password": NEW + "x"},
                        follow_redirects=True).get_data(as_text=True)
    assert "Confirm with Google first" in again                      # the confirmation is used up

    fresh = app.test_client()                                        # Google sign-in still works
    fresh.get("/auth/google", follow_redirects=True)
    assert signed_in(fresh)
    conn = main_conn()
    assert conn.execute("SELECT tenant_id FROM google_identities WHERE subject='google-sub-owner'").fetchone()[0] == tid
    conn.close()


@pytest.mark.parametrize("auth_time", [None, 1_000_000_000], ids=["no-auth-time", "old-sign-in"])
def test_google_confirmation_needs_a_fresh_google_sign_in(app, account, google, auth_time):
    _link_google(account["tid"], "google-sub-owner")
    google.update(sub="google-sub-owner", auth_time=auth_time)
    client, _ = sign_in(app, account["username"], OLD)
    page = confirm_with_google(client)
    assert "did not confirm a fresh sign-in" in page and 'id="setPasswordForm"' not in page


def test_google_confirmation_belongs_to_one_session_and_account(app, account, google):
    _link_google(account["tid"], "google-sub-owner")
    google["sub"] = "google-sub-owner"
    first, _ = sign_in(app, account["username"], OLD)
    second, _ = sign_in(app, account["username"], OLD)
    assert "Confirmed with Google" in confirm_with_google(first)
    page = second.post("/settings/account/set-password", data={"new_password": NEW, "confirm_password": NEW},
                       follow_redirects=True).get_data(as_text=True)
    assert "Confirm with Google first" in page                       # another session of the same account
    other_name = "other_" + uuid4().hex[:8]
    other_tid, _ = create_tenant("Other", other_name, "", OLD)
    other, _ = sign_in(app, other_name, OLD)
    with other.session_transaction() as s:                           # a confirmation copied to another account
        s["google_verified"] = {"uid": str(account["tid"]), "until": 9e12}
    before = hash_of(other_tid)
    other.post("/settings/account/set-password", data={"new_password": NEW, "confirm_password": NEW})
    assert hash_of(other_tid) == before


def test_google_confirmation_cannot_be_started_signed_out(app, account, google):
    response = app.test_client().get("/auth/google?intent=reauth")
    assert "/login" in response.headers["Location"]


# ── Simultaneous changes and sign-ins ─────────────────────────────────────

def test_a_change_only_applies_to_the_password_that_was_checked(app, account):
    from app.account_security import PasswordChangedElsewhere, set_password
    stale = hash_of(account["tid"])
    with app.app_context():
        set_password(account["tid"], "first new phrase here", "changed", stale)
        with pytest.raises(PasswordChangedElsewhere):
            set_password(account["tid"], "second new phrase here", "changed", stale)
    assert sign_in(app, account["username"], "first new phrase here")[1].request.path != "/login"


@pytest.mark.parametrize("attempt", range(3))
def test_a_sign_in_racing_a_password_change_is_never_left_signed_in(app, account, attempt):
    import threading
    owner, _ = sign_in(app, account["username"], OLD)
    racer = {}
    barrier = threading.Barrier(2)

    def sign_in_with_old():
        barrier.wait()
        racer["client"], _ = sign_in(app, account["username"], OLD)

    def change_it():
        barrier.wait()
        change(owner)
    threads = [threading.Thread(target=sign_in_with_old), threading.Thread(target=change_it)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert signed_in(owner)
    assert not signed_in(racer["client"])                            # signed in with the old password: now out


# ── Forgotten password ────────────────────────────────────────────────────

BASE = "https://www.autostack.co.za"


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("PLATFORM_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("PLATFORM_EMAIL_FROM", "no-reply@autostack.co.za")
    monkeypatch.setattr("app.account_security._send_platform_email",
                        lambda config, to, subject, body: sent.append({"to": to, "subject": subject, "body": body}))
    return sent


def ask_for_reset(client, identifier, **headers):
    token = _token(client.get("/forgot-password", headers=headers).get_data(as_text=True))
    return client.post("/forgot-password", data={"identifier": identifier, "csrf_token": token}, headers=headers,
                       follow_redirects=True).get_data(as_text=True)


def _link_from(mail):
    return re.search(r"(https?://\S+/reset-password/\S+)", mail["body"]).group(1)


def _path(link):
    return link[len(BASE):]


@pytest.mark.parametrize("env", [{}, {"PUBLIC_BASE_URL": BASE}, {"PLATFORM_SMTP_HOST": "smtp.example.com",
                                                                  "PLATFORM_EMAIL_FROM": "x@example.com"},
                                 {"PUBLIC_BASE_URL": "http://www.autostack.co.za", "PLATFORM_SMTP_HOST": "s",
                                  "PLATFORM_EMAIL_FROM": "x@example.com"}],
                         ids=["nothing", "no-sender", "no-base-url", "http-base-url"])
def test_email_recovery_is_off_without_a_trusted_sender_and_address(app, account, monkeypatch, env):
    sent = []
    for name in ("PUBLIC_BASE_URL", "PLATFORM_SMTP_HOST", "PLATFORM_EMAIL_FROM"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("app.account_security._send_platform_email", lambda *a: sent.append(a))
    client = app.test_client()
    page = client.get("/forgot-password").get_data(as_text=True)
    assert 'id="recoveryOff"' in page and "administrator" in page and 'id="forgotForm"' not in page
    client.post("/forgot-password", data={"identifier": account["username"]})
    assert sent == [] and _tokens() == []


def _tokens():
    conn = main_conn()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM password_reset_tokens ORDER BY id")]
    finally:
        conn.close()


def test_the_forgot_password_page_never_reveals_accounts(app, account, outbox):
    client = app.test_client()
    assert 'id="forgotPasswordLink"' in client.get("/login").get_data(as_text=True)
    unknown, known = ask_for_reset(client, "nobody-here"), ask_for_reset(client, account["username"])
    message = "If that matches an AutoStack account with an email address, a reset link has been sent"
    assert message in unknown and message in known
    assert len(outbox) == 1 and outbox[0]["to"] == account["email"]
    assert outbox[0]["subject"] == "Reset your AutoStack password" and OLD not in outbox[0]["body"]


def test_reset_links_use_the_configured_address_not_the_host_header(app, account, outbox):
    page = ask_for_reset(app.test_client(), account["username"], Host="evil.example")
    assert "a reset link has been sent" in page
    link = _link_from(outbox[0])
    assert link.startswith(BASE + "/reset-password/") and "evil" not in outbox[0]["body"]


def test_reset_tokens_are_random_and_stored_only_as_hashes(app, account, outbox):
    import hashlib
    client = app.test_client()
    ask_for_reset(client, account["username"])
    ask_for_reset(client, account["username"])
    tokens = [_link_from(m).rsplit("/", 1)[1] for m in outbox]
    assert tokens[0] != tokens[1] and all(len(t) >= 40 for t in tokens)
    stored = _tokens()
    assert [r["token_hash"] for r in stored] == [hashlib.sha256(t.encode()).hexdigest() for t in tokens]
    assert not any(t in str(stored) for t in tokens)
    assert all(r["expires_at"] - r["created_at"] == 1800 and r["used_at"] is None for r in stored)


def test_resetting_by_email_link_works_once_and_voids_the_others(app, account, outbox):
    other_device, _ = sign_in(app, account["username"], OLD)
    client = app.test_client()
    ask_for_reset(client, account["email"].upper())
    ask_for_reset(client, account["username"])
    first, second = (_path(_link_from(m)) for m in outbox)
    form = client.get(first).get_data(as_text=True)
    assert 'id="resetForm"' in form and "no-referrer" in form
    weak = client.post(first, data={"new_password": "short", "confirm_password": "short",
                                    "csrf_token": _token(form)}).get_data(as_text=True)
    assert "at least 10 characters" in weak and _tokens()[0]["used_at"] is None    # a refused try uses nothing
    done = client.post(first, data={"new_password": NEW, "confirm_password": NEW, "csrf_token": _token(form)},
                       follow_redirects=True).get_data(as_text=True)
    assert "Sign in with your new password" in done
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"
    assert not signed_in(other_device)
    for link in (first, second):                                     # used, and the other one voided
        assert "invalid, expired or already used" in client.get(link, follow_redirects=True).get_data(as_text=True)
    assert all(r["used_at"] for r in _tokens())


def test_two_submissions_of_one_link_at_the_same_moment_reset_once(app, account, outbox):
    import threading
    from app.account_security import reset_with_token
    ask_for_reset(app.test_client(), account["username"])
    token = _link_from(outbox[0]).rsplit("/", 1)[1]
    results, barrier = [], threading.Barrier(4)

    def submit(n):
        barrier.wait()
        with app.app_context():
            results.append(reset_with_token(token, f"racing new phrase {n}"))
    threads = [threading.Thread(target=submit, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [False, False, False, True]
    conn = main_conn()
    assert conn.execute("SELECT COUNT(*) FROM password_events WHERE tenant_id=?", (account["tid"],)).fetchone()[0] == 1
    conn.close()


@pytest.mark.parametrize("how", ["expired", "tampered", "changed", "admin"])
def test_expired_tampered_and_superseded_links_are_refused(app, account, outbox, how):
    client = app.test_client()
    ask_for_reset(client, account["username"])
    link = _path(_link_from(outbox[0]))
    if how == "expired":
        conn = main_conn(); conn.execute("UPDATE password_reset_tokens SET expires_at=1"); conn.commit(); conn.close()
    elif how == "tampered":
        link = link[:-3] + "abc"
    elif how == "changed":
        change(sign_in(app, account["username"], OLD)[0])
    else:
        update_tenant(account["tid"], password=NEW)
    assert "invalid, expired or already used" in client.get(link, follow_redirects=True).get_data(as_text=True)


def test_reset_requests_are_rate_limited_and_skip_admin_accounts(app, account, outbox):
    client = app.test_client()
    for _ in range(5):
        ask_for_reset(client, account["username"])
    assert "Too many reset requests" in ask_for_reset(client, account["username"]) and len(outbox) == 5
    ask_for_reset(client, "admin")
    assert all(mail["to"] != "admin@inventorytracker.com" for mail in outbox)


# ── Same rules for registration and administrator-set passwords ───────────

@pytest.mark.parametrize("password", ["short1", "password123", "aaaaaaaaaaaa"])
def test_registration_uses_the_same_password_rules(app, password):
    client = app.test_client()
    name = "reg_" + uuid4().hex[:8]
    token = _token(client.get("/register").get_data(as_text=True))
    client.post("/register", data={"business_name": "New Shop", "username": name, "email": "", "password": password,
                                   "confirm_password": password, "csrf_token": token})
    conn = main_conn()
    assert conn.execute("SELECT 1 FROM tenants WHERE username=?", (name,)).fetchone() is None
    conn.close()
    page = client.post("/register", data={"business_name": "New Shop", "username": name, "email": "",
                                          "password": NEW, "confirm_password": NEW, "csrf_token": token},
                       follow_redirects=True).get_data(as_text=True)
    assert "Account created" in page


def test_administrators_must_use_the_same_password_rules(app, account):
    admin_name = "adm_" + uuid4().hex[:8]
    admin_id, _ = create_tenant("Admin", admin_name, "", OLD)
    conn = main_conn(); conn.execute("UPDATE tenants SET is_admin=1 WHERE id=?", (admin_id,)); conn.commit(); conn.close()
    admin, _ = sign_in(app, admin_name, OLD)
    shop = "made_" + uuid4().hex[:8]
    page = admin.post("/admin/tenants/new", data={"business_name": "Made", "username": shop, "email": "",
                                                  "password": "short1"}, follow_redirects=True).get_data(as_text=True)
    assert "at least 10 characters" in page
    conn = main_conn()
    assert conn.execute("SELECT 1 FROM tenants WHERE username=?", (shop,)).fetchone() is None
    conn.close()
    before = hash_of(account["tid"])
    page = admin.post(f"/admin/tenants/{account['tid']}/edit",
                      data={"business_name": "Lantern Tyres", "email": account["email"], "is_active": "1",
                            "password": "password123"}, follow_redirects=True).get_data(as_text=True)
    assert "too easy to guess" in page and hash_of(account["tid"]) == before
    admin.post(f"/admin/tenants/{account['tid']}/edit",
               data={"business_name": "Lantern Tyres", "email": account["email"], "is_active": "1", "password": NEW})
    assert sign_in(app, account["username"], NEW)[1].request.path != "/login"
