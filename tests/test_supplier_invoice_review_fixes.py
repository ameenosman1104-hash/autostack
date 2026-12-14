"""Live-testing fixes: VAT-inclusive unit prices, stale VAT after clearing a VAT %, and printed invoice dates.

Every invoice here uses the extraction format from before 1925f44 (no VAT %, treatment or VAT-charged fields, and the
date kept as printed), as stored for invoices scanned before that release."""
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

import tests.supplier_invoice_samples as samples
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, _line
from tests.test_supplier_invoice_service_discount import confirm, preview, product, review, save
from app.services.supplier_invoice_review import ReviewError, normalise_date


def old_scan(number, items, subtotal, vat, total, inclusive, printed_date="13 December 2026"):
    return {"supplier_name": "Durun Tyre Distributors", "invoice_number": number, "invoice_date": printed_date,
            "subtotal": subtotal, "vat": vat, "invoice_total": total, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": inclusive, "items": items, "warnings": [], "review_flags": []}


def michelin(qty, unit, total, vat):
    return _line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", qty, unit, total, vat)


def unprinted_vat_scan():
    """The reported case: R5,800 line, no VAT read per line or in total, VAT basis not read."""
    return old_scan("DT-90001", [michelin(4, 1450.00, 5800.00, None)], 5800.00, None, None, None)


def inclusive_scan():
    """VAT-inclusive invoice: printed unit price R1,667.50 incl. VAT, line R6,670 incl. R870 VAT."""
    return old_scan("DT-90002", [michelin(4, 1667.50, 6670.00, 870.00)], 5800.00, 870.00, 6670.00, True)


def create(client, data):
    """Upload with a drawable image; store exactly the old-format extraction."""
    filled = {**data, "vat": data["vat"] or 0.0, "invoice_total": data["invoice_total"] or data["subtotal"],
              "items": [{**i, "vat": i["vat"] or 0.0} for i in data["items"]]}
    draw = samples.invoice_png
    samples.invoice_png = lambda _: draw(filled)
    try:
        return samples.create(client, data)
    finally:
        samples.invoice_png = draw


# ── Dates ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("printed, iso", [
    ("13 December 2026", "2026-12-13"), ("13 Dec 2026", "2026-12-13"), ("13th December 2026", "2026-12-13"),
    ("December 13, 2026", "2026-12-13"), ("13-Dec-26", "2026-12-13"), ("13/12/2026", "2026-12-13"),
    ("2026/12/13", "2026-12-13"), ("2026-12-13", "2026-12-13"), ("13.12.2026", "2026-12-13"), ("7/7/2026", "2026-07-07")])
def test_unambiguous_printed_dates_normalise(printed, iso):
    assert normalise_date(printed) == iso


@pytest.mark.parametrize("printed, message", [("05/06/2026", "could be read two ways"), ("31/02/2026", "not a real date"),
                                              ("next Tuesday", "not recognised")])
def test_ambiguous_or_invalid_dates_are_not_guessed(printed, message):
    with pytest.raises(ValueError, match=message):
        normalise_date(printed)


def test_previously_scanned_printed_date_is_normalised_for_review(app, client, auth_headers):
    iid = create(client, unprinted_vat_scan())
    assert review(client, iid)["invoice_date"] == "2026-12-13"
    ambiguous = create(client, {**unprinted_vat_scan(), "invoice_number": "DT-90009", "invoice_date": "05/06/2026"})
    assert review(client, ambiguous)["invoice_date"] == "05/06/2026"          # left as printed for the user to choose


def test_server_still_only_saves_iso_dates(app, client, auth_headers):
    iid = create(client, unprinted_vat_scan())
    draft = review(client, iid)
    draft["invoice_date"] = "13 December 2026"
    response = save(client, iid, draft)
    assert response.status_code == 400 and "YYYY-MM-DD" in response.json["error"]


# ── No stray VAT rate on previously scanned invoices ────────────────────────

def test_previously_scanned_invoice_gets_no_invented_rate(app, client, auth_headers):
    draft = review(client, create(client, unprinted_vat_scan()))
    assert draft["default_vat_rate"] is None
    # Only the subtotal is printed (no VAT, no total), which cannot show whether prices include VAT: left for the user.
    assert draft["line_totals_include_vat"] is None and draft.get("line_totals_include_vat_source") is None
    assert draft["items"][0]["vat"] is None and draft["items"][0]["vat_rate"] is None


def test_vat_calculated_from_a_removed_rate_cannot_be_confirmed(app, client, auth_headers):
    """A draft saved with the stray value (VAT calculated at 1%, VAT % since cleared) is stopped, not confirmed."""
    data = old_scan("DT-90003", [michelin(4, 1450.00, 5800.00, None)], 5742.57, 57.43, 5800.00, True, "2026-12-13")
    iid = create(client, data)
    draft = review(client, iid)
    draft["items"][0].update(vat="57.43", vat_source="calculated", vat_rate=None, vat_rate_source=None,
                             unit_cost="1435.6425", match_type="existing", matched_product_id=21)
    draft["vat_confirmed"] = True
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="calculated from a VAT % that is no longer set"):
        preview(app, iid)
    assert product("MIC2055516PRI4")["current_stock"] == 6


def test_no_vat_charged_cannot_hide_vat_printed_on_the_invoice(app, client, auth_headers):
    """Even with every figure edited to add up, an invoice the scan read VAT on cannot be confirmed as no VAT."""
    iid = create(client, inclusive_scan())
    draft = review(client, iid)
    draft.update(supplier_charges_vat=False, line_totals_include_vat=False, vat="0", invoice_total="5800", vat_confirmed=True)
    draft["items"][0].update(line_total="5800", vat="0", vat_rate="0", vat_treatment="zero_rated", unit_price="1450",
                             unit_cost="1450", match_type="existing", matched_product_id=21)
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="read VAT of 870.00 on this invoice, so it cannot be marked as No VAT charged unless you tick"):
        preview(app, iid)


def test_entered_unit_price_must_match_the_line_total(app, client, auth_headers):
    iid = create(client, inclusive_scan())
    draft = review(client, iid)
    draft["items"][0].update(unit_price="1450", unit_cost="1450", match_type="existing", matched_product_id=21)
    draft["vat_confirmed"] = True
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="quantity times unit price must equal the line total"):
        preview(app, iid)
    draft = review(client, iid)
    draft["items"][0].update(unit_price="1667.5")
    assert save(client, iid, draft).status_code == 200
    assert preview(app, iid)["lines"][0]["unit_cost"] == "1450"


def shop_input_vat(value):
    from app.tenant_db import get_conn
    conn = get_conn(TID)
    conn.execute("DELETE FROM settings WHERE key='supplier_input_vat'")
    if value:
        conn.execute("INSERT INTO settings (key,value) VALUES ('supplier_input_vat',?)", (value,))
    conn.commit(); conn.close()


def stored_shop_input_vat():
    from app.tenant_db import get_conn
    conn = get_conn(TID)
    row = conn.execute("SELECT value FROM settings WHERE key='supplier_input_vat'").fetchone()
    conn.close()
    return row["value"] if row else None


def matched(draft, **line):
    draft["items"][0].update(match_type="existing", matched_product_id=21, **line)
    return draft


def test_misread_vat_on_a_no_vat_invoice_can_be_corrected_explicitly(app, client, auth_headers):
    """The original shows 4 x 1,450 = 5,800 and no VAT; the scan misread VAT of 870 and a total of 6,670."""
    shop_input_vat(None)                                     # VAT never matters here, so it is not asked
    iid = create(client, old_scan("DT-90006", [michelin(4, 1450.00, 5800.00, 870.00)], 5800.00, 870.00, 6670.00, False, "2026-12-13"))
    draft = matched(review(client, iid), vat="0", vat_rate="0", vat_source="manual", unit_price="1450", unit_cost="1450")
    draft.update(supplier_charges_vat=False, line_totals_include_vat=False, line_totals_include_vat_source="manual",
                 default_vat_rate="0", vat="0", invoice_total="5800")
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="unless you tick that the original invoice shows no VAT"):
        preview(app, iid)
    # Ticking the correction does not skip the figures: VAT left on the invoice still blocks.
    draft = review(client, iid); draft.update(scan_vat_corrected=True, vat="870", invoice_total="6670")
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="charging no VAT"):
        preview(app, iid)
    draft = review(client, iid); draft.update(vat="0", invoice_total="6670")
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="Subtotal plus VAT must equal the invoice total"):
        preview(app, iid)
    draft = review(client, iid); draft.update(invoice_total="5800")
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)
    assert state["scanned_vat"] == "870.00" and state["lines"][0]["effective_unit_cost"] == "1450"
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "The scan read VAT of 870.00 on this invoice. You marked it as charging no VAT" in page
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 1450.0


def test_stock_cost_includes_vat_when_it_cannot_be_claimed_back(app, client, auth_headers):
    shop_input_vat(None)
    iid = create(client, inclusive_scan())
    draft = matched(review(client, iid), unit_price="1667.5", unit_cost="1450")
    draft["vat_confirmed"] = True
    assert save(client, iid, draft).status_code == 200
    with pytest.raises(ReviewError, match="Choose whether your business claims back the VAT"):
        preview(app, iid)
    draft = review(client, iid); draft["input_vat_recoverable"] = False
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)
    assert state["stock_cost_includes_vat"] is True and state["lines"][0]["effective_unit_cost"] == "1667.5000"
    page = client.get(f"/suppliers/invoices/{iid}/confirm").get_data(as_text=True)
    assert "Stock cost incl. VAT" in page and "does not claim this VAT back" in page and "1667.5000" in page
    confirm(app, iid, state)
    assert product("MIC2055516PRI4")["last_cost_price"] == 1667.5
    assert stored_shop_input_vat() == "no_claim"
    # The next invoice uses the remembered answer.
    iid = create(client, {**inclusive_scan(), "invoice_number": "DT-90007"})
    draft = matched(review(client, iid), unit_price="1667.5", unit_cost="1450")
    assert save(client, iid, draft).status_code == 200
    assert preview(app, iid)["lines"][0]["effective_unit_cost"] == "1667.5000"


def test_unclaimable_vat_in_cost_follows_the_discount(app, client, auth_headers):
    """4 x 1,000 excl. VAT + 600 VAT, less a 400 discount with 60 VAT: (4,000 - 400 + 600 - 60) / 4 = 1,035."""
    shop_input_vat("no_claim")
    iid = create(client, old_scan("DT-90008", [michelin(4, 1000.00, 4000.00, 600.00)], 3600.00, 540.00, 4140.00, False, "2026-12-13"))
    draft = matched(review(client, iid), unit_price="1000", unit_cost="1000")
    draft.update(discount="400", discount_vat="60", discount_scope="invoice", vat_confirmed=True)
    assert save(client, iid, draft).status_code == 200
    assert preview(app, iid)["lines"][0]["effective_unit_cost"] == "1035.0000"
    shop_input_vat("claim")
    assert preview(app, iid)["lines"][0]["effective_unit_cost"] == "900.0000"


def test_changing_the_answer_after_the_final_preview_is_refused(app, client, auth_headers):
    iid = create(client, inclusive_scan())
    draft = matched(review(client, iid), unit_price="1667.5", unit_cost="1450")
    assert save(client, iid, draft).status_code == 200
    state = preview(app, iid)                                     # shop answer: claims VAT back
    shop_input_vat("no_claim")
    with pytest.raises(ReviewError, match="changed"):
        confirm(app, iid, state)
    assert product("MIC2055516PRI4")["current_stock"] == 6


# ── In Chrome ───────────────────────────────────────────────────────────────

PASSWORD = "review-fixes-browser-password"


@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    ids = {"unprinted": create(client, unprinted_vat_scan()), "inclusive": create(client, inclusive_scan()),
           "ambiguous": create(client, {**unprinted_vat_scan(), "invoice_number": "DT-90004", "invoice_date": "05/06/2026"}),
           # Unit prices printed excluding VAT beside VAT-inclusive line totals.
           "net_unit": create(client, old_scan("DT-90005", [michelin(4, 1450.00, 6670.00, 870.00)], 5800.00, 870.00, 6670.00, True))}
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "client": client, **ids}
    server.shutdown()


def _open(p, live):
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
    return browser, page, errors


def test_vat_options_on_a_previously_scanned_invoice(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        url = f"{live['base']}/suppliers/invoices/{live['unprinted']}/review"
        page.goto(url)
        row = page.locator(".ir-row").first
        unit, cost, vat_field, rate_field, sums = (row.locator(".unit-price"), row.locator(".ir-unit-alt"),
                                                   page.locator('.ir-detail [data-field="vat"]'), page.locator('.ir-detail [data-field="vat_rate"]'),
                                                   page.locator(".ir-detail .vat-breakdown"))
        heads = lambda text: (expect(page.locator("#unit-head")).to_have_text("Unit price " + text),
                              expect(page.locator("#total-head")).to_have_text("Line total " + text))
        # The printed date is shown readably and saved as YYYY-MM-DD.
        expect(page.locator("#invoice_date")).to_have_value("13 Dec 2026")
        heads("")                                                              # basis not established: asked
        expect(page.locator("#line_totals_include_vat")).to_have_value("")
        page.select_option("#line_totals_include_vat", "false")
        heads("excl. VAT")
        expect(row.locator("td").nth(4)).to_have_attribute("data-label", "Line total excl. VAT")   # phone label
        # Prices include VAT: VAT is taken out of the entered price.
        page.select_option("#line_totals_include_vat", "true")
        heads("incl. VAT")
        page.click("#default_vat_rate"); page.keyboard.type("15")
        row.locator(".ir-expand").click()
        expect(vat_field).to_have_value("756.52")
        expect(unit).to_have_value("1450")                                    # the entered price never changes
        expect(cost).to_have_text("Stock cost 1,260.87")
        expect(sums).to_have_text("Excl. VAT 5,043.48 · VAT 756.52 · Incl. VAT 5,800.00")
        expect(row.locator(".line-check")).to_have_text("")
        # Deleting "15" one digit at a time (through "1") leaves no 1% VAT behind.
        page.click("#default_vat_rate"); page.keyboard.press("End"); page.keyboard.press("Backspace"); page.keyboard.press("Backspace")
        expect(vat_field).to_have_value("")
        expect(rate_field).to_have_value("")
        expect(cost).to_have_text("Stock cost: needs the line VAT")
        expect(row.locator(".line-check")).not_to_contain_text("5,742.57")
        # Prices exclude VAT: VAT is added to the entered price.
        page.select_option("#line_totals_include_vat", "false")
        heads("excl. VAT")
        page.fill("#default_vat_rate", "15")
        expect(vat_field).to_have_value("870.00")
        expect(cost).to_have_text("Stock cost 1,450.00")
        expect(sums).to_have_text("Excl. VAT 5,800.00 · VAT 870.00 · Incl. VAT 6,670.00")
        # Switching repeatedly never changes the entered price or applies VAT twice.
        for _ in range(2):
            page.select_option("#line_totals_include_vat", "true")
            expect(vat_field).to_have_value("756.52"); expect(cost).to_have_text("Stock cost 1,260.87")
            page.select_option("#line_totals_include_vat", "false")
            expect(vat_field).to_have_value("870.00"); expect(cost).to_have_text("Stock cost 1,450.00")
            expect(unit).to_have_value("1450")
        # No VAT charged keeps prices unchanged; choosing exclude VAT again restores the VAT settings.
        page.select_option("#line_totals_include_vat", "none")
        heads("no VAT")
        expect(vat_field).to_have_value("0.00")
        expect(cost).to_have_text("Stock cost 1,450.00")
        expect(unit).to_have_value("1450")
        page.select_option("#line_totals_include_vat", "false")
        expect(page.locator("#default_vat_rate")).to_have_value("15")
        expect(vat_field).to_have_value("870.00")
        # Individual VAT % override, then clearing it: no stale VAT.
        rate_field.fill("14")
        expect(vat_field).to_have_value("812.00")
        rate_field.fill("")
        expect(vat_field).to_have_value("")
        rate_field.fill("15")
        expect(vat_field).to_have_value("870.00")
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        expect(page.locator("#invoice_date")).to_have_value("13 Dec 2026")
        saved = review(live["client"], live["unprinted"])
        assert saved["invoice_date"] == "2026-12-13"
        assert (saved["items"][0]["unit_price"], saved["items"][0]["unit_cost"]) == ("1450", "1450")
        # After reloading, switching still works from the saved entered price.
        page.goto(url)
        page.select_option("#line_totals_include_vat", "true")
        expect(unit).to_have_value("1450")
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,260.87")
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        saved = review(live["client"], live["unprinted"])["items"][0]
        assert (saved["unit_price"], saved["unit_cost"], saved["vat"]) == ("1450", "1260.87", "756.52")
        page.goto(url)
        page.select_option("#line_totals_include_vat", "false")
        expect(unit).to_have_value("1450")
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,450.00")
        # Typed dates in other formats are normalised too.
        page.fill("#invoice_date", "14/12/2026"); page.locator("#invoice_date").blur()
        expect(page.locator("#invoice_date")).to_have_value("14 Dec 2026")
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        assert review(live["client"], live["unprinted"])["invoice_date"] == "2026-12-14"
        assert not errors, errors
        browser.close()


def test_ambiguous_date_is_asked_for_not_guessed(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.goto(f"{live['base']}/suppliers/invoices/{live['ambiguous']}/review")
        expect(page.locator("#invoice_date")).to_have_value("05/06/2026")
        expect(page.locator("#date-note")).to_have_text("05/06/2026 could be 5 Jun or 6 May. Type it like 5 Jun 2026.")
        page.click("#save-review")
        expect(page.locator("#review-message")).to_contain_text("Check the invoice date")
        page.fill("#invoice_date", "5 Jun 2026"); page.locator("#invoice_date").blur()
        expect(page.locator("#date-note")).to_be_hidden()
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        assert review(live["client"], live["ambiguous"])["invoice_date"] == "2026-06-05"
        assert not errors, errors
        browser.close()


def test_vat_inclusive_invoice_confirms_at_the_cost_excluding_vat(live):
    shop_input_vat(None)                                                         # the shop has never answered
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.goto(f"{live['base']}/suppliers/invoices/{live['inclusive']}/review")
        row, recon = page.locator(".ir-row").first, page.locator("#reconciliation")
        expect(page.locator("#unit-head")).to_have_text("Unit price incl. VAT")
        expect(page.locator("#default_vat_rate")).to_have_value("15.00")           # from 870 on 5,800
        expect(row.locator(".unit-price")).to_have_value("1667.5")                 # as printed
        expect(row.locator(".line-check")).to_have_text("")
        # Whether VAT can be claimed back is asked, never assumed.
        expect(page.locator("#input_vat_recoverable")).to_have_value("")
        expect(recon.locator(".is-bad")).to_have_text("Choose whether your business claims back the VAT (Stock cost, above).")
        page.select_option("#input_vat_recoverable", "false")
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,667.50")
        expect(page.locator("#purchase-estimate")).to_contain_text("6,670.00")
        expect(page.locator("#estimate-note")).to_contain_text("incl. VAT")
        page.select_option("#input_vat_recoverable", "true")
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,450.00")
        expect(page.locator("#purchase-estimate")).to_contain_text("5,800.00")
        expect(recon.locator(".is-bad")).to_have_count(0)
        # No VAT charged on an invoice the scan read VAT on needs an explicit correction, and the figures must
        # still add up with VAT at 0.
        page.select_option("#line_totals_include_vat", "none")
        expect(page.locator("#scan-correction")).to_be_visible()
        expect(recon).to_contain_text("The scan read VAT of 870.00. Tick that the original invoice shows no VAT")
        page.check("#scan_vat_corrected")
        expect(recon).not_to_contain_text("Tick that the original")
        expect(recon).to_contain_text("but the invoice VAT is 870.00")             # still blocked by the totals
        page.select_option("#line_totals_include_vat", "true")
        expect(page.locator("#scan-correction")).to_be_hidden()
        expect(recon.locator(".is-bad")).to_have_count(0)
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,450.00")
        row.locator(".match-toggle").click()
        page.locator(".ir-detail").first.locator(".match-candidate").filter(has_text="MIC2055516PRI4").click()
        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        saved = review(live["client"], live["inclusive"])
        assert (saved["items"][0]["unit_price"], saved["items"][0]["unit_cost"]) == ("1667.5", "1450")
        assert saved["input_vat_recoverable"] is True and saved["scan_vat_corrected"] is None
        page.click("#open-confirmation"); page.wait_for_load_state()
        page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("Stock added successfully")
        mic = product("MIC2055516PRI4")
        assert mic["last_cost_price"] == 1450.0 and mic["current_stock"] == 10      # cost excludes VAT
        assert stored_shop_input_vat() == "claim"                                  # remembered for next time
        assert not errors, errors
        browser.close()


def test_inclusive_totals_with_unit_prices_printed_excluding_vat(live):
    """Some invoices print unit prices excluding VAT beside VAT-inclusive line totals."""
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.goto(f"{live['base']}/suppliers/invoices/{live['net_unit']}/review")
        row = page.locator(".ir-row").first
        expect(row.locator(".unit-price")).to_have_value("1667.5")
        expect(row.locator(".ir-unit-alt")).to_have_text("Stock cost 1,450.00")
        expect(row.locator(".line-check")).to_have_text("")
        assert not errors, errors
        browser.close()
