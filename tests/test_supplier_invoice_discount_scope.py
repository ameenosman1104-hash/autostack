"""Discount "applies to": entire invoice, stock products only, or selected invoice items. Synthetic, realistic invoices."""
import os
import threading
from decimal import Decimal

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, create
from tests.test_supplier_invoice_service_discount import (
    confirm, delivery_discount_invoice, matched, preview, product, ready, review, save, table, vat_inclusive_labour_invoice)
from app.services.supplier_invoice_confirmation import _split
from app.services.supplier_invoice_review import ReviewError

SHOTS = os.environ.get("SUPPLIER_REVIEW_SHOTS")


def stock_only_invoice():
    """2% discount on tyres only; the delivery charge is not discounted."""
    return {**delivery_discount_invoice(), "invoice_number": "DT-88250", "subtotal": 10255.80, "vat": 1538.37,
            "invoice_total": 11794.17}


def selected_invoice():
    """5% supplier promotion on the Continental line only."""
    return {**delivery_discount_invoice(), "invoice_number": "DT-88260", "subtotal": 10239.50, "vat": 1535.92,
            "invoice_total": 11775.42}


def by_code(state):
    return {line["code"]: line for line in state["lines"]}


def test_stock_products_only(app, client, auth_headers):
    iid = ready(app, client, stock_only_invoice(), [21, 24, "service"],
                discount=204.20, discount_vat=30.63, discount_scope="stock")
    state = preview(app, iid)
    lines = by_code(state)
    assert (lines["MIC2055516PRI4"]["allocated_discount"], lines["MIC2055516PRI4"]["effective_unit_cost"]) == ("116.00", "1421.0000")
    assert (lines["CON1756514EC6"]["allocated_discount"], lines["CON1756514EC6"]["effective_unit_cost"]) == ("88.20", "720.3000")
    assert lines["DEL"]["discount_eligible"] is False and lines["DEL"]["effective_unit_cost"] == "250.0"
    assert state["discount_scope_label"] == "Stock products only" and state["expected_discount_vat"] == "30.63"
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "Discount applies to: <strong>Stock products only</strong>" in page and "Not discounted" in page
    assert "Check the VAT on the discount" not in page
    result = confirm(app, iid, state)
    assert result["discount_scope"] == "stock"
    assert product("MIC2055516PRI4")["last_cost_price"] == 1421.0 and product("CON1756514EC6")["last_cost_price"] == 720.3
    assert product("MIC2055516PRI4")["current_stock"] == 10 and product("CON1756514EC6")["current_stock"] == 16


def test_selected_items_only(app, client, auth_headers):
    iid = create(client, selected_invoice())
    draft = matched(client, iid, [21, 24, "service"], discount=220.50, discount_vat=33.08, discount_scope="selected")
    draft["items"][1]["discount_applies"] = True
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)
    lines = by_code(state)
    assert lines["CON1756514EC6"]["allocated_discount"] == "220.50" and lines["CON1756514EC6"]["effective_unit_cost"] == "698.2500"
    assert lines["MIC2055516PRI4"]["discount_eligible"] is False and lines["MIC2055516PRI4"]["effective_unit_cost"] == "1450.0"
    assert state["expected_discount_vat"] == "33.08"
    confirm(app, iid, state)
    assert product("CON1756514EC6")["last_cost_price"] == 698.25 and product("MIC2055516PRI4")["last_cost_price"] == 1450.0


def test_selected_scope_needs_ticked_items_and_enough_value(app, client, auth_headers):
    iid = ready(app, client, selected_invoice(), [21, 24, "service"], discount=220.50, discount_vat=33.08,
                discount_scope="selected")
    with pytest.raises(ReviewError, match="Select the invoice items the discount applies to"):
        preview(app, iid)
    # 5,000 off the Continental line alone (worth 4,410) is impossible, even though the invoice totals reconcile.
    draft = review(client, iid)
    draft.update(discount=5000.00, discount_vat=0, subtotal=5460.00, vat=1569.00, invoice_total=7029.00)
    draft["items"][1]["discount_applies"] = True
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="larger than the items it applies to"):
        preview(app, iid)
    draft = review(client, iid)
    draft.update(discount=220.50, discount_vat=700.00, subtotal=10239.50, vat=869.00, invoice_total=11108.50)
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="VAT of the items it applies to"):
        preview(app, iid)
    assert product("CON1756514EC6")["current_stock"] == 10


def test_vat_inclusive_stock_only_with_labour(app, client, auth_headers):
    data = {**vat_inclusive_labour_invoice(), "subtotal": 3556.20, "vat": 533.43, "invoice_total": 4089.63}
    iid = ready(app, client, data, [22, "service"], discount=103.80, discount_vat=15.57, discount_scope="stock")
    state = preview(app, iid)
    lines = by_code(state)
    assert lines["HAN1956515K435"]["allocated_discount"] == "103.80" and lines["HAN1956515K435"]["effective_unit_cost"] == "839.0500"
    assert lines["LAB-FIT"]["discount_eligible"] is False
    confirm(app, iid, state)
    assert product("HAN1956515K435")["last_cost_price"] == 839.05 and product("HAN1956515K435")["current_stock"] == 7


def test_vat_on_discount_differing_from_line_rates_is_flagged_not_blocked(app, client, auth_headers):
    """Some suppliers charge VAT before a settlement discount: the printed VAT is then the full line VAT."""
    data = {**delivery_discount_invoice(), "invoice_number": "DT-88270", "vat": 1569.00, "invoice_total": 11767.50}
    iid = ready(app, client, data, [21, 24, "service"], discount=261.50, discount_vat=0, discount_scope="invoice")
    state = preview(app, iid)
    assert state["expected_discount_vat"] == "39.23"
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "Check the VAT on the discount: at the VAT rates of the discounted items it would be 39.23" in page
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 1413.75


def test_split_is_exact_to_the_cent():
    shares = _split(Decimal("100.00"), [Decimal(1), Decimal(1), Decimal(1)])
    assert sum(shares) == Decimal("100.00") and sorted(shares) == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]
    shares = _split(Decimal("261.50"), [Decimal("5800"), Decimal("4410"), Decimal("250")])
    assert shares == [Decimal("145.00"), Decimal("110.25"), Decimal("6.25")]
    weights = [Decimal(w) for w in ("0.07", "1234.56", "999.99", "3.33", "45.10")]
    assert sum(_split(Decimal("77.77"), weights)) == Decimal("77.77")


def test_discount_applies_must_be_true_false_or_blank(app, client, auth_headers):
    iid = create(client, selected_invoice())
    draft = matched(client, iid, [21, 24, "service"])
    draft["items"][1]["discount_applies"] = "yes"
    assert save(client, iid, draft).status_code == 400
    draft["items"][1]["discount_applies"] = True
    draft["discount_scope"] = "everything"
    assert save(client, iid, draft).status_code == 400


def test_repeat_confirmation_with_scoped_discount_adds_nothing(app, client, auth_headers):
    iid = ready(app, client, stock_only_invoice(), [21, 24, "service"],
                discount=204.20, discount_vat=30.63, discount_scope="stock")
    state = preview(app, iid)
    confirm(app, iid, state)
    again = confirm(app, iid, state)
    assert again["already_processed"] is True and product("MIC2055516PRI4")["current_stock"] == 10
    assert len(table("SELECT id FROM stock_history WHERE change_type='supplier_invoice'")) == 2
    # A second upload of the same supplier invoice is refused at upload, before any review or stock step.
    with pytest.raises(AssertionError, match="already uploaded"):
        create(client, stock_only_invoice())


# ── In Chrome: discount selection, expanded row and mobile ───────────────────

PASSWORD = "discount-scope-browser-password"


@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    iid = create(client, selected_invoice())
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "iid": iid}
    server.shutdown()


def _open(p, live, viewport):
    try:
        browser = p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(live["base"] + "/login")
    page.fill('input[name="username"]', "testuser"); page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]'); page.wait_for_load_state()
    page.goto(f"{live['base']}/suppliers/invoices/{live['iid']}/review")
    return browser, page, errors


def _match_all(page):
    rows = page.locator(".ir-row")
    for i, code in ((0, "MIC2055516PRI4"), (1, "CON1756514EC6")):
        rows.nth(i).locator(".match-toggle").click()
        page.locator(".ir-detail").nth(i).locator(".match-candidate").filter(has_text=code).click()
    rows.nth(2).locator(".match-toggle").click()
    page.locator(".ir-detail").nth(2).locator(".mark-service").click()
    return rows


def test_discount_selection_in_the_review_screen(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live, {"width": 1440, "height": 900})
        rows = _match_all(page)
        recon = page.locator("#reconciliation")
        expect(page.locator(".ir-disc").first).to_be_hidden()
        page.fill("#discount", "220.50"); page.fill("#discount_vat", "33.08")
        expect(recon).to_contain_text("Choose what the discount applies to.")
        page.select_option("#discount_scope", "selected")
        expect(page.locator(".ir-disc")).to_have_count(3)
        expect(page.locator(".ir-disc").first).to_be_visible()
        expect(recon).to_contain_text("Tick the items the discount applies to.")
        expect(page.locator("#discount-scope-note")).to_contain_text("(0 selected)")
        rows.nth(1).locator(".discount-applies").check()
        expect(recon.locator(".is-bad")).to_have_count(0)
        expect(recon).to_contain_text("Discount spread over 1 item worth 4,410.00 (5.00%).")
        expect(rows.nth(1).locator(".ir-disc-info")).to_have_text("Discount -220.50 · final unit cost 698.25")
        expect(rows.nth(0).locator(".ir-disc-info")).to_have_text("")
        expect(page.locator("#discount-vat-hint")).to_be_hidden()          # 33.08 is what the line's VAT rate gives
        expect(page.locator("#purchase-estimate")).to_have_text("Stock cost ZAR 9,989.50")  # 5800 + 4410 - 220.50
        # Expanded row: every product field, matching controls and the full stock and cost preview.
        rows.nth(1).locator(".ir-expand").click()
        detail = page.locator(".ir-detail").nth(1)
        for field in ("product_description", "product_code", "brand", "tyre_size", "pattern_model", "vat"):
            expect(detail.locator(f'[data-field="{field}"]')).to_be_visible()
        for control in (".product-search", ".propose-product", ".mark-service", ".clear-match"):
            expect(detail.locator(control)).to_be_visible()
        expect(detail.locator(".stock-current")).to_have_text("10")
        expect(detail.locator(".stock-add")).to_have_text("6")
        expect(detail.locator(".stock-after")).to_have_text("16")
        expect(detail.locator(".line-estimate")).to_have_text("4,410.00")
        expect(detail.locator(".line-discount")).to_have_text("-220.50")
        expect(detail.locator(".line-final")).to_have_text("698.25")
        expect(page.locator(".ir-detail").nth(0).locator(".line-discount")).to_have_count(1)
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "9-desktop-discount-selected.png"), full_page=True)
            detail.screenshot(path=os.path.join(SHOTS, "10-expanded-row.png"))
            page.locator(".ir-foot").screenshot(path=os.path.join(SHOTS, "9b-discount-selector.png"))
        # A VAT figure that does not match the line's rate is pointed out with a one-click fix, never applied silently.
        page.fill("#discount_vat", "30.00")
        expect(page.locator("#discount-vat-hint")).to_contain_text("VAT on the discount would be 33.08")
        expect(page.locator("#discount_vat")).to_have_value("30.00")
        expect(recon.locator(".is-bad")).to_have_count(1)
        page.click("#use-expected-vat")
        expect(page.locator("#discount_vat")).to_have_value("33.08")
        expect(page.locator("#discount-vat-hint")).to_be_hidden()
        expect(recon.locator(".is-bad")).to_have_count(0)
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        page.click("#open-confirmation"); page.wait_for_load_state()
        expect(page.locator("body")).to_contain_text("Discount applies to: Selected invoice items only")
        expect(page.locator("table")).to_contain_text("698.2500")
        expect(page.locator("table")).to_contain_text("Not discounted")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "11-confirmation-selected-discount.png"), full_page=True)
        page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("2 products updated")
        assert product("CON1756514EC6")["last_cost_price"] == 698.25 and product("CON1756514EC6")["current_stock"] == 16
        assert not errors, errors
        browser.close()


def test_discount_selection_on_mobile(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live, {"width": 390, "height": 844})
        rows = _match_all(page)
        page.fill("#discount", "220.50"); page.fill("#discount_vat", "33.08")
        page.select_option("#discount_scope", "selected")
        box = rows.nth(1).locator(".ir-disc").bounding_box()
        assert box and box["height"] >= 36                          # comfortable tap target
        tick = rows.nth(1).locator(".discount-applies").bounding_box()
        assert tick["width"] <= 24 and tick["height"] <= 24          # still looks like a checkbox
        rows.nth(1).locator(".ir-disc").click()                    # the whole label is the tap target
        expect(rows.nth(1).locator(".discount-applies")).to_be_checked()
        expect(page.locator("#reconciliation .is-bad")).to_have_count(0)
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
        sel = page.locator("#discount_scope").bounding_box()
        assert sel["x"] + sel["width"] <= 390 and sel["height"] >= 30
        assert page.evaluate("() => { const s = document.getElementById('discount_scope'); return s.scrollWidth <= s.clientWidth + 1 && s.clientWidth >= 300; }")
        rows.nth(1).locator(".ir-expand").click()
        expect(page.locator(".ir-detail").nth(1).locator(".line-final")).to_have_text("698.25")
        if SHOTS:
            rows.nth(1).scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(SHOTS, "12-mobile-discount-row.png"))
            page.locator("#totals").scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(SHOTS, "13-mobile-totals.png"))
        assert not errors, errors
        browser.close()
