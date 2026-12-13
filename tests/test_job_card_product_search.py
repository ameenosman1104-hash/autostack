"""Job card product search reuses the shared POS search; unpriced products need a hand-entered price; totals are exact.

All data is synthetic.
"""
import threading
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from test_job_cards import data_dir, job_data, line, seed, vehicle  # noqa: F401  (shared fixtures)
from test_job_cards_ui import app, client, staff, set_admin  # noqa: F401
from app.services import job_cards as jc
from app.tenant_db import get_conn


def _product(tid, code, name, *, brand="", size="", pattern="", price=None, stock=4):
    conn = get_conn(tid)
    try:
        cur = conn.execute("""INSERT INTO products (code, name, brand, tyre_size, pattern, selling_price, current_stock,
                              deleted) VALUES (?,?,?,?,?,?,?,0)""", (code, name, brand, size, pattern, price, stock))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def test_job_card_search_uses_the_shared_search_with_every_detail(staff, client):
    seed(staff)
    pid = _product(staff, "MIC2055516PRI4", "Primacy 4 91V", brand="Michelin", size="205/55R16", pattern="Primacy 4",
                   price=1899.0, stock=8)
    _product(staff, "HAN2055516VP3", "2055516 HANKOOK VENTUS PRIME 3", price=None, stock=0)
    for query in ("2055516", "205 55 16", "205/55/16", "205/55R16"):
        codes = {row["code"] for row in client.get("/jobs/api/products", query_string={"q": query}).get_json()}
        assert {"MIC2055516PRI4", "HAN2055516VP3", "T205"} == codes, query
    assert client.get("/jobs/api/products?q=Michelin Primacy").get_json() == [{
        "id": pid, "code": "MIC2055516PRI4", "name": "Primacy 4 91V", "brand": "Michelin", "tyre_size": "205/55R16",
        "pattern": "Primacy 4", "selling_price": 1899.0, "current_stock": 8}]
    assert client.get("/jobs/api/products?q=hankook").get_json()[0]["selling_price"] is None


@pytest.mark.parametrize("price", [None, 0, "", "abc", -1])
def test_unpriced_product_needs_a_valid_manual_price(data_dir, price):
    tid = 31
    from app.tenant_db import init_tenant_db
    init_tenant_db(tid)
    seed(tid)
    vid = vehicle(tid)["id"]
    pid = _product(tid, "NOPRICE", "Imported tyre without price")
    with pytest.raises(jc.JobCardError, match="Enter a price for Imported tyre without price on line 1"):
        jc.create_job(tid, job_data(vid, items=[line("product", pid, price=price)]), "staff", False)
    conn = get_conn(tid)
    try:
        assert conn.execute("SELECT COUNT(*) FROM job_cards").fetchone()[0] == 0
    finally:
        conn.close()


def test_staff_can_price_unpriced_items_but_not_change_set_prices_and_totals_are_exact(data_dir):
    tid = 32
    from app.tenant_db import init_tenant_db
    init_tenant_db(tid)
    seed(tid)
    vid = vehicle(tid)["id"]
    unpriced = _product(tid, "NOPRICE", "Imported tyre without price")
    priced = _product(tid, "PRICED", "Priced tyre", price=1899.99)
    with pytest.raises(jc.JobCardError, match="not authorised to change the price"):
        jc.create_job(tid, job_data(vid, items=[line("product", priced, price=1500)]), "staff", False)
    job = jc.create_job(tid, job_data(vid, items=[line("product", unpriced, qty=2, price=1500, disc=10),
                                                  line("product", priced, qty=3, disc=7.5)]), "staff", False)
    detail = jc.get_job(tid, job["id"])
    first, second = detail["items"]
    assert (first["unit_price"], first["base_price"], first["line_total"]) == (1500.0, 1500.0, 2700.0)
    assert (second["unit_price"], second["line_total"]) == (1899.99, 5272.47)
    assert (detail["header"]["subtotal"], detail["header"]["total"]) == (8699.97, 7972.47)


# ── The job card form in Chrome ──────────────────────────────────────────────

PASSWORD = "job-card-search-browser-password"


@pytest.fixture
def live_jobs():
    from app import create_app
    from app.main_db import create_tenant
    from app.tenant_db import init_tenant_db

    username = "jobsearch_" + uuid4().hex[:8]
    tid, err = create_tenant("Job Search Tyres", username, f"{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    seed(tid)
    vehicle(tid)
    _product(tid, "MIC2055516PRI4", "Primacy 4 91V", brand="Michelin", size="205/55R16", pattern="Primacy 4",
             price=1899.99, stock=8)
    _product(tid, "NOPRICE-2055516", "Imported tyre without price", brand="Kumho", size="205/55R16",
             pattern="Ecsta HS52", price=None, stock=3)
    application = create_app()
    application.config.update(TESTING=True)
    server = make_server("127.0.0.1", 0, application, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "username": username, "tid": tid}
    server.shutdown()


def test_job_card_form_shows_details_price_not_set_and_exact_totals(live_jobs):
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(live_jobs["base"] + "/login")
        page.fill('input[name="username"]', live_jobs["username"])
        page.fill('input[name="password"]', PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_load_state()
        page.goto(live_jobs["base"] + "/jobs/new")

        page.fill("#productSearch", "2055516")
        results = page.locator("#productResults .product-result")
        expect(results).to_have_count(3)
        priced = results.filter(has_text="Primacy 4 91V")
        expect(priced).to_contain_text("Primacy 4 91V · Michelin")
        expect(priced).to_contain_text("R1899.99")
        expect(priced).to_contain_text("205/55R16 · Primacy 4")
        expect(priced).to_contain_text("SKU MIC2055516PRI4 · Stock: 8")
        unpriced = results.filter(has_text="Imported tyre without price")
        expect(unpriced).to_contain_text("Price not set")
        expect(unpriced).not_to_contain_text("0.00")

        priced.click()
        row = page.locator("#itemRows tr").nth(0)
        row.locator("input").nth(0).fill("3")       # quantity
        row.locator("input").nth(2).fill("7.5")     # discount: must survive leaving the quantity field
        expect(row.locator("[data-line-total]")).to_have_text("5272.47")
        expect(page.locator("#total")).to_have_text("5272.47")

        page.fill("#productSearch", "Imported")
        page.locator("#productResults .product-result").first.click()
        second = page.locator("#itemRows tr").nth(1)
        expect(second).to_contain_text("Price not set: enter the price")
        price_input = second.locator('input[data-key="unit_price"]')
        expect(price_input).to_have_value("")
        page.click("#saveBtn")
        expect(page.locator("#formError")).to_have_text(
            "Enter a price for Imported tyre without price: it has no selling price.")
        expect(price_input).to_be_focused()
        price_input.fill("1250.50")
        expect(page.locator("#total")).to_have_text("6522.97")
        assert not errors, errors
        browser.close()
