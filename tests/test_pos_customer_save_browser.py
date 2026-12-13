import threading
from contextlib import closing

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from app import create_app
from app.main_db import create_tenant
from app.tenant_db import add_product, get_conn


def test_pos_customer_save_retries_and_completes_credit_sale():
    app = create_app()
    password = "synthetic-pos-customer-password"
    tid, error = create_tenant("Synthetic POS Shop", "pos-customer-hotfix", "", password)
    assert not error
    add_product(tid, "POS-CUST", "Synthetic tyre", current_stock=5, selling_price=125)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page()
            page.route("https://**/*", lambda route: route.abort())
            dialogs = []

            def accept_dialog(dialog):
                dialogs.append(dialog.message)
                dialog.accept()

            page.on("dialog", accept_dialog)
            page.goto(base + "/login")
            page.fill("[name=username]", "pos-customer-hotfix")
            page.fill("[name=password]", password)
            page.click("button[type=submit]")
            page.goto(base + "/pos/")
            page.fill("#productSearch", "POS-CUST")
            page.locator("#productsGrid .product-card").click()
            basket = page.locator("#basketItems").inner_text()
            assert "Synthetic tyre" in basket
            page.click("#newCustomerBtn")
            page.fill("#newCustomerName", "Synthetic Customer")
            page.fill("#newCustomerPhone", "082 345 6789")
            endpoint = "**/customers/add-json"

            def lose_confirmation(route):
                assert route.fetch().status == 201
                route.fulfill(status=502, content_type="text/html", body="<!doctype html>Unavailable")

            page.route(endpoint, lose_confirmation)
            page.click("#saveCustomerBtn")
            expect(page.locator("#saveCustomerBtn")).to_be_enabled()
            assert dialogs[-1] == "Could not confirm the save. Retry with the same phone number."
            page.unroute(endpoint)

            with page.expect_response(lambda response: response.url.endswith("/customers/add-json")) as retry:
                page.click("#saveCustomerBtn")
            assert retry.value.status == 409
            expect(page.locator("#selectedCustomerName")).to_have_text("Synthetic Customer")
            assert page.locator("#basketItems").inner_text() == basket
            page.click('[data-method="credit"]')
            with page.expect_response(lambda response: response.url.endswith("/pos/complete")) as credit:
                page.click("#completeBtn")
            assert credit.value.json()["success"], credit.value.text()
            page.click("#newCustomerBtn")
            page.fill("#newCustomerName", "Second Synthetic Customer")
            page.fill("#newCustomerPhone", "082 345 6790")
            with page.expect_response(lambda response: response.url.endswith("/customers/add-json")) as saved:
                page.click("#saveCustomerBtn")
            assert saved.value.status == 201
            expect(page.locator("#selectedCustomerName")).to_have_text("Second Synthetic Customer")
            browser.close()
        with closing(get_conn(tid)) as conn:
            customer, = conn.execute(
                "SELECT id,email,vehicle_registration FROM customers WHERE name='Synthetic Customer'"
            ).fetchall()
            assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 2
            assert not customer["email"] and not customer["vehicle_registration"]
            invoice, = conn.execute("SELECT customer_id,payment_method FROM invoices").fetchall()
            assert (invoice["customer_id"], invoice["payment_method"]) == (customer["id"], "credit")
    finally:
        server.shutdown()
