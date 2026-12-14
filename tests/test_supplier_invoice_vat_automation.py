"""VAT automation: invoices that print the VAT %, the VAT and the price basis are filled in and need no check; missing
or ambiguous VAT details are left unconfirmed for the user, and 15% or 0% is never assumed."""
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app.services.supplier_invoice_review import ReviewError
from app.services.supplier_invoice_vat import needs_vat_confirmation
from tests.supplier_invoice_samples import TID, _line
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.test_supplier_invoice_review_fixes import PASSWORD, _open, create, old_scan
from tests.test_supplier_invoice_service_discount import preview, product, review, save


def tyre(code, qty, unit, total, vat, **extra):
    return {**_line(code, f"Tyre {code}", "Michelin", "205/55R16", "Primacy 4", qty, unit, total, vat), **extra}


def scan(number, items, subtotal, vat, total, inclusive, **extra):
    return {**old_scan(number, items, subtotal, vat, total, inclusive, "2026-12-13"), **extra}


def printed_exclusive():
    """Prints 15%, prices excluding VAT and the invoice VAT, but no VAT per line (common on SA invoices)."""
    return scan("VA-1", [tyre("MIC2055516PRI4", 4, 1450, 5800, None), tyre("HAN1956515K435", 2, 500, 1000, None)],
                6800, 1020, 7820, False, vat_rate=15)


def printed_inclusive():
    return scan("VA-2", [tyre("MIC2055516PRI4", 4, 1667.5, 6670, None), tyre("HAN1956515K435", 2, 575, 1150, None)],
                6800, 1020, 7820, True, vat_rate=15)


def matched(client, iid, unit_costs=None):
    draft = review(client, iid)
    for index, (item, pid) in enumerate(zip(draft["items"], (21, 22))):
        item.update(match_type="existing", matched_product_id=pid)
        if unit_costs:
            item["unit_cost"] = unit_costs[index]
    assert save(client, iid, draft).status_code == 200
    return draft


def test_fully_printed_vat_is_filled_in_and_needs_no_check(app, client, auth_headers):
    iid = create(client, printed_exclusive())
    draft = matched(client, iid)
    assert (draft["line_totals_include_vat"], draft["line_totals_include_vat_source"]) == (False, "invoice")
    assert (draft["default_vat_rate"], draft["default_vat_rate_source"]) == ("15.00", "invoice")
    assert [(i["vat"], i["vat_source"]) for i in draft["items"]] == [("870.00", "calculated"), ("150.00", "calculated")]
    assert needs_vat_confirmation(draft) == []
    state = preview(app, iid)                                       # no "VAT checked" tick needed
    assert [l["effective_unit_cost"] for l in state["lines"]] == ["1450", "500"]


def test_calculated_vat_that_does_not_add_up_to_the_printed_vat_is_still_checked(app, client, auth_headers):
    """The levy is exempt but not marked so: VAT calculated at 15% on it (1,020) exceeds the printed 870."""
    data = scan("VA-3", [tyre("MIC2055516PRI4", 4, 1450, 5800, None), tyre("HAN1956515K435", 2, 500, 1000, None)],
                6800, 870, 7670, False, vat_rate=15)
    draft = matched(client, create(client, data))
    assert needs_vat_confirmation(draft) == ["Lines 1, 2: VAT was not printed and was calculated from the VAT %."]


@pytest.mark.parametrize("change, reason", [
    ({"vat_rate": None}, "Line 1: VAT was not printed and was calculated"),                  # rate only worked out
    ({"line_totals_include_vat": None}, "Prices were worked out as excluding VAT"),         # basis only worked out
])
def test_details_not_printed_still_need_a_check(app, client, auth_headers, change, reason):
    data = {**scan("VA-4", [tyre("MIC2055516PRI4", 4, 1450, 5800, None)], 5800, 870, 6670, False, vat_rate=15), **change}
    iid = create(client, data)
    draft = matched(client, iid)
    assert any(r.startswith(reason) for r in needs_vat_confirmation(draft))
    with pytest.raises(ReviewError, match='tick "VAT checked"'):
        preview(app, iid)


def create_blank_totals(client, data):
    """Upload with an image drawn from filled-in totals, then store the extraction with the totals left blank."""
    import tests.supplier_invoice_samples as samples
    filled = {**data, "subtotal": data["subtotal"] or 5800, "vat": data["vat"] or 0, "invoice_total": data["invoice_total"] or 5800,
              "items": [{**i, "vat": i["vat"] or 0} for i in data["items"]]}
    draw = samples.invoice_png
    samples.invoice_png = lambda _: draw(filled)
    try:
        return samples.create(client, data)
    finally:
        samples.invoice_png = draw


@pytest.mark.parametrize("subtotal, total", [(5800, None), (None, 5800), (5800, 5800)])
def test_one_total_or_equal_totals_leave_the_basis_for_the_user(app, client, auth_headers, subtotal, total):
    data = scan("VA-5", [tyre("MIC2055516PRI4", 4, 1450, 5800, None)], subtotal, None, total, None)
    draft = review(client, create_blank_totals(client, data))
    assert draft["line_totals_include_vat"] is None and draft.get("line_totals_include_vat_source") is None
    assert draft["default_vat_rate"] is None and draft["supplier_charges_vat"] is None   # neither 15% nor 0%
    assert draft["items"][0]["vat"] is None and draft["items"][0]["vat_rate"] is None


# ── In Chrome ───────────────────────────────────────────────────────────────

@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    ids = {"inclusive": create(client, printed_inclusive())}
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "client": client, **ids}
    server.shutdown()


def test_printed_inclusive_invoice_goes_to_stock_without_manual_vat_work(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.goto(f"{live['base']}/suppliers/invoices/{live['inclusive']}/review")
        rows = page.locator(".ir-row")
        expect(page.locator("#line_totals_include_vat")).to_have_value("true")
        expect(page.locator("#basis-source")).to_have_text("From invoice")
        expect(page.locator("#default_vat_rate")).to_have_value("15.00")
        expect(page.locator("#default-rate-source")).to_have_text("From invoice")
        expect(page.locator("#vat-status")).to_have_class("ir-vat-status is-ok")
        expect(page.locator(".ir-vat-confirm").first).to_be_hidden()           # no "VAT checked" tick asked for
        expect(rows.nth(0).locator(".ir-unit-alt")).to_have_text("Stock cost 1,450.00")
        expect(rows.nth(1).locator(".ir-unit-alt")).to_have_text("Stock cost 500.00")
        expect(page.locator("#reconciliation .is-bad")).to_have_count(0)
        for index, code in ((0, "MIC2055516PRI4"), (1, "HAN1956515K435")):
            rows.nth(index).locator(".match-toggle").click()
            page.locator(".ir-detail").nth(index).locator(".match-candidate").filter(has_text=code).click()
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        page.click("#open-confirmation"); page.wait_for_load_state()
        page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("Stock added successfully")
        assert product("MIC2055516PRI4")["last_cost_price"] == 1450.0
        assert product("HAN1956515K435")["last_cost_price"] == 500.0
        assert not errors, errors
        browser.close()
