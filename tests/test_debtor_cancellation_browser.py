"""In Chrome: cancel an incorrectly created debt from its page, then find it under the Cancelled tab."""
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import add_debtor, add_payment, get_debtor
from tests.test_dashboard_carousel_upload import PASSWORD, _login, live  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

TID = 10


def test_cancel_a_debt_and_find_it_under_cancelled(live):
    with sync_playwright() as p:
        for n, viewport in enumerate(({"width": 1366, "height": 800}, {"width": 390, "height": 844})):
            did = add_debtor(TID, f"Wrong Entry {n}", "083 444 5555", "", 275, "2026-11-02", "email", 28, "")
            paid = add_debtor(TID, f"Part Paid {n}", "", "", 900, "2026-11-02", "email", 28, "")
            add_payment(TID, paid, 100, payment_method="cash")
            browser, page, errors = _login(p, live, viewport)
            dialogs, answer = [], {"accept": False}
            page.on("dialog", lambda d: (dialogs.append(d.message), d.accept() if answer["accept"] else d.dismiss()))

            page.goto(f"{live['base']}/debtors/{paid}/detail")
            expect(page.locator("#cancelBlocked")).to_contain_text("has recorded payments")
            expect(page.locator("#cancelDebtForm")).to_have_count(0)

            page.goto(f"{live['base']}/debtors/")
            expect(page.locator("text=Delete ALL Debtors")).to_have_count(0)

            page.goto(f"{live['base']}/debtors/{did}/detail")
            form = page.locator("#cancelDebtForm")
            form.locator("#cancelReason").fill("Captured on the wrong account")
            form.locator("#cancelPassword").fill(PASSWORD)
            form.locator("#cancelConfirm").check()
            form.locator("button[type=submit]").click()                     # the user answers Cancel
            page.wait_for_timeout(500)
            assert len(dialogs) == 1 and get_debtor(TID, did)["status"] != "CANCELLED"
            answer["accept"] = True

            form.locator("#cancelPassword").fill("not-my-password")
            form.locator("#cancelConfirm").check()
            form.locator("button[type=submit]").click()
            page.wait_for_load_state()
            expect(page.locator("body")).to_contain_text("The password is incorrect")
            assert get_debtor(TID, did)["status"] != "CANCELLED"

            form = page.locator("#cancelDebtForm")
            form.locator("#cancelReason").fill("Captured on the wrong account")
            form.locator("#cancelPassword").fill(PASSWORD)
            form.locator("#cancelConfirm").check()
            form.locator("button[type=submit]").click()
            expect(page.locator("#cancellationRecord")).to_be_visible()
            assert len(dialogs) == 3 and all("R 275.00" in m and "cannot be undone" in m for m in dialogs), dialogs
            expect(page.locator("#cancellationRecord")).to_contain_text("Captured on the wrong account")
            expect(page.locator("#cancelDebtForm")).to_have_count(0)
            assert get_debtor(TID, did)["status"] == "CANCELLED"

            page.goto(f"{live['base']}/debtors/cancelled")
            row = page.locator(f'tr[data-cancelled="{did}"]')
            expect(row).to_contain_text("Wrong Entry")
            expect(row).to_contain_text("R 275.00")
            expect(row).to_contain_text("Captured on the wrong account")
            assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
            assert not errors, errors
            browser.close()
