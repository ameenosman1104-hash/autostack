"""Run only against a disposable data directory, never production databases."""
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
import re
import functools
from datetime import date as _real_date, datetime


def _frozen_date(day):
    """A date class whose today() is fixed, so overdue and upcoming states do not depend on the calendar."""
    fixed = _real_date.fromisoformat(day)

    class FrozenDate(_real_date):
        @classmethod
        def today(cls):
            return fixed
    return FrozenDate


def at_date(day):
    """Run a test with the reminder clock set to a fixed day."""
    def wrap(test):
        @functools.wraps(test)
        def inner(self, *args, **kwargs):
            noon = datetime.fromisoformat(day + "T10:00:00+00:00")       # reminders use the shop's clock
            with patch("app.tenant_db.date", _frozen_date(day)), \
                    patch("app.services.shop_time.utc_now", lambda: noon):
                return test(self, *args, **kwargs)
        return inner
    return wrap


class LaunchSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.env = patch.dict(os.environ, {
            "AUTOSTACK_DATA_DIR": cls.temp.name,
            "SECRET_KEY": "test-only-key-not-for-production",
            "TESTING": "1"
        })
        cls.env.start()

        # The app modules are not reloaded: conftest.py points each test at its own data folder.
        from app import create_app
        from app import tenant_db, main_db
        cls.db = tenant_db
        cls.main = main_db
        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.temp.cleanup()

    def setUp(self):
        from uuid import uuid4
        self.username = "test_" + uuid4().hex
        self.tid, _ = self.main.create_tenant("Test Shop", self.username, "", "test-password-123")
        self.db.init_tenant_db(self.tid)
        self.db.add_debtor(self.tid,"Customer","","customer@example.com",1000,"2026-09-09","email",28,"")
        self.did = self.db.get_all_debtors(self.tid)[0]["id"]
        self.client = self.app.test_client()

    def login(self):
        page = self.client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        result = self.client.post("/login",data={"username":self.username,"password":"test-password-123","csrf_token":token})
        self.assertEqual(result.status_code,302)
        return token

    def test_settings_save_with_invalid_debtor_date(self):
        """Ensure saving settings doesn't crash if a debtor has missing/invalid purchase date."""
        # Create a debtor with an invalid date format to test error handling
        import sqlite3
        from app.tenant_db import _db_path
        conn = sqlite3.connect(_db_path(self.tid))
        # Insert debtor with invalid date format
        conn.execute("INSERT INTO debtors (name, phone, email, amount_owed, date_of_purchase, notify_method, reminder_days, notes, reminder_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     ("NoDateDebtor", "", "test@example.com", 500, "not-a-date", "email", 28, "", "default"))
        conn.commit()
        conn.close()

        # Save settings should not crash despite invalid debtor
        page = self.client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/login", data={
            "username": self.username,
            "password": "test-password-123",
            "csrf_token": token
        })

        # Now save settings
        page = self.client.get("/settings/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/settings/", data={
            "csrf_token": token,
            "default_reminder_days": "35"
        })

        self.assertEqual(response.status_code, 302, "Settings save should redirect (not crash)")

        # Verify the setting was actually saved
        self.assertEqual(self.db.get_setting(self.tid, "default_reminder_days"), "35")

    def test_settings_save_email_password_encrypted(self):
        """Ensure saving new email password is encrypted and persists."""
        import sqlite3
        from app.tenant_db import _db_path

        token = self.login()

        # Save a new email password
        page = self.client.get("/settings/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/settings/", data={
            "csrf_token": token,
            "email_sender": "test@gmail.com",
            "email_password": "my-secret-app-password-123"
        })
        self.assertEqual(response.status_code, 302, "Settings save should redirect successfully")

        # Verify password was encrypted in database (read raw value)
        conn = sqlite3.connect(_db_path(self.tid))
        row = conn.execute("SELECT value FROM settings WHERE key='email_password'").fetchone()
        conn.close()
        self.assertIsNotNone(row, "Password setting should exist in database")
        stored_encrypted = row[0]
        self.assertTrue(stored_encrypted.startswith("enc:"), "Password should be encrypted in database")
        self.assertNotIn("my-secret-app-password-123", stored_encrypted, "Plaintext password should not appear in database")

        # Verify decryption works (get_setting automatically decrypts)
        decrypted = self.db.get_setting(self.tid, "email_password")
        self.assertEqual(decrypted, "my-secret-app-password-123", "Decrypted password should match original")

    def test_settings_save_masked_password_preserves_existing(self):
        """Ensure masked password (****) preserves existing value."""
        # Set initial password
        self.db.save_setting(self.tid, "email_password", "original-password-123")

        token = self.login()

        # Submit masked password (user didn't change it)
        page = self.client.get("/settings/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/settings/", data={
            "csrf_token": token,
            "email_sender": "test@gmail.com",
            "email_password": "●●●●●●●●●●●●●●●●●●"  # Masked password
        })
        self.assertEqual(response.status_code, 302, "Settings save should redirect successfully")

        # Verify original password is preserved
        decrypted = self.db.get_setting(self.tid, "email_password")
        self.assertEqual(decrypted, "original-password-123", "Masked password should preserve original value")

    def test_settings_clear_email_password(self):
        """Ensure clear_email_password checkbox deletes saved password."""
        # Set initial password
        self.db.save_setting(self.tid, "email_password", "original-password-123")
        self.assertEqual(self.db.get_setting(self.tid, "email_password"), "original-password-123")

        token = self.login()

        # Submit clear checkbox
        page = self.client.get("/settings/").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/settings/", data={
            "csrf_token": token,
            "email_sender": "test@gmail.com",
            "clear_email_password": "1"
        })
        self.assertEqual(response.status_code, 302, "Settings save should redirect successfully")

        # Verify password is deleted
        deleted_value = self.db.get_setting(self.tid, "email_password", default="")
        self.assertEqual(deleted_value, "", "Password should be deleted")

    @at_date("2026-09-10")  # the schedule dates below are upcoming on this day
    def test_reminder_reschedule_and_defaults_do_not_move_saved_dates(self):
        # Each debt stores its own schedule; the shop default only applies to new debts.
        self.assertEqual(self.db.get_debtor(self.tid, self.did)["next_reminder_date"], "2026-10-07")
        token=self.login()
        self.assertIn("07 Oct 2026", self.client.get("/debtors/").get_data(as_text=True))
        result=self.client.post(f"/debtors/{self.did}/reminders",
                                data={"csrf_token":token,"rem_next_date":"2026-09-30","rem_repeat":"custom","rem_repeat_days":"21"})
        self.assertEqual(result.status_code, 303)
        debtor = self.db.get_debtor(self.tid, self.did)
        self.assertEqual((debtor["next_reminder_date"], debtor["repeat_days"], debtor["date_of_purchase"]),
                         ("2026-09-30", 21, "2026-09-09"))               # purchase date unchanged
        self.assertIn("30 Sep 2026", self.client.get("/debtors/").get_data(as_text=True))
        self.db.save_setting(self.tid,"default_reminder_days","42")
        self.assertIn("30 Sep 2026", self.client.get("/debtors/").get_data(as_text=True))
        result=self.client.post(f"/debtors/{self.did}/reminders",
                                data={"csrf_token":token,"rem_next_date":"2026-09-01"})   # before the purchase
        self.assertEqual(self.db.get_debtor(self.tid, self.did)["next_reminder_date"], "2026-09-30")
        page=self.client.get(f"/debtors/{self.did}").get_data(as_text=True)
        self.assertIn("Every 21 days", page)

    @at_date("2026-10-20")
    def test_overdue_schedule_is_shown_as_overdue(self):
        self.db.update_debtor(self.tid, self.did, reminder_mode="manual", next_reminder_date="2026-09-16")
        self.assertEqual(self.db.next_reminder(self.db.get_debtor(self.tid, self.did), self.tid)[1], "overdue")
        self.login()
        page = self.client.get("/debtors/").get_data(as_text=True)
        self.assertIn(">OVERDUE<", page)

    @at_date("2026-09-10")
    def test_upcoming_schedule_shows_its_date(self):
        self.db.update_debtor(self.tid, self.did, reminder_mode="manual", next_reminder_date="2026-09-18")
        self.assertEqual(self.db.next_reminder(self.db.get_debtor(self.tid, self.did), self.tid)[1], "ok")
        self.login()
        page = self.client.get("/debtors/").get_data(as_text=True)
        self.assertIn("18 Sep 2026</span>", page)
        self.assertNotIn(">OVERDUE<", page)

    @at_date("2026-09-27")
    def test_already_sent_reminder_moves_to_next_date(self):
        self.db.update_debtor(self.tid, self.did, reminder_mode="custom_interval",
                              reminder_interval_days=7, last_reminded="2026-09-25")
        self.assertEqual(self.db.calculate_next_reminder(self.tid, self.did), "2026-09-30")
        self.login()
        page = self.client.get("/debtors/").get_data(as_text=True)
        self.assertIn("30 Sep 2026</span>", page)
        self.assertNotIn(">OVERDUE<", page)

    def test_successful_reminder_advances_from_the_day_it_succeeded(self):
        from app.services import reminder_schedule
        self.db.update_debtor(self.tid, self.did, repeat_days=7)
        self.assertEqual(reminder_schedule.advance(self.tid, self.did, "2026-09-25"), "2026-10-02")
        self.assertEqual(self.db.calculate_next_reminder(self.tid,self.did),"2026-10-02")
        self.db.update_debtor(self.tid, self.did, repeat_days=0)                  # remind once only
        self.assertIsNone(reminder_schedule.advance(self.tid, self.did, "2026-10-02"))

    def test_partial_payment_consistent(self):
        self.db.add_payment(self.tid,self.did,250,recorded_by="test")
        debtor = self.db.get_debtor(self.tid,self.did)
        self.assertEqual(debtor["amount_owed"],1000)  # historical amount preserved
        self.assertEqual(self.db.outstanding_balance(debtor),750)
        self.assertEqual(self.db.get_stats(self.tid)["total_owed"],750)
        self.assertEqual(self.db.get_debtor_payment_summary(self.tid,self.did)["remaining"],750)
        from app.services.debt_notifier import _build_message
        self.assertIn("750.00",_build_message(self.tid,debtor))
        self.login()
        page=self.client.get("/debtors/")
        self.assertEqual(page.status_code,200)
        self.assertIn("750.00",page.get_data(as_text=True))

    def test_overpayment_and_missing_debtor_do_not_write(self):
        for did, amount in [(self.did,1001),(999999,20)]:
            with self.assertRaises(ValueError):self.db.add_payment(self.tid,did,amount)
        self.assertEqual(self.db.get_payment_history(self.tid,self.did),[])

    def test_paid_account_does_not_send(self):
        self.db.add_payment(self.tid,self.did,1000)
        from app.services.debt_notifier import send_reminder
        with patch("app.services.debt_notifier._via_email") as sender:
            ok,_=send_reminder(self.tid,self.db.get_debtor(self.tid,self.did))
        self.assertFalse(ok)
        sender.assert_not_called()

    def test_new_debts_copy_the_default_and_keep_it(self):
        self.assertEqual(self.db.calculate_next_reminder(self.tid,self.did),"2026-10-07")     # 28 days, stored
        self.db.save_setting(self.tid,"default_reminder_days","42")
        self.assertEqual(self.db.calculate_next_reminder(self.tid,self.did),"2026-10-07")     # not moved
        other = self.db.add_debtor(self.tid,"Second","","second@example.com",100,"2026-09-09","email",28,"")
        self.assertEqual(self.db.get_debtor(self.tid, other)["next_reminder_date"], "2026-10-21")
        self.db.update_debtor(self.tid,self.did,reminder_mode="manual",next_reminder_date="2026-09-20")
        self.assertEqual(self.db.calculate_next_reminder(self.tid,self.did),"2026-09-20")

    def test_legacy_rows_keep_the_purchase_anchor(self):
        # Rows from before the unified schedule (frozen by the migration with this same rule).
        self.db.save_setting(self.tid,"default_reminder_days","28")
        self.db.update_debtor(self.tid,self.did,reminder_mode="default",last_reminded="2026-10-10")
        self.assertEqual(self.db.calculate_next_reminder(self.tid,self.did),"2026-11-04")

    def test_registered_pages_render(self):
        self.login()
        for path in ["/", "/inventory/", "/purchase-orders/", "/debtors/", "/settings/", "/reports/", "/notifications/", "/recycle-bin/", "/inventory/import", "/debtors/import"]:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code,200)

    def test_authenticated_payment_post_with_csrf(self):
        token=self.login()
        from app.services import shop_time
        response=self.client.post(f"/debtors/{self.did}/record-payment",data={"csrf_token":token,"amount":"250","payment_date":shop_time.business_date_for()})
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.db.outstanding_balance(self.db.get_debtor(self.tid,self.did)),750)

    def test_settings_keep_saved_password(self):
        self.db.save_setting(self.tid,"email_password","test-only-credential")
        token=self.login()
        response=self.client.post("/settings/",data={"csrf_token":token,"default_reminder_days":"42","email_password":""})
        self.assertEqual(response.status_code,302)
        self.assertEqual(self.db.get_setting(self.tid,"email_password"),"test-only-credential")
        self.assertEqual(self.db.get_debtor(self.tid,self.did)["next_reminder_date"],"2026-10-07")  # defaults never move saved debts

    def test_csrf_required(self):
        self.assertEqual(self.client.post("/login",data={"username":self.username}).status_code,400)
        self.login()
        self.assertEqual(self.client.post(f"/debtors/{self.did}/delete").status_code,400)
        self.assertIsNotNone(self.db.get_debtor(self.tid,self.did))

    def test_private_page_headers(self):
        self.login()
        r=self.client.get("/debtors/")
        self.assertEqual(r.status_code,200)
        self.assertIn("no-store",r.headers["Cache-Control"])
        self.assertEqual(r.headers["X-Frame-Options"],"SAMEORIGIN")

    def test_tenant_isolation_and_admin_denied(self):
        other,_=self.main.create_tenant("Other Shop",self.username+"other","","test-password-123")
        self.db.init_tenant_db(other)
        self.db.add_debtor(other,"OTHER PRIVATE CUSTOMER","","",100,"2026-09-09","email",28,"")
        self.login()
        page=self.client.get("/debtors/").get_data(as_text=True)
        self.assertNotIn("OTHER PRIVATE CUSTOMER",page)
        self.assertEqual(self.client.get("/admin/api/tenants").status_code,302)

    def test_disabled_session_denied(self):
        self.login()
        self.main.update_tenant(self.tid,is_active=0)
        self.assertEqual(self.client.get("/debtors/").status_code,302)

    def google_callback(self, verified=True):
        from unittest.mock import MagicMock
        provider=MagicMock()
        provider.authorize_access_token.return_value={"id_token":"test-token", "userinfo":{"sub":self.username,"email":self.username+"@example.com","email_verified":verified}}
        with patch.dict(self.app.config, GOOGLE_CLIENT_ID="test", GOOGLE_CLIENT_SECRET="test", GOOGLE_REDIRECT_URI="https://example.com/auth/google/callback"), patch("app.google_auth.provider",return_value=provider):
            return self.client.get("/auth/google/callback")

    def google_form(self):
        self.google_callback()
        page=self.client.get("/auth/google/complete").get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"',page).group(1)

    def test_google_configuration_and_unverified_identity(self):
        with patch.dict(self.app.config, GOOGLE_CLIENT_ID="", GOOGLE_CLIENT_SECRET="", GOOGLE_REDIRECT_URI=""):
            self.assertNotIn("Continue with Google",self.client.get("/login").get_data(as_text=True))
            self.assertEqual(self.client.get("/auth/google").status_code,302)
        self.google_callback(False)
        with self.client.session_transaction() as session:
            self.assertNotIn("google_pending",session)
            self.assertNotIn("_user_id",session)

    def test_google_link_requires_password_and_preserves_blocking(self):
        token=self.google_form()
        data={"csrf_token":token,"action":"link","username":self.username,"password":"incorrect"}
        self.assertEqual(self.client.post("/auth/google/complete",data=data).status_code,200)
        with self.client.session_transaction() as session:self.assertNotIn("_user_id",session)
        data["password"]="test-password-123"
        self.assertEqual(self.client.post("/auth/google/complete",data=data).status_code,302)
        with self.client.session_transaction() as session:
            self.assertEqual(int(session["_user_id"]),self.tid)
            session.clear()
        self.main.update_tenant(self.tid,is_active=0)
        self.google_callback()
        with self.client.session_transaction() as session:self.assertNotIn("_user_id",session)

    def test_google_new_account_and_csrf(self):
        token=self.google_form()
        data={"action":"create","username":self.username+"new","business_name":"New shop"}
        self.assertEqual(self.client.post("/auth/google/complete",data=data).status_code,400)
        data["csrf_token"]=token
        self.assertEqual(self.client.post("/auth/google/complete",data=data).status_code,302)
        user=self.main.get_user_by_username(data["username"])
        self.assertIsNotNone(user)
        with self.client.session_transaction() as session:
            self.assertEqual(int(session["_user_id"]),user["id"])
            session.clear()
        self.google_callback()
        with self.client.session_transaction() as session:self.assertEqual(int(session["_user_id"]),user["id"])

    def test_google_expired_setup_and_invalid_state(self):
        with self.client.session_transaction() as session:
            session["google_pending"]={"sub":"expired","email":"test@example.com","expires":0}
        self.assertEqual(self.client.get("/auth/google/complete").status_code,302)
        with patch.dict(self.app.config, GOOGLE_CLIENT_ID="test", GOOGLE_CLIENT_SECRET="test", GOOGLE_REDIRECT_URI="https://example.com/auth/google/callback"):
            self.assertEqual(self.client.get("/auth/google/callback?code=fake&state=invalid").status_code,302)
        with self.client.session_transaction() as session:self.assertNotIn("_user_id",session)

    def test_login_username_field_always_empty(self):
        """Verify username field is never pre-populated by AutoStack."""
        # Test 1: Fresh login page (GET request)
        page = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn('name="username" value="', page, "Username field should have no value attribute on GET")
        self.assertNotIn('name="username" value=\'"', page, "Username field should have no value attribute on GET")

        # Test 2: After failed login (POST with wrong password)
        page = self.client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/login", data={
            "csrf_token": token,
            "username": "test@example.com",
            "password": "wrongpassword"
        })
        page = response.get_data(as_text=True)
        self.assertNotIn('value="test@example.com"', page, "Username field should be empty after failed login")
        self.assertNotIn('value="wrongusername"', page, "Username field should not contain any username after failed login")

        # Test 3: After disabled account attempt
        self.main.update_tenant(self.tid, is_active=0)
        page = self.client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        response = self.client.post("/login", data={
            "csrf_token": token,
            "username": self.username,
            "password": "test-password-123"
        })
        page = response.get_data(as_text=True)
        self.assertNotIn(f'value="{self.username}"', page, "Username field should be empty even after disabled account login attempt")

    def test_google_returning_user_skips_linking_form(self):
        from unittest.mock import MagicMock
        google_sub = "returning-user-google-sub"

        # Step 1: Create an account and link Google (first-time flow)
        token = self.google_form()
        data = {"csrf_token": token, "action": "create", "username": "returninguser", "business_name": "Returning Shop"}
        self.assertEqual(self.client.post("/auth/google/complete", data=data).status_code, 302)

        # Verify user is now linked
        user = self.main.get_user_by_username("returninguser")
        self.assertIsNotNone(user)

        # Step 2: Logout
        with self.client.session_transaction() as session:
            session.clear()

        # Step 3: Return user clicks "Continue with Google" with the SAME Google account
        # They should go DIRECTLY to dashboard, NOT to the linking form
        provider = MagicMock()
        provider.authorize_access_token.return_value = {
            "id_token": "test-token",
            "userinfo": {
                "sub": self.username,  # Same Google sub as initial creation
                "email": self.username + "@example.com",
                "email_verified": True
            }
        }

        with patch.dict(self.app.config, GOOGLE_CLIENT_ID="test", GOOGLE_CLIENT_SECRET="test", GOOGLE_REDIRECT_URI="https://example.com/auth/google/callback"), \
             patch("app.google_auth.provider", return_value=provider):
            # Call the callback - should redirect to dashboard, not to google_complete.html
            response = self.client.get("/auth/google/callback", follow_redirects=False)

        # Should be a 302 redirect to dashboard (not to google_complete)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/")  # Redirects to dashboard

        # Verify user is logged in
        with self.client.session_transaction() as session:
            self.assertIn("_user_id", session)
            self.assertEqual(int(session["_user_id"]), user["id"])

if __name__ == "__main__":unittest.main()
