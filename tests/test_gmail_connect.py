"""Connecting Gmail for shop email: offline access, renewal, safe replacement and disconnection, shop isolation, and
automatic sending pausing until the account in use has been tested. Google is never contacted: its pages, token
answers, renewal and revocation are all fakes, and no email is sent."""
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest
from authlib.integrations.flask_client.apps import FlaskOAuth2App

from app import create_app
from app import gmail_oauth
from app.services import auto_notifications as auto
from app.services import delivery
from app.tenant_db import get_setting, save_setting

TID, OTHER = 10, 20
REDIRECT = "https://www.autostack.co.za/settings/gmail-oauth/callback"
REAL_REVOKE = gmail_oauth.revoke
META = {"issuer": "https://accounts.google.com", "authorization_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token", "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSTACK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTOSTACK_ENV", "test")
    monkeypatch.delenv("RENDER", raising=False)
    for key, value in {"GMAIL_CLIENT_ID": "gmail-client.apps.googleusercontent.com",
                       "GMAIL_CLIENT_SECRET": "gmail-secret", "GMAIL_REDIRECT_URI": REDIRECT}.items():
        monkeypatch.setenv(key, value)
    import app.main_db as main_db
    monkeypatch.setattr(main_db, "MAIN_DB", str(tmp_path / "main.db"))
    monkeypatch.setattr("app.services.auto_sync.start_background_sync", lambda app: None)
    monkeypatch.setattr(FlaskOAuth2App, "load_server_metadata", lambda self: dict(META))
    application = create_app()
    application.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    for tid, name in ((TID, "testuser"), (OTHER, "othershop")):
        conn.execute("INSERT INTO tenants (id, business_name, username, password_hash) VALUES (?,?,?,'x')",
                     (tid, f"Shop {tid}", name))
    conn.commit(); conn.close()
    yield application


def signed_in(app, tid=TID):
    client = app.test_client()
    with client.session_transaction() as s:
        s["_user_id"] = str(tid)
        s["_fresh"] = True
    return client


@pytest.fixture
def client(app):
    return signed_in(app)


class Google:
    """Fake Google: the token answer, renewal and revocation."""

    def __init__(self, monkeypatch):
        self.answer = None
        self.revoked = []
        self.refreshes = 0
        self.refresh_error = None
        self.new_refresh_token = None
        google = self

        def fetch_access_token(app_self, **params):
            assert params["code"] == "good-code"
            if isinstance(google.answer, Exception):
                raise google.answer
            return dict(google.answer)
        monkeypatch.setattr(FlaskOAuth2App, "fetch_access_token", fetch_access_token)
        monkeypatch.setattr(gmail_oauth, "revoke", lambda token: google.revoked.append(token) or True)

        from google.oauth2.credentials import Credentials

        def refresh(creds, request):
            google.refreshes += 1
            if google.refresh_error:
                raise google.refresh_error
            creds.token = f"renewed-access-{google.refreshes}"
            creds.expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
            if google.new_refresh_token:
                creds._refresh_token = google.new_refresh_token
        monkeypatch.setattr(Credentials, "refresh", refresh)

    def grants(self, email, refresh_token="refresh-1", access="access-1", scope=gmail_oauth.SCOPES,
               verified=True):
        self.answer = {"access_token": access, "refresh_token": refresh_token, "expires_in": 3599,
                       "scope": scope, "token_type": "Bearer",
                       "userinfo": {"email": email, "email_verified": verified}}
        if refresh_token is None:
            del self.answer["refresh_token"]


@pytest.fixture
def google(monkeypatch):
    return Google(monkeypatch)


def connect(client, state=None, **args):
    """Start on AutoStack, 'agree' on Google's page, and come back with Google's answer."""
    start = client.get("/settings/gmail-oauth/start")
    assert start.status_code == 302
    query = parse_qs(urlsplit(start.headers["Location"]).query)
    back = {"code": "good-code", "state": state or query["state"][0], **args}
    return client.get("/settings/gmail-oauth/callback", query_string=back, follow_redirects=True).get_data(
        as_text=True), query


def raw_rows(tid=TID):
    from app.tenant_db import _db_path, get_conn
    get_conn(tid).close()                                               # the shop's database exists
    conn = sqlite3.connect(_db_path(tid))
    rows = conn.execute("SELECT authorized_email, access_token, refresh_token, expires_at FROM gmail_oauth_tokens"
                        ).fetchall()
    conn.close()
    return rows


def tested_email(tid=TID):
    save_setting(tid, "email_recipients", "owner@shop.test")
    auto.record_successful_test(tid, "email")
    assert auto.reminder_requirement(tid) is None


# ── The link to Google ──────────────────────────────────────────────────────

def test_the_link_asks_for_offline_access_and_send_only_permission(client):
    query = parse_qs(urlsplit(client.get("/settings/gmail-oauth/start").headers["Location"]).query)
    assert query["access_type"] == ["offline"] and query["prompt"] == ["consent"]
    assert query["redirect_uri"] == [REDIRECT] and query["code_challenge_method"] == ["S256"]
    assert set(query["scope"][0].split()) == {"https://www.googleapis.com/auth/gmail.send",
                                              "https://www.googleapis.com/auth/userinfo.email", "openid"}
    assert not any(word in query["scope"][0] for word in ("readonly", "modify", "compose", "mail.google.com",
                                                          "gmail.insert", "metadata"))
    assert query["state"][0] and query["nonce"][0]


def test_google_sign_in_is_unchanged(app):
    import subprocess
    def changes(path):
        diff = subprocess.run(["git", "diff", "-U0", "6921aec", "--", path], capture_output=True, text=True, check=True).stdout
        lines = [line for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")]
        return [[line[1:].strip() for line in lines if line[0] == sign] for sign in "-+"]
    assert changes("app/auth.py") == [[], []]
    # Only the approved change: a Google sign-up takes its account number through the safe shared step.
    removed, added = changes("app/google_auth.py")
    assert removed == [
        "from .main_db import get_conn, get_user_by_id, get_user_by_username", "conn = None",
        'cur=conn.execute("INSERT INTO tenants(business_name,username,email,password_hash) VALUES(?,?,?,?)",'
        '(business,username,identity["email"],generate_password_hash(secrets.token_urlsafe(48))))', "tid=cur.lastrowid"]
    assert added == [
        "from .main_db import get_conn, get_user_by_id, get_user_by_username, insert_account, release_shop_file",
        "conn = shop_file = None",
        'tid, shop_file = insert_account(conn, business, username, identity["email"], '
        "generate_password_hash(secrets.token_urlsafe(48)))",
        "shop_file = None          # saved: the file now belongs to this account", "release_shop_file(shop_file)"]
    from app.google_auth import configured
    with app.app_context():
        assert not configured()                                         # sign-in has its own settings


# ── Connecting ──────────────────────────────────────────────────────────────

def test_connecting_saves_encrypted_tokens_in_this_shop_only(client, google):
    google.grants("owner@gmail.com")
    page, _ = connect(client)
    assert "Gmail connected: owner@gmail.com" in page and "Send a test email" in page
    [(email, access, refresh, expires)] = raw_rows()
    assert email == "owner@gmail.com" and access.startswith("enc:") and refresh.startswith("enc:")
    assert "access-1" not in access and "refresh-1" not in refresh and expires > time.time() + 3000
    assert raw_rows(OTHER) == [] and gmail_oauth.get_authorized_email(OTHER) is None


def test_a_wrong_or_reused_state_is_refused_and_nothing_changes(client, google):
    google.grants("owner@gmail.com")
    connect(client)
    google.grants("intruder@gmail.com", refresh_token="refresh-bad")
    page, _ = connect(client, state="forged-state")
    assert "Google did not confirm the connection" in page and "Nothing was changed" in page
    assert gmail_oauth.get_authorized_email(TID) == "owner@gmail.com"
    # A callback nobody started here (no state in this session at all)
    other = signed_in(client.application)
    page = other.get("/settings/gmail-oauth/callback", query_string={"code": "good-code", "state": "x"},
                     follow_redirects=True).get_data(as_text=True)
    assert "was not started here" in page and gmail_oauth.get_authorized_email(TID) == "owner@gmail.com"


def test_an_expired_start_is_refused(client, google):
    google.grants("owner@gmail.com")
    start = client.get("/settings/gmail-oauth/start")
    with client.session_transaction() as s:
        s["gmail_oauth_state_time"] = time.time() - 601
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    page = client.get("/settings/gmail-oauth/callback", query_string={"code": "good-code", "state": state},
                      follow_redirects=True).get_data(as_text=True)
    assert "took too long" in page and raw_rows() == []


def test_a_callback_finished_in_another_shop_is_refused(app, google):
    google.grants("owner@gmail.com")
    client = signed_in(app, TID)
    start = client.get("/settings/gmail-oauth/start")
    with client.session_transaction() as s:
        s["_user_id"] = str(OTHER)                                      # signed in as another shop meanwhile
    state = parse_qs(urlsplit(start.headers["Location"]).query)["state"][0]
    page = client.get("/settings/gmail-oauth/callback", query_string={"code": "good-code", "state": state},
                      follow_redirects=True).get_data(as_text=True)
    assert "switched account" in page and raw_rows(TID) == [] and raw_rows(OTHER) == []


def test_admin_viewing_a_shop_cannot_connect_gmail_for_it(client, google):
    with client.session_transaction() as s:
        s["impersonate_id"] = TID
    response = client.get("/settings/gmail-oauth/start", follow_redirects=True)
    assert "only be connected by the shop owner" in response.get_data(as_text=True) and raw_rows() == []


@pytest.mark.parametrize("problem, words", [
    ("denied", "permission was not given"),
    ("no_send_scope", "did not give permission to send email"),
    ("unverified", "did not confirm the Gmail address"),
    ("no_refresh_token", "did not give lasting access"),
    ("google_error", "Google did not confirm the connection"),
])
def test_a_failed_reconnection_keeps_the_working_connection(client, google, problem, words):
    google.grants("owner@gmail.com")
    connect(client)
    tested_email()
    before = raw_rows()
    if problem == "denied":
        page, _ = connect(client, error="access_denied")
    else:
        if problem == "no_send_scope":
            google.grants("new@gmail.com", scope="openid https://www.googleapis.com/auth/userinfo.email")
        elif problem == "unverified":
            google.grants("new@gmail.com", verified=False)
        elif problem == "no_refresh_token":
            google.grants("new@gmail.com", refresh_token=None)
        else:
            google.answer = RuntimeError("token endpoint down")
        page, _ = connect(client)
    assert words in page and "Nothing was changed" in page
    assert raw_rows() == before and not google.revoked
    assert auto.reminder_requirement(TID) is None                       # still tested: nothing changed


def test_a_different_account_replaces_the_old_one_and_pauses_automatic_sending(client, google):
    google.grants("owner@gmail.com", refresh_token="refresh-old")
    connect(client)
    tested_email()
    google.grants("new-owner@gmail.com", refresh_token="refresh-new", access="access-new")
    page, _ = connect(client)
    assert "Gmail connected: new-owner@gmail.com" in page
    assert [r[0] for r in raw_rows()] == ["new-owner@gmail.com"]        # one connection only
    assert gmail_oauth.get_gmail_token(TID)["refresh_token"] == "refresh-new"
    assert google.revoked == ["refresh-old"]                            # the old account's access is cancelled
    assert "test email" in auto.reminder_requirement(TID)               # paused until the new account is tested
    tested_email()
    assert auto.reminder_requirement(TID) is None


def test_reconnecting_the_same_account_without_a_new_refresh_token_keeps_the_saved_one(client, google):
    google.grants("owner@gmail.com", refresh_token="refresh-1")
    connect(client)
    google.grants("Owner@gmail.com", refresh_token=None, access="access-2")
    page, _ = connect(client)
    assert "Gmail connected" in page
    token = gmail_oauth.get_gmail_token(TID)
    assert token["access_token"] == "access-2" and token["refresh_token"] == "refresh-1" and len(raw_rows()) == 1
    assert not google.revoked


# ── Disconnecting ───────────────────────────────────────────────────────────

def test_disconnecting_removes_the_connection_revokes_it_and_pauses_automatic_sending(client, google):
    google.grants("owner@gmail.com", refresh_token="refresh-1")
    connect(client)
    tested_email()
    page = client.post("/settings/gmail-oauth/disconnect", follow_redirects=True).get_data(as_text=True)
    assert "Gmail disconnected" in page and "paused" in page
    assert raw_rows() == [] and google.revoked == ["refresh-1"]
    assert "test email" in auto.reminder_requirement(TID)
    assert client.get("/settings/gmail-oauth/status").json == {"connected": False, "email": None}


def test_disconnecting_works_even_if_google_cannot_be_reached(client, google, monkeypatch):
    google.grants("owner@gmail.com")
    connect(client)
    import requests

    def offline(*a, **k):
        raise requests.ConnectionError("no network")
    monkeypatch.setattr(gmail_oauth, "revoke", REAL_REVOKE)             # the real revoke, with no network
    monkeypatch.setattr(requests, "post", offline)
    assert gmail_oauth.revoke("t") is False
    page = client.post("/settings/gmail-oauth/disconnect", follow_redirects=True).get_data(as_text=True)
    assert "Gmail disconnected" in page and raw_rows() == []


def test_disconnecting_needs_a_post_with_a_security_token(app, google):
    app.config["WTF_CSRF_ENABLED"] = True
    google.grants("owner@gmail.com")
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "a", "r", 3600)
    client = signed_in(app)
    assert client.get("/settings/gmail-oauth/disconnect").status_code == 405
    assert client.post("/settings/gmail-oauth/disconnect").status_code == 400
    assert gmail_oauth.get_authorized_email(TID) == "owner@gmail.com"


def test_one_shop_disconnecting_leaves_the_other_connected(app, google):
    gmail_oauth.save_gmail_token(TID, "one@gmail.com", "a1", "r1", 3600)
    gmail_oauth.save_gmail_token(OTHER, "two@gmail.com", "a2", "r2", 3600)
    signed_in(app, TID).post("/settings/gmail-oauth/disconnect")
    assert gmail_oauth.get_authorized_email(TID) is None
    assert gmail_oauth.get_gmail_token(OTHER)["refresh_token"] == "r2"
    assert signed_in(app, OTHER).get("/settings/gmail-oauth/status").json["email"] == "two@gmail.com"


# ── Sending and renewal (the send itself is a fake) ────────────────────────

@pytest.fixture
def sent(monkeypatch):
    handed = []
    monkeypatch.setattr(delivery, "gmail_send_raw", lambda creds, raw: handed.append(creds.token))
    return handed


def send_test(app, tid=TID):
    with app.app_context():
        return delivery.send_email(tid, ["owner@shop.test"], "Test", "Hello")


def test_valid_access_is_used_without_renewal(app, google, sent):
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "access-1", "refresh-1", 3600)
    assert send_test(app)["status"] == delivery.ACCEPTED
    assert sent == ["access-1"] and google.refreshes == 0


def test_expired_access_is_renewed_and_the_refresh_token_kept(app, google, sent):
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "access-1", "refresh-1", 3600)
    conn = sqlite3.connect(__import__("app.tenant_db", fromlist=["_db_path"])._db_path(TID))
    conn.execute("UPDATE gmail_oauth_tokens SET expires_at=?", (int(time.time()) - 10,)); conn.commit(); conn.close()
    assert send_test(app)["status"] == delivery.ACCEPTED
    token = gmail_oauth.get_gmail_token(TID)
    assert sent == ["renewed-access-1"] and token["access_token"] == "renewed-access-1"
    assert token["refresh_token"] == "refresh-1" and token["expires_at"] > time.time() + 3000
    assert raw_rows()[0][1].startswith("enc:")
    assert send_test(app)["status"] == delivery.ACCEPTED and google.refreshes == 1   # renewed once, then reused


def test_a_new_refresh_token_from_google_replaces_the_old_one(app, google, sent):
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "access-1", "refresh-1", None)   # no expiry known
    google.new_refresh_token = "refresh-2"
    assert send_test(app)["status"] == delivery.ACCEPTED
    assert gmail_oauth.get_gmail_token(TID)["refresh_token"] == "refresh-2"


def test_revoked_access_fails_clearly_and_nothing_is_sent(app, google, sent):
    from google.auth.exceptions import RefreshError
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "access-1", "refresh-1", None)
    google.refresh_error = RefreshError("invalid_grant: Token has been expired or revoked.")
    result = send_test(app)
    assert result["status"] == delivery.FAILED and "Reconnect Gmail" in result["message"]
    assert not sent and gmail_oauth.get_gmail_token(TID)["refresh_token"] == "refresh-1"   # kept, nothing deleted


def test_google_unreachable_during_renewal_fails_without_sending(app, google, sent):
    gmail_oauth.save_gmail_token(TID, "owner@gmail.com", "access-1", "refresh-1", None)
    google.refresh_error = OSError("network down")
    result = send_test(app)
    assert result["status"] == delivery.FAILED and "Could not reach Google" in result["message"] and not sent


def test_expired_access_without_a_refresh_token_asks_to_reconnect(app, google, sent):
    from app.tenant_db import _db_path, get_conn
    get_conn(TID).close()
    conn = sqlite3.connect(_db_path(TID))
    conn.execute("INSERT INTO gmail_oauth_tokens (authorized_email, access_token, expires_at) VALUES (?,?,?)",
                 ("old@gmail.com", __import__("app.credential_store", fromlist=["x"]).encrypt_value("a"), 1))
    conn.commit(); conn.close()
    result = send_test(app)
    assert result["status"] == delivery.FAILED and "Reconnect Gmail" in result["message"] and not sent
    assert google.refreshes == 0


def test_renewal_after_the_account_changed_does_not_overwrite_the_new_account(app, google):
    gmail_oauth.save_gmail_token(TID, "old@gmail.com", "a-old", "r-old", 3600)
    gmail_oauth.save_gmail_token(TID, "new@gmail.com", "a-new", "r-new", 3600)
    gmail_oauth.update_access_token(TID, "old@gmail.com", "late-renewal", None, 1)   # a slow renewal for the old one
    token = gmail_oauth.get_gmail_token(TID)
    assert token["authorized_email"] == "new@gmail.com" and token["access_token"] == "a-new"


def test_each_shop_sends_with_its_own_account(app, google, sent):
    gmail_oauth.save_gmail_token(TID, "one@gmail.com", "access-one", "r1", 3600)
    gmail_oauth.save_gmail_token(OTHER, "two@gmail.com", "access-two", "r2", 3600)
    assert send_test(app, TID)["provider"] == "Gmail (one@gmail.com)"
    assert send_test(app, OTHER)["provider"] == "Gmail (two@gmail.com)"
    assert sent == ["access-one", "access-two"]


def test_requirements_pin_compatible_gmail_libraries():
    text = open("requirements.txt", encoding="utf-8").read()
    assert "google-auth>=2.30,<3" in text and "google-api-python-client>=2.130,<3" in text
    import googleapiclient.discovery  # noqa: F401
    import google.oauth2.credentials  # noqa: F401
