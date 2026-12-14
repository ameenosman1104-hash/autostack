"""VAT detection, default and per-line VAT %, overrides, mixed rates, discounts, inclusive and exclusive invoices."""
import copy
import os
import threading
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, _line, create, invoice_png, stock_invoice
from tests.test_supplier_invoice_service_discount import (
    confirm, matched, preview, product, ready, review, save, vat_inclusive_labour_invoice)
from app.services import supplier_invoice_extraction as extraction
from app.services.supplier_invoice_review import ReviewError
from app.services.supplier_invoice_vat import detect, line_vat_problem, vat_from_rate, vat_notices

SHOTS = os.environ.get("SUPPLIER_REVIEW_SHOTS")


def fresh(data):
    """The draft the review screen starts from, built exactly as for a newly extracted invoice."""
    draft = {k: data.get(k) for k in ("supplier_name", "invoice_number", "invoice_date", "subtotal", "vat", "invoice_total",
                                      "line_totals_include_vat")}
    draft["items"] = [{k: i.get(k) for k in ("product_code", "product_description", "quantity", "unit_cost", "line_total", "vat")}
                      for i in data["items"]]
    return detect(draft, data)


def without_line_vat(data, **changes):
    data = copy.deepcopy(data)
    for item in data["items"]:
        item["vat"] = None
    data.update(changes)
    return data


# ── Calculation ──────────────────────────────────────────────────────────────

def test_vat_from_rate_adds_or_extracts_but_never_adds_twice():
    assert vat_from_rate(5800, 15, inclusive=False) == Decimal("870.00")
    assert vat_from_rate(6670, 15, inclusive=True) == Decimal("870.00")          # 6670 already contains 870
    assert vat_from_rate(3979, 15, inclusive=True) == Decimal("519.00")
    assert vat_from_rate(250, 0, inclusive=False) == Decimal("0.00")
    assert vat_from_rate(None, 15, inclusive=False) is None and vat_from_rate(100, None, inclusive=True) is None


# ── Automatic detection (from the existing extraction only) ─────────────────

def test_detects_exclusive_basis_rates_and_default_from_printed_figures():
    draft = fresh({**stock_invoice(), "line_totals_include_vat": None})
    assert (draft["line_totals_include_vat"], draft["line_totals_include_vat_source"]) == (False, "detected")
    assert {(i["vat_rate"], i["vat_rate_source"], i["vat_source"]) for i in draft["items"]} == {("15.00", "detected", "invoice")}
    assert (draft["default_vat_rate"], draft["default_vat_rate_source"]) == ("15.00", "detected")
    assert "Line totals were detected as excluding VAT" in vat_notices(draft)[0]


def test_detects_inclusive_basis():
    draft = fresh({**vat_inclusive_labour_invoice(), "line_totals_include_vat": None})
    assert (draft["line_totals_include_vat"], draft["line_totals_include_vat_source"]) == (True, "detected")
    assert [i["vat_rate"] for i in draft["items"]] == ["15.00", "15.00"]


def test_printed_basis_and_rates_are_labelled_from_invoice():
    data = stock_invoice()
    data["vat_rate"] = 15
    for item in data["items"]:
        item["vat_rate"] = 15
    draft = fresh(data)
    assert draft["line_totals_include_vat_source"] == "invoice" and draft["default_vat_rate_source"] == "invoice"
    assert {i["vat_rate_source"] for i in draft["items"]} == {"invoice"}


def test_missing_line_vat_is_calculated_exclusive():
    draft = fresh(without_line_vat(stock_invoice(), vat_rate=15))
    assert [i["vat"] for i in draft["items"]] == ["870.00", "519.00", "534.15", "661.50", "13.50"]
    assert {(i["vat_source"], i["vat_rate_source"]) for i in draft["items"]} == {("calculated", "default")}
    assert sum(Decimal(i["vat"]) for i in draft["items"]) == Decimal("2598.15")          # verified against the printed VAT
    assert any("VAT was calculated at 15.00%" in n for n in vat_notices(draft))


def test_missing_line_vat_is_extracted_from_inclusive_totals():
    draft = fresh(without_line_vat(vat_inclusive_labour_invoice(), vat_rate=15))
    assert [i["vat"] for i in draft["items"]] == ["519.00", "30.00"]


def test_default_rate_from_invoice_totals_only_when_it_is_a_clean_rate():
    draft = fresh(without_line_vat(stock_invoice()))                       # 2598.15 / 17321.00 = 15.00%
    assert (draft["default_vat_rate"], draft["default_vat_rate_source"]) == ("15.00", "detected")
    assert [i["vat"] for i in draft["items"]][0] == "870.00"
    blended = fresh(without_line_vat(stock_invoice(), vat=2400.00, invoice_total=19721.00))  # 13.86%: not guessed
    assert blended["default_vat_rate"] is None and all(i["vat"] is None for i in blended["items"])
    assert "Enter the invoice's VAT %" in " ".join(vat_notices(blended))


def test_mixed_rates_zero_rated_and_no_guess_between_two_rates():
    data = stock_invoice()
    data["items"][4].update(vat=0.0, vat_treatment="zero_rated")
    data.update(vat=2584.65, invoice_total=19905.65)
    draft = fresh(data)
    assert draft["default_vat_rate"] == "15.00"                             # the one rate the taxed lines share
    assert (draft["items"][4]["vat_rate"], draft["items"][4]["vat_treatment"]) == ("0", "zero_rated")
    two = stock_invoice()
    two["items"][4].update(vat=9.00)                                      # 10% on the valve line
    two.update(vat=2593.65, invoice_total=19914.65)
    two_draft = fresh(two)
    assert two_draft["default_vat_rate"] is None and two_draft["items"][4]["vat_rate"] == "10.00"


def test_supplier_that_charges_no_vat():
    data = without_line_vat(stock_invoice(), vat=0, invoice_total=17321.00, line_totals_include_vat=None)
    draft = fresh(data)
    assert draft["supplier_charges_vat"] is False and draft["line_totals_include_vat"] is False
    assert draft["default_vat_rate"] == "0.00" and {i["vat"] for i in draft["items"]} == {"0.00"}
    assert "No VAT is charged on this invoice." in vat_notices(draft)


def test_printed_rate_that_disagrees_with_printed_vat_is_flagged():
    data = stock_invoice()
    data["items"][0]["vat_rate"] = 14
    draft = fresh(data)
    problem = line_vat_problem(draft["items"][0], False)
    assert "VAT 870.00 does not match 14% of the line total (812.00)" in problem
    assert any(n.startswith("Line 1: VAT 870.00 does not match") for n in vat_notices(draft))


# ── Confirmation safeguards ─────────────────────────────────────────────────

def test_calculated_vat_confirms_and_keeps_exclusive_costs(app, client, auth_headers):
    iid = create(client, without_line_vat(stock_invoice(), vat_rate=15))
    draft = review(client, iid)
    assert draft["default_vat_rate"] == "15.00" and draft["items"][0]["vat_source"] == "calculated"
    for item, pid in zip(draft["items"], (21, 22, None, 24, 25)):
        item.update(match_type="existing" if pid else "new", matched_product_id=pid)
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match=r'tick "VAT checked".*Lines 1, 2, 3, 4, 5: VAT was not printed'):
        preview(app, iid)                                                    # calculated VAT is never confirmed silently
    draft = review(client, iid)
    draft["vat_confirmed"] = True
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)
    assert state["lines"][0]["vat_rate"] == "15" and state["lines"][0]["vat_source"] == "calculated"
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "15% · calculated" in page
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 1450.0 and product("MIC2055516PRI4")["current_stock"] == 10


def test_inclusive_invoice_with_calculated_vat_saves_cost_excluding_vat(app, client, auth_headers):
    iid = create(client, without_line_vat(vat_inclusive_labour_invoice(), vat_rate=15))
    draft = matched(client, iid, [22, "service"])
    assert [i["vat"] for i in draft["items"]] == ["519.00", "30.00"]
    draft["vat_confirmed"] = True
    assert save(client, iid, draft).status_code == 200
    confirm(app, iid, preview(app, iid))
    assert product("HAN1956515K435")["last_cost_price"] == 865.0           # 3,979 incl. VAT less 519 VAT, over 4 units


def test_rate_mismatch_blocks_until_corrected_or_overridden(app, client, auth_headers):
    iid = ready(app, client, stock_invoice(), [21, 22, "new", 24, 25])
    draft = review(client, iid)
    draft["items"][0].update(vat_rate="14", vat_rate_source="manual", vat_source="invoice")
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match=r"Line 1: VAT 870.00 does not match 14% of the line total \(812.00\)"):
        preview(app, iid)
    # A deliberate amount override is accepted, but only because the invoice totals still reconcile.
    draft = review(client, iid)
    draft["items"][0]["vat_source"] = "manual"
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)
    assert state["lines"][0]["vat_source"] == "manual"
    assert "14% · amount edited" in client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    # An override that breaks the printed VAT total is still refused.
    draft = review(client, iid)
    draft["items"][0]["vat"] = "812.00"
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="reconcile"):
        preview(app, iid)
    assert product("MIC2055516PRI4")["current_stock"] == 6


def test_zero_rated_and_exempt_lines_cannot_carry_vat(app, client, auth_headers):
    iid = ready(app, client, stock_invoice(), [21, 22, "new", 24, 25])
    draft = review(client, iid)
    draft["items"][4].update(vat_treatment="exempt", vat_rate="0")
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="Line 5: Exempt items have no VAT"):
        preview(app, iid)


def test_no_vat_supplier_cannot_have_vat_amounts(app, client, auth_headers):
    iid = ready(app, client, stock_invoice(), [21, 22, "new", 24, 25])
    draft = review(client, iid)
    draft["supplier_charges_vat"] = False
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="charging no VAT"):
        preview(app, iid)


def mixed_discount_invoice():
    """A 15% tyre line and an exempt levy, with a 10% discount on the whole invoice."""
    items = [_line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", 2, 1000.00, 2000.00, 300.00),
             {**_line("LEVY", "Tyre recycling levy", None, None, None, 1, 100.00, 100.00, 0.00), "vat_treatment": "exempt"}]
    return {"supplier_name": "Coastal Tyre Wholesale", "invoice_number": "CTW-6001", "invoice_date": "2026-12-14",
            "subtotal": 1890.00, "vat": 270.00, "invoice_total": 2160.00, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": False, "items": items}


def test_mixed_rate_discount_vat_uses_each_lines_rate(app, client, auth_headers):
    iid = ready(app, client, mixed_discount_invoice(), [21, "service"], discount=210.00, discount_vat=30.00,
                discount_scope="invoice")
    state = preview(app, iid)
    assert state["expected_discount_vat"] == "30.00"                     # 15% of the tyre's 200 share; levy is exempt
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "Check the VAT on the discount" not in page and "Exempt" in page
    assert state["lines"][0]["effective_unit_cost"] == "900.0000"
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 900.0 and product("LEVY") is None


def test_flat_discount_vat_on_mixed_rates_is_flagged(app, client, auth_headers):
    data = {**mixed_discount_invoice(), "invoice_number": "CTW-6002", "vat": 268.50, "invoice_total": 2158.50}
    iid = ready(app, client, data, [21, "service"], discount=210.00, discount_vat=31.50, discount_scope="invoice")
    preview(app, iid)
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "it would be 30.00, but 31.5 was entered" in page


def test_old_saved_draft_is_not_changed_by_detection(app, client, auth_headers):
    """Detection runs only for drafts built from a fresh extraction; a saved draft loads exactly as saved."""
    iid = create(client, without_line_vat(stock_invoice(), vat_rate=15))
    draft = review(client, iid)
    for item in draft["items"]:
        item.update(vat=None, vat_source=None, vat_rate=None, vat_rate_source=None)
    draft.update(default_vat_rate=None, default_vat_rate_source=None)
    assert save(client, iid, draft).status_code == 200
    again = review(client, iid)
    assert again["default_vat_rate"] is None and all(i["vat"] is None for i in again["items"])


# ── The existing scan is reused: one AI request per invoice ─────────────────

def test_vat_fields_come_from_the_single_existing_scan(app, client, auth_headers, monkeypatch):
    data = without_line_vat(stock_invoice(), vat_rate=15, line_totals_include_vat=None)
    data.pop("review_flags", None)
    data["items"][4]["vat_treatment"] = "standard"
    parse = Mock(return_value=SimpleNamespace(status="completed", output_parsed=extraction.InvoiceExtraction.model_validate(data)))
    monkeypatch.setattr(extraction.openai, "OpenAI", Mock(return_value=SimpleNamespace(responses=SimpleNamespace(parse=parse), close=Mock())))
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    upload = client.post("/suppliers/invoices/upload", data={"supplier_name": data["supplier_name"], "invoice_number": data["invoice_number"],
                                                              "file": (BytesIO(invoice_png(data)), "invoice.png")})
    iid = upload.json["invoice_id"]
    assert client.post(f"/suppliers/invoices/{iid}/extract").status_code == 200
    assert "VAT percentages only where printed" in parse.call_args.kwargs["instructions"]
    for _ in range(3):
        draft = review(client, iid)
        assert client.get(f"/suppliers/invoices/{iid}/review").status_code == 200
    assert parse.call_count == 1
    assert draft["default_vat_rate_source"] == "invoice" and draft["line_totals_include_vat_source"] == "detected"
    assert draft["items"][0]["vat"] == "870.00" and draft["items"][0]["vat_source"] == "calculated"


# ── In Chrome ───────────────────────────────────────────────────────────────

PASSWORD = "vat-browser-password"


def unprinted_vat_invoice():
    """No line VAT printed and no rate printed; 900 VAT on 6,050 is not a clean rate because the levy is exempt."""
    items = [_line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", 4, 1000.00, 4000.00, None),
             _line("WIL652", "Willard 652 battery", "Willard", None, "652", 1, 2000.00, 2000.00, None),
             _line("LEVY", "Tyre recycling levy", None, None, None, 1, 50.00, 50.00, None)]
    return {"supplier_name": "Atlantic Tyre & Battery", "invoice_number": "ATB-3307", "invoice_date": "2026-12-14",
            "subtotal": 6050.00, "vat": 900.00, "invoice_total": 6950.00, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": False, "items": items}


@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    ids = {"unprinted": create(client, unprinted_vat_invoice()), "printed": create(client, {**stock_invoice(), "line_totals_include_vat": None})}
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", **ids}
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
    return browser, page, errors


def test_vat_controls_in_the_review_screen(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live, {"width": 1440, "height": 900})
        # Printed VAT figures: everything detected and labelled, nothing to do.
        page.goto(f"{live['base']}/suppliers/invoices/{live['printed']}/review")
        expect(page.locator("#basis-source")).to_have_text("Detected")
        expect(page.locator("#line_totals_include_vat")).to_have_value("false")
        expect(page.locator("#default_vat_rate")).to_have_value("15.00")
        expect(page.locator("#default-rate-source")).to_have_text("Detected")
        expect(page.locator(".ir-tag-vat")).to_have_count(0)                   # every line follows the default
        page.locator(".ir-row").first.locator(".ir-expand").click()
        detail = page.locator(".ir-detail").first
        expect(detail.locator(".vat-rate-source")).to_have_text("Detected")
        expect(detail.locator(".vat-source")).to_have_text("From invoice")
        expect(page.locator("#calc-vat")).to_have_text("Calculated 2,598.15")
        status = page.locator("#vat-status")
        expect(status).to_have_class("ir-vat-status is-warn")
        expect(status).to_contain_text("Prices exclude VAT · 15% default. Please check the VAT against the invoice:")
        expect(status).to_contain_text("Prices were worked out as excluding VAT from the invoice totals.")
        if SHOTS:
            page.locator("#totals").screenshot(path=os.path.join(SHOTS, "20-vat-status-needs-check.png"))
        page.check("#vat_confirmed")
        expect(status).to_have_class("ir-vat-status is-ok")
        expect(status).to_contain_text("VAT checked by you.")
        if SHOTS:
            page.locator("#totals").screenshot(path=os.path.join(SHOTS, "19-vat-status-checked.png"))
        page.select_option("#line_totals_include_vat", "false")              # choosing it yourself is your decision
        expect(page.locator("#basis-source")).to_have_text("Edited")
        expect(page.locator("#vat_confirmed")).to_be_hidden()
        expect(status).to_contain_text("VAT read from the invoice and it adds up.")

        # No VAT printed per line: the user sets the default; overrides for mixed rates.
        page.goto(f"{live['base']}/suppliers/invoices/{live['unprinted']}/review")
        rows, recon = page.locator(".ir-row"), page.locator("#reconciliation")
        expect(page.locator("#default_vat_rate")).to_have_value("")             # 14.88% blended: not guessed
        expect(page.locator("#vat-status")).to_have_class("ir-vat-status is-bad")
        expect(recon).to_contain_text("Line VAT and invoice VAT: some values are missing.")
        page.fill("#default_vat_rate", "15")
        expect(page.locator("#default-rate-source")).to_have_text("Edited")
        expect(rows.nth(0).locator(".ir-tag-vat")).to_have_text("VAT calculated")
        expect(page.locator("#calc-vat")).to_have_text("Calculated 907.50")
        expect(page.locator("#calc-vat")).to_have_class("ir-calc is-bad")
        expect(recon).to_contain_text("Line VAT adds up to 907.50 = 907.50, but the invoice VAT is 900.00.")
        # The levy is exempt.
        rows.nth(2).locator(".ir-expand").click()
        levy = page.locator(".ir-detail").nth(2)
        levy.locator('[data-field="vat_treatment"]').select_option("exempt")
        expect(levy.locator('[data-field="vat"]')).to_have_value("0.00")
        expect(levy.locator('[data-field="vat_rate"]')).to_have_value("0")
        expect(rows.nth(2).locator(".ir-tag-vat")).to_have_text("Exempt")
        expect(page.locator("#calc-vat")).to_have_class("ir-calc is-ok")
        expect(recon.locator(".is-bad")).to_have_count(0)
        # Individual VAT amount override, clearly marked, with a way back.
        rows.nth(0).locator(".ir-expand").click()
        tyre = page.locator(".ir-detail").nth(0)
        expect(tyre.locator(".vat-rate-source")).to_have_text("Default %")
        expect(tyre.locator(".vat-source")).to_have_text("Calculated")
        tyre.locator('[data-field="vat"]').fill("601")
        expect(tyre.locator(".vat-source")).to_have_text("Edited")
        expect(tyre.locator(".vat-note")).to_have_text("Edited amount. At 15% it would be 600.00.")
        expect(rows.nth(0).locator(".ir-tag-vat")).to_have_text("VAT edited")
        expect(rows.nth(0).locator(".ir-tag-vat")).to_have_class("ir-tag-vat is-manual")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "14-vat-overrides.png"), full_page=True)
            tyre.screenshot(path=os.path.join(SHOTS, "15-vat-expanded-row.png"))
        tyre.locator(".use-calculated-vat").click()
        expect(tyre.locator('[data-field="vat"]')).to_have_value("600.00")
        # Individual VAT % override.
        rows.nth(1).locator(".ir-expand").click()
        battery = page.locator(".ir-detail").nth(1)
        battery.locator('[data-field="vat_rate"]').fill("14")
        expect(battery.locator('[data-field="vat"]')).to_have_value("280.00")
        expect(rows.nth(1).locator(".ir-tag-vat")).to_have_text("VAT 14%")
        # Apply to all replaces the overrides only after confirmation.
        page.once("dialog", lambda d: d.dismiss())
        page.click("#apply-vat-all")
        expect(battery.locator('[data-field="vat"]')).to_have_value("280.00")
        page.once("dialog", lambda d: (assert_text(d.message, "replaces 2 lines"), d.accept()))
        page.click("#apply-vat-all")
        expect(battery.locator('[data-field="vat"]')).to_have_value("300.00")
        expect(levy.locator('[data-field="vat"]')).to_have_value("7.50")
        expect(page.locator("#review-message")).to_have_text("Applied 15% VAT to all 3 lines. Check the totals below.")
        levy.locator('[data-field="vat_treatment"]').select_option("exempt")
        # Changing the VAT basis recalculates calculated VAT: extracted from inclusive totals, not added again.
        page.select_option("#line_totals_include_vat", "true")
        expect(tyre.locator('[data-field="vat"]')).to_have_value("521.74")
        page.select_option("#line_totals_include_vat", "false")
        expect(tyre.locator('[data-field="vat"]')).to_have_value("600.00")
        expect(recon.locator(".is-bad")).to_have_count(0)
        status = page.locator("#vat-status")
        expect(status).to_have_class("ir-vat-status is-warn")
        expect(status).to_contain_text("Lines 1, 2, 3: VAT was not printed and was calculated from the VAT %.")
        page.check("#vat_confirmed")
        expect(status).to_have_class("ir-vat-status is-ok")
        # Editing VAT afterwards asks for the check again.
        tyre.locator('[data-field="vat_rate"]').fill("15.00")
        expect(page.locator("#vat_confirmed")).not_to_be_checked()
        expect(status).to_have_class("ir-vat-status is-warn")
        page.check("#vat_confirmed")
        # Match, save and confirm.
        tyre.locator(".match-candidate").filter(has_text="MIC2055516PRI4").click()
        battery.locator(".propose-product").click()
        levy.locator(".mark-service").click()                         # the levy's row is still open
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, "16-vat-ready.png"), full_page=True)
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        page.click("#open-confirmation"); page.wait_for_load_state()
        expect(page.locator("table")).to_contain_text("15% · calculated")
        expect(page.locator("table")).to_contain_text("Exempt")
        page.locator(".approve-new").check(); page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("Stock added successfully")
        assert product("MIC2055516PRI4")["last_cost_price"] == 1000.0 and product("WIL652")["last_cost_price"] == 2000.0
        assert product("LEVY") is None
        assert not errors, errors
        browser.close()


def assert_text(message, expected):
    assert expected in message, message


def test_vat_controls_on_mobile(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live, {"width": 390, "height": 844})
        page.goto(f"{live['base']}/suppliers/invoices/{live['unprinted']}/review")
        page.fill("#default_vat_rate", "15")
        button = page.locator("#apply-vat-all").bounding_box()
        assert button["height"] >= 30 and button["x"] + button["width"] <= 390
        field = page.locator("#default_vat_rate").bounding_box()
        centre = lambda box: box["y"] + box["height"] / 2
        assert field["width"] >= 70 and abs(centre(field) - centre(button)) < 4    # input and button share one line
        page.locator(".ir-row").nth(2).locator(".ir-expand").click()
        levy = page.locator(".ir-detail").nth(2)
        levy.locator('[data-field="vat_treatment"]').select_option("zero_rated")
        expect(levy.locator('[data-field="vat"]')).to_have_value("0.00")
        expect(page.locator("#reconciliation .is-bad")).to_have_count(0)
        expect(levy.locator(".use-calculated-vat")).to_be_hidden()
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
        if SHOTS:
            page.locator(".ir-meta").scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(SHOTS, "17-mobile-vat-header.png"))
            levy.locator(".ir-vat").scroll_into_view_if_needed()
            page.screenshot(path=os.path.join(SHOTS, "18-mobile-vat-row.png"))
        assert not errors, errors
        browser.close()


def test_which_vat_needs_the_users_check():
    from app.services.supplier_invoice_vat import needs_vat_confirmation
    printed = fresh(stock_invoice())                                       # basis and every line VAT printed
    assert needs_vat_confirmation(printed) == []
    detected = fresh({**stock_invoice(), "line_totals_include_vat": None})
    assert needs_vat_confirmation(detected) == ["Prices were worked out as excluding VAT from the invoice totals."]
    detected["line_totals_include_vat_source"] = "manual"                  # the user chose it
    assert needs_vat_confirmation(detected) == []
    odd = stock_invoice()
    odd["items"][0]["vat"] = 833.75                                        # 14.375%: probably misread
    odd.update(vat=2561.90, invoice_total=19882.90)
    assert needs_vat_confirmation(fresh(odd)) == ["Line 1: the printed VAT works out to 14.38%, which is unusual."]
    no_vat = fresh(without_line_vat(stock_invoice(), vat=0, invoice_total=17321.00, line_totals_include_vat=None))
    assert needs_vat_confirmation(no_vat)[0].startswith("The invoice does not say that no VAT is charged")
    stated = without_line_vat(stock_invoice(), vat=0, invoice_total=17321.00, supplier_charges_vat=False)
    assert fresh(stated)["line_totals_include_vat_source"] == "invoice"
    assert needs_vat_confirmation(fresh(stated)) == []                     # stated on the invoice: nothing to check


def test_drafts_without_vat_detail_need_no_vat_check(app, client, auth_headers):
    """Drafts saved before VAT detail existed carry no sources, so nothing new is asked of them."""
    from app.services.supplier_invoice_vat import needs_vat_confirmation
    old = {"items": [{"vat": "870.00", "line_total": "5800.00"}], "line_totals_include_vat": False}
    assert needs_vat_confirmation(old) == []
