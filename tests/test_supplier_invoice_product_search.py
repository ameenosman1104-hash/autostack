"""Supplier invoice product matching uses the POS/Quotations/Job Cards search and shows full product details."""
import json

import pytest
from playwright.sync_api import expect, sync_playwright

from app.tenant_db import get_conn
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, _line
import threading
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server
from tests.test_supplier_invoice_review_fixes import PASSWORD, _open, create, old_scan


def four_tyres():
    items = [_line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", 4, 1450.0, 5800.0, 870.0),
             _line("HAN1956515K435", "Hankook Kinergy Eco2 195/65R15 91H", "Hankook", "195/65R15", "Kinergy Eco2", 4, 900.0, 3600.0, 540.0),
             _line("CON1756514EC6", "Continental EcoContact 6 175/65R14 82T", "Continental", "175/65R14", "EcoContact 6", 2, 800.0, 1600.0, 240.0),
             _line("NEW-TYRE-1", "Bridgestone Turanza 225/45R17", "Bridgestone", "225/45R17", "Turanza T005", 2, 1500.0, 3000.0, 450.0)]
    return old_scan("DT-91001", items, 14000.0, 2100.0, 16100.0, False, "2026-12-13")


def add_imported_product():
    """An imported tyre whose brand, size and pattern exist only in its imported columns."""
    conn = get_conn(TID)
    conn.execute("""INSERT OR REPLACE INTO products (id, code, name, current_stock, last_cost_price, brand, tyre_size, pattern, extra_data)
                    VALUES (26, 'BRI-T005-17', 'Turanza T005 passenger tyre', 5, 1499.5, '', '', '',
                            ?)""", (json.dumps({"Brand": "Bridgestone", "Size": "225/45R17", "Pattern": "Turanza T005"}),))
    conn.execute("UPDATE products SET last_cost_price=1395.25 WHERE id=21")
    conn.execute("UPDATE products SET last_cost_price=880 WHERE id=22")
    conn.commit(); conn.close()


def search(client, q="", **hints):
    response = client.get("/suppliers/invoices/products", query_string={"q": q, "code": "", "tyre_size": "",
                                                                       "brand": "", "pattern_model": "", **hints})
    assert response.status_code == 200, response.json
    return response.json["products"]


@pytest.fixture
def shop(app, client, auth_headers):
    create(client, four_tyres())
    add_imported_product()
    return client


@pytest.mark.parametrize("query, expected", [
    ("hankook", {22, 23}),
    ("195/65R15", {22, 23}), ("1956515", {22, 23}), ("195 65 15", {22, 23}), ("195/65/15", {22, 23}), ("195/65", {22, 23}),
    ("ventus", {23}), ("HAN1956515VP3", {23}),
    ("hankook 195/65r15 kinergy", {22}), ("michelin 2055516", {21}),
    ("bridgestone", {26}), ("2254517 turanza", {26}),          # found through imported columns
    ("205/55", {21}),                                          # never a 215/55 or 205/65
])
def test_search_matches_pos_search(shop, query, expected):
    assert {p["id"] for p in search(shop, query)} == expected


def test_results_carry_full_details(shop):
    results = {p["id"]: p for p in search(shop, "hankook")}
    assert results[22] == {"id": 22, "code": "HAN1956515K435", "name": "Hankook Kinergy Eco2 195/65R15 91H",
                           "brand": "Hankook", "tyre_size": "195/65R15", "pattern": "Kinergy Eco2",
                           "current_stock": 3, "last_cost_price": 880}
    imported = search(shop, "bridgestone")[0]
    assert (imported["brand"], imported["tyre_size"], imported["pattern"], imported["last_cost_price"]) == \
        ("Bridgestone", "225/45R17", "Turanza T005", 1499.5)
    assert search(shop, "HAN1956515VP3")[0]["id"] == 23            # exact SKU ranks first


def test_line_suggestions_keep_their_scoring_and_show_details(shop):
    suggestions = search(shop, code="MIC2055516PRI4", tyre_size="205/55R16", brand="Michelin", pattern_model="Primacy 4")
    best = suggestions[0]
    assert best["id"] == 21 and best["reasons"] == ["Product code", "Tyre size", "Brand", "Pattern"]
    assert (best["brand"], best["tyre_size"], best["pattern"], best["last_cost_price"]) == ("Michelin", "205/55R16", "Primacy 4", 1395.25)


def test_search_stays_within_the_shop_and_validates_input(shop):
    assert shop.get("/suppliers/invoices/products?q=a&q=b").status_code == 400
    assert shop.get("/suppliers/invoices/products", query_string={"q": "x" * 121}).status_code == 400
    assert search(shop, "nothing-like-this") == []


# ── In Chrome ───────────────────────────────────────────────────────────────

@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    four = create(client, four_tyres())
    add_imported_product()
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "client": client, "four": four}
    server.shutdown()


def _check_results(page, savebar_floats):
    row = page.locator(".ir-row").nth(3)
    row.locator(".match-toggle").click()
    detail = page.locator(".ir-detail").nth(3)
    detail.locator(".product-search").fill("bridgestone 225/45R17")
    first = detail.locator(".match-candidate").first
    expect(first.locator(".ir-cand-name")).to_have_text("Turanza T005 passenger tyre")
    expect(first.locator(".ir-cand-code")).to_have_text("BRI-T005-17")
    expect(first.locator(".ir-cand-specs")).to_have_text("Bridgestone · 225/45R17 · Turanza T005")
    expect(first.locator(".ir-cand-meta")).to_have_text("Stock 5 · Cost 1,499.50")
    page.wait_for_timeout(200)
    bar = page.locator(".ir-savebar").bounding_box()
    box = detail.locator(".match-results").bounding_box()
    if savebar_floats:
        assert box["y"] + box["height"] <= bar["y"] + 1, (box, bar)          # results end above the bar
        actions = detail.locator(".ir-match-actions").bounding_box()
        assert actions["y"] + actions["height"] <= bar["y"] + 1, (actions, bar)  # and so do New product / Non-stock
    else:
        assert page.evaluate("getComputedStyle(document.querySelector('.ir-savebar')).position") == "static"
        assert box["y"] + box["height"] <= bar["y"] + 1 or box["y"] >= bar["y"] + bar["height"]
    first.click()                                                        # fails if anything covers it
    expect(row.locator(".match-toggle")).to_have_text("BRI-T005-17")


def test_results_readable_and_selectable_on_desktop(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.set_viewport_size({"width": 1280, "height": 720})
        page.goto(f"{live['base']}/suppliers/invoices/{live['four']}/review")
        _check_results(page, savebar_floats=True)
        assert not errors, errors
        browser.close()


def test_results_readable_and_selectable_on_mobile(live):
    with sync_playwright() as p:
        browser, page, errors = _open(p, live)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{live['base']}/suppliers/invoices/{live['four']}/review")
        _check_results(page, savebar_floats=False)
        width = page.evaluate("document.documentElement.scrollWidth")
        assert width <= 390, width                                         # nothing wider than the phone
        assert not errors, errors
        browser.close()
