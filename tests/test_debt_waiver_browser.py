"""In Chrome: waive part of a debt, then the rest, and find it under the Written off tab with separate figures."""
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import add_debtor, add_payment, get_debtor
from tests.test_dashboard_carousel_upload import PASSWORD, _login, live  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

TID = 10


def _submit(page, amount, kind, reason, password=PASSWORD):
    form = page.locator("#waiveDebtForm")
    form.locator("#waiveAmount").fill(amount)
    form.locator("#waiveType").select_option(kind)
    form.locator("#waiveReason").fill(reason)
    form.locator("#waivePassword").fill(password)
    form.locator("#waiveConfirm").check()
    form.locator("button[type=submit]").click()


def test_waive_part_then_the_rest_of_a_debt(live):
    with sync_playwright() as p:
        for n, viewport in enumerate(({"width": 1366, "height": 800}, {"width": 390, "height": 844})):
            did = add_debtor(TID, f"Waiver Customer {n}", "083 444 5555", "", 2000, "2026-11-02", "email", 28, "")
            add_payment(TID, did, 500, payment_method="cash")
            browser, page, errors = _login(p, live, viewport)
            dialogs, answer = [], {"accept": False}
            page.on("dialog", lambda d: (dialogs.append(d.message), d.accept() if answer["accept"] else d.dismiss()))

            page.goto(f"{live['base']}/debtors/{did}/detail")
            expect(page.locator("#waiveAmount")).to_have_value("1500.00")              # defaults to the balance
            _submit(page, "1000", "discount", "Goodwill after a late delivery")         # the user answers Cancel
            page.wait_for_timeout(500)
            assert len(dialogs) == 1 and "Waive R 1000.00" in dialogs[0] and "not a payment" in dialogs[0]
            assert get_debtor(TID, did)["total_waived"] == 0
            answer["accept"] = True

            _submit(page, "1000", "discount", "Goodwill after a late delivery", password="not-my-password")
            page.wait_for_load_state()
            expect(page.locator("body")).to_contain_text("The password is incorrect")
            assert get_debtor(TID, did)["total_waived"] == 0

            _submit(page, "1000", "discount", "Goodwill after a late delivery")
            expect(page.locator("#waiverHistory")).to_contain_text("Goodwill after a late delivery")
            figures = page.locator("#debtFigures")
            expect(figures.locator('[data-figure="paid"]')).to_have_text("R 500.00")
            expect(figures.locator('[data-figure="waived"]')).to_have_text("R 1000.00")
            expect(figures.locator('[data-figure="outstanding"]')).to_have_text("R 500.00")
            expect(page.locator("#waiveAmount")).to_have_value("500.00")

            _submit(page, "500", "bad_debt", "Customer has left the area")
            expect(page.locator("#statusWaived")).to_be_visible()
            expect(page.locator("#waiveDebtForm")).to_have_count(0)
            expect(page.locator("#waiverHistory")).to_contain_text("Bad debt written off")
            expect(page.locator("#debtFigures [data-figure='outstanding']")).to_have_text("R 0.00")
            d = get_debtor(TID, did)
            assert (d["status"], d["total_paid_to_date"], d["total_waived"]) == ("WRITTEN_OFF", 500, 1500)

            page.goto(f"{live['base']}/debtors/waived")
            expect(page.locator("tr", has_text=f"Waiver Customer {n}").locator('[data-status="waived"]')).to_be_visible()
            page.goto(f"{live['base']}/debtors/paid")
            expect(page.locator("body")).not_to_contain_text(f"Waiver Customer {n}")
            assert not errors, errors
            browser.close()
