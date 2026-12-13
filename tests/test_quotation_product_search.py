"""Quotation product search reuses the POS search; unpriced products need a hand-entered price; totals are exact.

All data is synthetic.
"""
import threading
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from test_quotations import TID, app, auth_headers, client, quote  # noqa: F401  (shared fixtures)
from app.services import quotations as engine
from app.tenant_db import get_conn


def _product(code, name, *, brand="", size="", pattern="", price=None, stock=4):
    conn = get_conn(TID)
    try:
        cur = conn.execute("""INSERT INTO products (code, name, brand, tyre_size, pattern, selling_price, current_stock,
                              deleted) VALUES (?,?,?,?,?,?,?,0)""", (code, name, brand, size, pattern, price, stock))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _line(pid, price=None, qty=1, disc=0):
    line = {"item_type": "product", "product_id": pid, "quantity": qty, "discount_pct": disc}
    if price is not None:
        line["unit_price"] = price
    return line


def test_quotation_search_uses_the_pos_search_and_returns_every_detail(app, client, auth_headers):
    priced = _product("MIC2055516PRI4", "Primacy 4 91V", brand="Michelin", size="205/55R16", pattern="Primacy 4",
                      price=1899.0, stock=8)
    _product("HAN2055516VP3", "2055516 HANKOOK VENTUS PRIME 3", price=None, stock=0)
    _product("CON2056016PC6", "PremiumContact 6", brand="Continental", size="205/60R16", price=1820.0)
    for query in ("205/55R16", "2055516", "205 55 16", "205/55/16"):
        codes = {row["code"] for row in client.get("/quotations/api/products", query_string={"q": query}).get_json()}
        assert codes == {"MIC2055516PRI4", "HAN2055516VP3"}, query
    rows = client.get("/quotations/api/products?q=Michelin Primacy").get_json()
    assert rows == [{"id": priced, "code": "MIC2055516PRI4", "name": "Primacy 4 91V", "brand": "Michelin",
                     "tyre_size": "205/55R16", "pattern": "Primacy 4", "selling_price": 1899.0, "current_stock": 8}]
    unpriced = client.get("/quotations/api/products?q=hankook").get_json()[0]
    assert unpriced["selling_price"] is None and unpriced["current_stock"] == 0
    assert client.get("/quotations/api/products?q=Pirelli").get_json() == []


@pytest.mark.parametrize("price", [None, 0, "", "abc", -5])
def test_unpriced_product_needs_a_valid_manual_price(app, auth_headers, price):
    pid = _product("NOPRICE", "Imported tyre without price", price=None)
    with pytest.raises(engine.QuotationError, match="Enter a price for Imported tyre without price on line 1"):
        engine.create_quotation(TID, quote([_line(pid, price)]), "staff", False)
    conn = get_conn(TID)
    try:
        assert conn.execute("SELECT COUNT(*) FROM quotations").fetchone()[0] == 0
    finally:
        conn.close()


def test_staff_can_price_an_unpriced_product_and_totals_are_exact(app, auth_headers):
    pid = _product("NOPRICE", "Imported tyre without price", price=None)
    priced = _product("PRICED", "Priced tyre", price=1899.99)
    result = engine.create_quotation(TID, quote([_line(pid, 1500, qty=2, disc=10), _line(priced, qty=3, disc=7.5)]),
                                     "staff", False)
    detail = engine.get_quotation(TID, result["id"])
    first, second = detail["items"]
    assert (first["unit_price"], first["base_price"], first["line_total"]) == (1500.0, 1500.0, 2700.0)
    assert (second["unit_price"], second["line_total"]) == (1899.99, 5272.47)  # 3 x 1899.99 x 0.925 = 5272.4723
    assert detail["header"]["subtotal"] == 8699.97
    assert detail["header"]["total"] == 7972.47
    assert detail["header"]["discount_total"] == 727.5


def test_staff_still_cannot_change_a_set_selling_price(app, auth_headers):
    priced = _product("PRICED", "Priced tyre", price=1899.0)
    with pytest.raises(engine.QuotationError, match="not authorised to change the price"):
        engine.create_quotation(TID, quote([_line(priced, 1500)]), "staff", False)


# ── The quotation form in Chrome ──────────────────────────────────────────────

PASSWORD = "quotation-search-browser-password"


@pytest.fixture
def live_quotes():
    from app import create_app
    from app.main_db import create_tenant
    from app.tenant_db import init_tenant_db

    username = "quotesearch_" + uuid4().hex[:8]
    tid, err = create_tenant("Quote Search Tyres", username, f"{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    conn = get_conn(tid)
    try:
        conn.executemany("""INSERT INTO products (code, name, brand, tyre_size, pattern, selling_price, current_stock,
                            deleted) VALUES (?,?,?,?,?,?,?,0)""", [
            ("MIC2055516PRI4", "Primacy 4 91V", "Michelin", "205/55R16", "Primacy 4", 1899.99, 8),
            ("NOPRICE-2055516", "Imported tyre without price", "Kumho", "205/55R16", "Ecsta HS52", None, 3),
        ])
        conn.commit()
    finally:
        conn.close()
    application = create_app()
    application.config.update(TESTING=True)
    server = make_server("127.0.0.1", 0, application, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "username": username, "tid": tid}
    server.shutdown()


def test_quotation_form_shows_details_price_not_set_and_exact_totals(live_quotes):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(live_quotes["base"] + "/login")
        page.fill('input[name="username"]', live_quotes["username"])
        page.fill('input[name="password"]', PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_load_state()
        page.goto(live_quotes["base"] + "/quotations/new")
        page.fill("#customerName", "Synthetic Customer")

        page.fill("#productSearch", "2055516")
        results = page.locator("#productResults .product-result")
        expect(results).to_have_count(2)
        priced = results.filter(has_text="Primacy 4 91V")
        expect(priced).to_contain_text("R1899.99")
        expect(priced).to_contain_text("Michelin · 205/55R16 · Primacy 4")
        expect(priced).to_contain_text("SKU MIC2055516PRI4 · Stock: 8")
        unpriced = results.filter(has_text="Imported tyre without price")
        expect(unpriced).to_contain_text("Price not set")
        expect(unpriced).not_to_contain_text("0.00")

        priced.click()
        rows = page.locator("#itemRows tr")
        rows.nth(0).locator("input").nth(0).fill("3")       # quantity
        rows.nth(0).locator("input").nth(2).fill("7.5")     # discount
        expect(rows.nth(0).locator("td.line-total")).to_have_text("5272.47")
        expect(page.locator("#subtotal")).to_have_text("5699.97")
        expect(page.locator("#total")).to_have_text("5272.47")

        page.fill("#productSearch", "Imported")
        page.locator("#productResults .product-result").first.click()
        expect(rows.nth(1)).to_contain_text("Price not set: enter the price to quote")
        price_input = rows.nth(1).locator("input[required]")
        expect(price_input).to_have_value("")
        page.click("#saveBtn")
        expect(page.locator("#formError")).to_have_text(
            "Enter a price for Imported tyre without price: it has no selling price.")
        expect(price_input).to_be_focused()
        assert "/quotations/new" in page.url

        price_input.fill("1250.50")
        expect(page.locator("#total")).to_have_text("6522.97")
        page.click("#saveBtn")
        page.wait_for_url("**/quotations/*")
        assert not errors, errors
        browser.close()
    detail = engine.list_quotations(live_quotes["tid"])
    assert len(detail) == 1 and abs(detail[0]["total"] - 6522.97) < 0.001
