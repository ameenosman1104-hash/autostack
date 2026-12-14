"""Stage 2: non-stock lines and invoice-level discounts on supplier invoices. Synthetic, realistic invoices."""
import json
import os
import threading
from decimal import Decimal

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, _line, create
from app.services.supplier_invoice_confirmation import _digest, confirm_invoice, confirmation_preview
from app.services.supplier_invoice_review import ReviewError
from app.tenant_db import get_conn

SHOTS = os.environ.get("SUPPLIER_REVIEW_SHOTS")


def delivery_discount_invoice():
    """VAT-exclusive lines, a delivery charge and a 2.5% settlement discount on the whole invoice."""
    items = [
        _line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", 4, 1450.00, 5800.00, 870.00),
        _line("CON1756514EC6", "Continental EcoContact 6 175/65R14 82T", "Continental", "175/65R14", "EcoContact 6", 6, 735.00, 4410.00, 661.50),
        _line("DEL", "Delivery - Durban metro", None, None, None, 1, 250.00, 250.00, 37.50),
    ]
    return {"supplier_name": "Durun Tyre Distributors", "invoice_number": "DT-88240", "invoice_date": "2026-12-13",
            "subtotal": 10198.50, "discount": 261.50, "vat": 1529.77, "invoice_total": 11728.27, "currency": "ZAR",
            "page_count": 1, "line_totals_include_vat": False, "items": items}


def vat_inclusive_labour_invoice():
    """Line totals printed including VAT, with a fitting labour line."""
    items = [
        _line("HAN1956515K435", "Hankook Kinergy Eco2 195/65R15 91H", "Hankook", "195/65R15", "Kinergy Eco2", 4, 865.00, 3979.00, 519.00),
        _line("LAB-FIT", "Fitting and balancing labour", None, None, None, 1, 200.00, 230.00, 30.00),
    ]
    return {"supplier_name": "Coastal Tyre Wholesale", "invoice_number": "CTW-5512", "invoice_date": "2026-12-11",
            "subtotal": 3660.00, "vat": 549.00, "invoice_total": 4209.00, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": True, "items": items}


def vat_inclusive_discount_invoice():
    items = [_line("BRI2254517T005", "Bridgestone Turanza T005 225/45R17 94W", "Bridgestone", "225/45R17", "Turanza T005", 2, 1780.50, 4095.15, 534.15)]
    return {"supplier_name": "Bay Tyre Supply", "invoice_number": "BTS-0091", "invoice_date": "2026-12-10",
            "subtotal": 3461.00, "vat": 519.15, "invoice_total": 3980.15, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": True, "items": items}


def review(client, iid):
    response = client.get(f"/suppliers/invoices/{iid}/review-data")
    assert response.status_code == 200, response.json
    return response.json["draft"]


def save(client, iid, draft):
    return client.post(f"/suppliers/invoices/{iid}/review", json=draft)


def matched(client, iid, kinds, **totals):
    """kinds: per line, a product id, 'new' or 'service'."""
    draft = review(client, iid)
    for item, kind in zip(draft["items"], kinds):
        if kind in ("new", "service", "unresolved"):
            item.update(match_type=kind, matched_product_id=None)
        else:
            item.update(match_type="existing", matched_product_id=kind)
    draft.update(totals)
    return draft


def ready(app, client, data, kinds, **totals):
    iid = create(client, data)
    response = save(client, iid, matched(client, iid, kinds, **totals))
    assert response.status_code == 200, response.json
    return iid


def preview(app, iid):
    with app.app_context():
        return confirmation_preview(TID, iid)


def confirm(app, iid, state):
    with app.app_context():
        return confirm_invoice(TID, iid, {"token": state["token"], "confirmed": True,
                                          "approved_new_lines": [l["index"] for l in state["lines"] if l["new"]]}, "owner")


def product(code):
    conn = get_conn(TID)
    try:
        row = conn.execute("SELECT * FROM products WHERE code=?", (code,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def table(sql):
    conn = get_conn(TID)
    try:
        return [dict(r) for r in conn.execute(sql)]
    finally:
        conn.close()


def test_delivery_line_and_discount_vat_exclusive(app, client, auth_headers):
    iid = ready(app, client, delivery_discount_invoice(), [21, 24, "service"], discount=261.50, discount_vat=39.23,
                discount_scope="invoice")
    state = preview(app, iid)
    service = state["lines"][2]
    assert service["service"] is True and service["product_id"] is None and service["projected_stock"] is None
    # 2.5% discount spread over all lines by value: each line cost 97.5% of its printed unit cost.
    assert [l["effective_unit_cost"] for l in state["lines"]] == ["1413.7500", "716.6250", "243.7500"]
    products_before = len(table("SELECT id FROM products"))

    result = confirm(app, iid, state)
    assert result["products_updated"] == 2 and result["discount"] == "261.5" and result["discount_vat"] == "39.23"
    assert product("MIC2055516PRI4")["current_stock"] == 10 and product("CON1756514EC6")["current_stock"] == 16
    assert product("MIC2055516PRI4")["last_cost_price"] == 1413.75 and product("CON1756514EC6")["last_cost_price"] == 716.625
    assert len(table("SELECT id FROM products")) == products_before          # delivery never becomes a product
    movements = table("SELECT product_code, change_by FROM stock_history WHERE change_type='supplier_invoice'")
    assert sorted((m["product_code"], m["change_by"]) for m in movements) == [("CON1756514EC6", 6.0), ("MIC2055516PRI4", 4.0)]
    assert [l.get("service", False) for l in result["lines"]] == [False, False, True]

    # Repeating the same confirmation adds nothing.
    again = confirm(app, iid, state)
    assert again["already_processed"] is True
    assert product("MIC2055516PRI4")["current_stock"] == 10
    assert len(table("SELECT id FROM stock_history WHERE change_type='supplier_invoice'")) == 2

    page = client.get(f"/suppliers/invoices/{iid}/details").get_data(as_text=True)
    assert "Non-stock" in page and "Some linked stock movement records are unavailable" not in page
    processed = client.get(f"/suppliers/invoices/{iid}/processed").get_data(as_text=True)
    assert "Discount: -261.5" in processed and "Non-stock" in processed


def test_vat_inclusive_invoice_with_labour_line(app, client, auth_headers):
    iid = ready(app, client, vat_inclusive_labour_invoice(), [22, "service"])
    state = preview(app, iid)
    assert [l["effective_unit_cost"] for l in state["lines"]] == ["865.0", "200.0"]
    confirm(app, iid, state)
    hankook = product("HAN1956515K435")
    assert hankook["current_stock"] == 7 and hankook["last_cost_price"] == 865.0
    assert product("LAB-FIT") is None


def test_vat_inclusive_invoice_with_discount(app, client, auth_headers):
    iid = ready(app, client, vat_inclusive_discount_invoice(), ["new"], discount=100.00, discount_vat=15.00, discount_scope="invoice")
    state = preview(app, iid)
    expected = (Decimal("1780.50") * Decimal("3461") / Decimal("3561")).quantize(Decimal("0.0001"))
    assert state["lines"][0]["effective_unit_cost"] == str(expected) == "1730.5000"
    confirm(app, iid, state)
    created = product("BRI2254517T005")
    assert created["current_stock"] == 2 and created["last_cost_price"] == 1730.5


@pytest.mark.parametrize("change, message", [
    ({"discount": 261.50, "discount_vat": None}, "Enter the VAT on the discount"),
    ({"discount": None, "discount_vat": 39.23}, "Enter the discount amount excluding VAT"),
    ({"discount": 200.00, "discount_vat": 39.23}, "must reconcile with the invoice subtotal and VAT"),
    ({"discount": 261.50, "discount_vat": 30.00}, "must reconcile with the invoice subtotal and VAT"),
    ({"discount": 20000.00, "discount_vat": 0, "subtotal": 0, "vat": 1569.00, "invoice_total": 1569.00}, "larger than the invoice lines"),
    ({"discount_scope": None}, "Choose what the discount applies to"),
])
def test_discount_discrepancies_block_confirmation(app, client, auth_headers, change, message):
    iid = ready(app, client, delivery_discount_invoice(), [21, 24, "service"], discount=261.50, discount_vat=39.23,
                discount_scope="invoice")
    draft = review(client, iid)
    draft.update(change)
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match=message):
        preview(app, iid)
    assert product("MIC2055516PRI4")["current_stock"] == 6


def test_service_only_invoice_and_unmarked_lines_are_refused(app, client, auth_headers):
    iid = ready(app, client, vat_inclusive_labour_invoice(), ["service", "service"])
    with pytest.raises(ReviewError, match="no stock lines"):
        preview(app, iid)
    iid = ready(app, client, {**delivery_discount_invoice(), "invoice_number": "DT-88241"}, [21, 24, "unresolved"],
                discount=261.50, discount_vat=39.23, discount_scope="invoice")
    draft = review(client, iid)
    draft["items"][2].update(match_type="unresolved", matched_product_id=None)
    save(client, iid, draft)
    with pytest.raises(ReviewError, match="mark it as non-stock"):
        preview(app, iid)


def test_service_line_cannot_carry_a_product(app, client, auth_headers):
    iid = create(client, vat_inclusive_labour_invoice())
    draft = matched(client, iid, [22, "service"])
    draft["items"][1]["matched_product_id"] = 22
    response = save(client, iid, draft)
    assert response.status_code == 400 and "Only an explicitly selected existing product" in response.json["error"]


def test_drafts_saved_before_discounts_still_confirm_with_the_same_fingerprint(app, client, auth_headers):
    from tests.supplier_invoice_samples import stock_invoice
    data = stock_invoice()
    iid = create(client, data)
    # A draft exactly as the previous version stored it: no discount keys, no service lines.
    old = {"version": 1, **{k: data[k] for k in ("supplier_name", "invoice_number", "invoice_date", "subtotal", "vat",
                                                 "invoice_total", "line_totals_include_vat")},
           "items": [{k: item[k] for k in ("product_code", "product_description", "brand", "tyre_size", "pattern_model",
                                           "quantity", "unit_cost", "line_total", "vat")} for item in data["items"]]}
    for item, pid in zip(old["items"], (21, 22, None, 24, 25)):
        item.update(match_type="existing" if pid else "new", matched_product_id=pid)
    conn = get_conn(TID)
    conn.execute("INSERT INTO supplier_invoice_reviews (supplier_invoice_id, version, draft_json, updated_by) VALUES (?,?,?,?)",
                 (iid, 1, json.dumps(old), "owner"))
    conn.execute("UPDATE supplier_invoices SET status='reviewed' WHERE id=?", (iid,))
    conn.commit(); conn.close()
    assert client.get(f"/suppliers/invoices/{iid}/review").status_code == 200
    state = preview(app, iid)
    # The fingerprint is computed exactly as before discounts existed (no discount keys in the hashed draft).
    from app.services.supplier_invoice_review import ReviewDraft
    dumped = ReviewDraft.model_validate(old).model_dump(mode="json")
    from app.services.supplier_invoice_confirmation import LATER_DRAFT_FIELDS, LATER_LINE_FIELDS
    assert {"discount", "discount_vat", "discount_scope", "default_vat_rate", "supplier_charges_vat"} <= set(LATER_DRAFT_FIELDS)
    assert all(dumped.pop(key) is None for key in LATER_DRAFT_FIELDS)
    for item in dumped["items"]:
        assert all(item.pop(key) is None for key in LATER_LINE_FIELDS)
    # What is hashed is exactly the field set drafts had before this change.
    assert set(dumped) == {"version", "supplier_name", "invoice_number", "invoice_date", "subtotal", "vat",
                           "invoice_total", "line_totals_include_vat", "items"}
    assert all(set(item) == {"product_code", "product_description", "brand", "tyre_size", "pattern_model", "quantity",
                             "unit_cost", "line_total", "vat", "match_type", "matched_product_id"} for item in dumped["items"])
    with app.app_context():
        from app.services.supplier_invoice_confirmation import _serializer
        signed = _serializer().loads(state["token"])
    products = [{k: product(code)[k] for k in ("id", "code", "name", "extra_data", "category", "unit", "brand", "tyre_size", "pattern", "condition")}
                for code in ("MIC2055516PRI4", "HAN1956515K435")] + [{"new_code": "bri2254517t005"}] + \
               [{k: product(code)[k] for k in ("id", "code", "name", "extra_data", "category", "unit", "brand", "tyre_size", "pattern", "condition")}
                for code in ("CON1756514EC6", "VALVE-TR414")]
    assert signed["hash"] == _digest({"draft": dumped, "products": products})
    assert all(l["effective_unit_cost"] == l["unit_cost"] for l in state["lines"])
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 1450.0


# ── In Chrome ───────────────────────────────────────────────────────────────

PASSWORD = "service-discount-browser-password"


@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    iid = create(client, delivery_discount_invoice())
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "iid": iid}
    server.shutdown()


def test_non_stock_and_discount_in_the_review_screen(live):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(live["base"] + "/login")
        page.fill('input[name="username"]', "testuser"); page.fill('input[name="password"]', PASSWORD)
        page.click('button[type="submit"]'); page.wait_for_load_state()
        page.goto(f"{live['base']}/suppliers/invoices/{live['iid']}/review")

        rows = page.locator(".ir-row")
        recon = page.locator("#reconciliation")
        # The printed discount is not yet entered: the mismatch is shown, not assumed away.
        expect(recon).to_contain_text("Lines add up to 10,460.00 = 10,460.00, but the subtotal is 10,198.50.")
        for i, code in ((0, "MIC2055516PRI4"), (1, "CON1756514EC6")):
            rows.nth(i).locator(".match-toggle").click()
            page.locator(".ir-detail").nth(i).locator(".match-candidate").filter(has_text=code).click()
        rows.nth(2).locator(".match-toggle").click()
        page.locator(".ir-detail").nth(2).locator(".mark-service").click()
        expect(rows.nth(2).locator(".match-toggle")).to_have_text("Non-stock")
        expect(rows.nth(2).locator(".ir-stock")).to_have_text("No stock change")
        expect(page.locator("#line-status")).to_contain_text("1 non-stock")

        page.fill("#discount", "261.50")
        expect(recon).to_contain_text("Enter the VAT on the discount (0 if it has none).")
        page.fill("#discount_vat", "39.23")
        expect(recon).to_contain_text("Choose what the discount applies to.")     # never assumed
        page.select_option("#discount_scope", "invoice")
        expect(recon.locator(".is-bad")).to_have_count(0)
        expect(recon).to_contain_text("Discount spread over 3 items worth 10,460.00 (2.50%).")
        expect(recon).to_contain_text("Lines less discount 261.50 equal the subtotal (10,198.50).")
        expect(recon).to_contain_text("Line VAT less VAT on discount 39.23 equals the invoice VAT (1,529.77).")
        expect(page.locator("#purchase-estimate")).to_have_text("Stock cost ZAR 9,954.75")   # (5800 + 4410) × 0.975
        expect(page.locator("#estimate-note")).to_contain_text("after discount")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "7-desktop-service-discount.png"), full_page=True)

        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        page.click("#open-confirmation"); page.wait_for_load_state()
        expect(page.locator("table")).to_contain_text("Non-stock: stock unchanged")
        expect(page.locator("table")).to_contain_text("1413.7500")
        expect(page.locator("body")).to_contain_text("Discount: -261.5")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "8-confirmation-service-discount.png"), full_page=True)
        page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("2 products updated")
        assert product("MIC2055516PRI4")["current_stock"] == 10 and product("DEL") is None
        assert not errors, errors
        browser.close()
