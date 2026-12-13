"""Stage 4G: POS product search in Chrome. Loading, no-results and failure states, stale responses, tyre details,
zero-stock prevention and safe rendering, at phone and desktop widths. All data is synthetic."""
import json
import threading
from uuid import uuid4

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app
from app.main_db import create_tenant
from app.tenant_db import add_product, get_conn, init_tenant_db

PASSWORD = "pos-search-browser-password"
MARKUP = '<img src=x onerror="document.body.dataset.searchProbe=1">Probe tyre'
STATUS = "#productSearchStatus"


def _product(tid, code, name, *, brand="", size="", pattern="", stock=4, price=1500.0):
    pid = add_product(tid, code, name, category="Tyres", current_stock=stock, selling_price=price,
                      extra_data=json.dumps({}))
    conn = get_conn(tid)
    try:
        conn.execute("UPDATE products SET brand=?, tyre_size=?, pattern=?, condition='New' WHERE id=?",
                     (brand, size, pattern, pid))
        conn.commit()
    finally:
        conn.close()
    return pid


@pytest.fixture
def live():
    app = create_app()
    app.config.update(TESTING=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    username = "possearch_" + uuid4().hex[:8]
    tid, err = create_tenant("POS Search UI", username, f"{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    _product(tid, "MIC-PRI4-2055516", "Michelin Primacy 4", brand="Michelin", size="205/55R16", pattern="Primacy 4")
    _product(tid, "MIC-PS4-2055516", "Michelin Pilot Sport 4", brand="Michelin", size="205/55R16",
             pattern="Pilot Sport 4")
    _product(tid, "GY-ZERO", "Goodyear EfficientGrip", brand="Goodyear", size="205/55R16", pattern="EfficientGrip",
             stock=0)
    _product(tid, "NOPRICE-1856514", "Kumho Ecsta imported without price", brand="Kumho",
             size="185/65R14", pattern="Ecsta HS52", price=None)
    _product(tid, "APOS-1", "Driver's choice Ecsta", brand="Kumho", size="185/65R14", pattern="Ecsta HS52")
    _product(tid, "XSS-PROBE", MARKUP, brand="<b>Brand</b>", size="195/65R15", pattern="<i>P</i>")
    other, err = create_tenant("Other POS Search", "o" + username, f"o{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(other)
    _product(other, "OTHER-MIC", "Other shop Michelin", brand="Michelin", size="205/55R16", pattern="Primacy 4")
    yield {"base": f"http://127.0.0.1:{server.server_port}", "tid": tid, "username": username}
    server.shutdown()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            b = p.chromium.launch(headless=True)
        yield b
        b.close()


def _pos(browser, live, width=1280, service_workers="allow"):
    # Routed (failed) requests need service workers blocked: requests a worker forwards bypass page.route.
    page = browser.new_context(viewport={"width": width, "height": 900 if width > 500 else 844},
                               service_workers=service_workers).new_page()
    page.goto(live["base"] + "/login")
    page.fill('input[name="username"]', live["username"])
    page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_load_state()
    page.goto(live["base"] + "/pos/")
    return page


@pytest.mark.parametrize("width", [390, 1280])
def test_results_show_enough_detail_to_tell_similar_tyres_apart(browser, live, width):
    page = _pos(browser, live, width)
    page.fill("#productSearch", "205/55R16 Michelin")
    cards = page.locator("#productsGrid .product-card")
    expect(cards).to_have_count(2)
    expect(page.locator(STATUS)).to_have_text("2 products found")
    details = cards.locator(".product-detail").all_inner_texts()
    assert sorted(details) == ["Michelin · 205/55R16 · Pilot Sport 4", "Michelin · 205/55R16 · Primacy 4"]
    assert "MIC-PRI4-2055516" in cards.locator(".product-meta").all_inner_texts()[0] + \
        cards.locator(".product-meta").all_inner_texts()[1]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.fill("#productSearch", "2055516")
    expect(cards).to_have_count(3)
    expect(page.locator("#productsGrid", has_text="Other shop")).to_have_count(0)
    page.context.close()


def test_loading_then_clear_no_results_message(browser, live):
    page = _pos(browser, live)
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = (url, options) => String(url).includes('/pos/products/search')
            ? new Promise(resolve => setTimeout(resolve, 800)).then(() => original(url, options))
            : original(url, options);
    }""")
    page.fill("#productSearch", "Pirelli")
    status = page.locator(STATUS)
    expect(status).to_have_attribute("data-state", "loading")
    expect(status).to_have_text("Searching…")
    expect(status).to_have_attribute("data-state", "empty")
    expect(status).to_contain_text("No products match “Pirelli”")
    expect(page.locator("#productsGrid .product-card")).to_have_count(0)
    page.fill("#productSearch", "")
    expect(status).to_be_hidden()
    page.context.close()


@pytest.mark.parametrize("failure", ["server-error", "network"])
def test_failed_request_shows_a_separate_error(browser, live, failure):
    page = _pos(browser, live, service_workers="block")
    page.fill("#productSearch", "Michelin")
    expect(page.locator("#productsGrid .product-card")).to_have_count(2)
    if failure == "server-error":
        page.route("**/pos/products/search*", lambda route: route.fulfill(status=500, body="Internal Server Error"))
    else:
        page.route("**/pos/products/search*", lambda route: route.abort())
    page.fill("#productSearch", "Goodyear")
    status = page.locator(STATUS)
    expect(status).to_have_attribute("data-state", "error")
    expect(status).to_have_text("Product search failed. Check the connection and try again.")
    expect(page.locator("#productsGrid .product-card")).to_have_count(0)
    page.unroute("**/pos/products/search*")
    page.fill("#productSearch", "Goodyear EfficientGrip")  # the cashier retries
    expect(status).to_have_attribute("data-state", "results")
    expect(page.locator("#productsGrid .product-card")).to_have_count(1)
    page.context.close()


def test_a_slow_older_response_never_replaces_newer_results(browser, live):
    page = _pos(browser, live)
    # The slow response ignores the abort signal, so only the sequence check can keep it out.
    page.evaluate("""() => {
        const original = window.fetch;
        window.searchResponses = [];
        window.fetch = (url, options) => {
            if (!String(url).includes('/pos/products/search')) return original(url, options);
            const slow = String(url).includes('q=Michelin');
            return new Promise(resolve => setTimeout(resolve, slow ? 1500 : 0))
                .then(() => original(url, {headers: options.headers}))
                .then(response => { window.searchResponses.push(String(url)); return response; });
        };
    }""")
    page.fill("#productSearch", "Michelin")
    page.wait_for_timeout(400)  # past the debounce, so the slow request is in flight
    page.fill("#productSearch", "Goodyear")
    cards = page.locator("#productsGrid .product-card")
    expect(cards).to_have_count(1)
    expect(cards).to_contain_text("Goodyear EfficientGrip")
    page.wait_for_function("() => window.searchResponses.some(url => url.includes('q=Michelin'))")
    page.wait_for_timeout(200)
    expect(cards).to_have_count(1)
    expect(cards).to_contain_text("Goodyear EfficientGrip")
    expect(page.locator(STATUS)).to_have_text("1 product found")
    page.context.close()


def test_zero_stock_tyre_is_marked_and_cannot_be_added(browser, live):
    page = _pos(browser, live)
    page.fill("#productSearch", "GY-ZERO")
    card = page.locator("#productsGrid .product-card")
    expect(card).to_have_count(1)
    expect(card).to_have_class("product-card out-of-stock")
    expect(card.locator(".product-stock")).to_have_text("Out of stock")
    card.click()
    expect(page.locator("#statusMsg")).to_have_text("Out of stock")
    expect(page.locator("#basketItems .basket-item-name")).to_have_count(0)
    page.context.close()


def test_product_text_is_rendered_as_text_not_html(browser, live):
    page = _pos(browser, live)
    page.fill("#productSearch", "XSS-PROBE")
    card = page.locator("#productsGrid .product-card")
    expect(card.locator(".product-name")).to_have_text(MARKUP)
    expect(card.locator(".product-detail")).to_have_text("<b>Brand</b> · 195/65R15 · <i>P</i>")
    assert card.locator("img, b, i").count() == 0
    page.fill("#productSearch", 'no "match" <script>')
    expect(page.locator(STATUS)).to_contain_text('No products match “no "match" <script>”')
    assert page.locator("#productSearchStatus *").count() == 0
    assert page.evaluate("document.body.dataset.searchProbe") is None
    page.context.close()


def test_an_unpriced_product_does_not_blank_the_results(browser, live):
    """Live defect: one product without a selling price made the whole result grid fail to render."""
    page = _pos(browser, live)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.fill("#productSearch", "Ecsta")
    cards = page.locator("#productsGrid .product-card")
    expect(cards).to_have_count(2)
    unpriced = cards.filter(has_text="imported without price")
    expect(unpriced.locator(".product-price")).to_have_text("Price not set")
    unpriced.click()
    expect(page.locator("#statusMsg")).to_have_text("Set a selling price in Inventory before selling this product.")
    cards.filter(has_text="Driver's choice").click()
    expect(page.locator("#basketItems")).to_contain_text("Driver's choice")
    assert not errors, errors
    page.context.close()
