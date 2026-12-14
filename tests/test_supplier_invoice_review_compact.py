"""Compact supplier invoice review screen, driven in Chrome against a realistic synthetic invoice.

Set SUPPLIER_REVIEW_SHOTS=<folder> to save screenshots.
"""
import os
import threading

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401
from tests.supplier_invoice_samples import TID, create, stock_invoice
from app.tenant_db import get_conn

PASSWORD = "review-screen-test-password"
SHOTS = os.environ.get("SUPPLIER_REVIEW_SHOTS")

CONTRAST = """() => {
  const parse = c => { const m = c.match(/rgba?\\(([^)]+)\\)/); if (!m) return null; const p = m[1].split(',').map(Number); return {r:p[0], g:p[1], b:p[2], a:p.length > 3 ? p[3] : 1}; };
  const over = (top, under) => ({r: top.r*top.a + under.r*(1-top.a), g: top.g*top.a + under.g*(1-top.a), b: top.b*top.a + under.b*(1-top.a), a: 1});
  const background = el => { const layers = []; for (let e = el; e; e = e.parentElement) { const c = parse(getComputedStyle(e).backgroundColor); if (c && c.a > 0) { layers.push(c); if (c.a >= 1) break; } }
    let base = {r: 26, g: 26, b: 26, a: 1}; for (let i = layers.length - 1; i >= 0; i--) base = over(layers[i], base); return base; };
  const lum = c => { const f = v => { v /= 255; return v <= 0.03928 ? v/12.92 : Math.pow((v+0.055)/1.055, 2.4); }; return 0.2126*f(c.r) + 0.7152*f(c.g) + 0.0722*f(c.b); };
  const worst = [];
  document.querySelectorAll('.ir-badge, .ir-stock, .ir-sub span, .line-check, .ir-recon li, .ir-table th, .ir-chip, .ir-safety, .ir-meta label, .match-candidate span, .ir-total-row').forEach(el => {
    if (!el.offsetParent || !el.textContent.trim()) return;
    const fg = over(parse(getComputedStyle(el).color), background(el)); const bg = background(el);
    const a = lum(fg), b = lum(bg); const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    worst.push([ratio, el.className, el.textContent.trim().slice(0, 30)]);
  });
  return worst.sort((x, y) => x[0] - y[0]).slice(0, 5);
}"""


@pytest.fixture
def live(app, client, auth_headers):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), TID))
    conn.commit(); conn.close()
    iid = create(client, stock_invoice())
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "iid": iid}
    server.shutdown()


def _shot(page, name, **kw):
    if SHOTS:
        os.makedirs(SHOTS, exist_ok=True)
        page.screenshot(path=os.path.join(SHOTS, name), **kw)


def _browser(p):
    try:
        return p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return p.chromium.launch(headless=True)


def _login(page, base):
    page.goto(base + "/login")
    page.fill('input[name="username"]', "testuser")
    page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_load_state()


def stock(code):
    conn = get_conn(TID)
    try:
        return conn.execute("SELECT current_stock FROM products WHERE code=?", (code,)).fetchone()
    finally:
        conn.close()


def test_compact_review_desktop_flow(live):
    with sync_playwright() as p:
        browser = _browser(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        _login(page, live["base"])
        page.goto(f"{live['base']}/suppliers/invoices/{live['iid']}/review")

        rows = page.locator(".ir-row")
        expect(rows).to_have_count(5)
        expect(page.locator(".ir-detail:visible")).to_have_count(0)          # advanced fields collapsed
        assert max(rows.nth(i).bounding_box()["height"] for i in range(5)) < 72  # one compact row per item
        expect(page.locator("#original-panel")).to_be_hidden()                # original collapsed by default
        # Nothing is selected for the user, even the exact code match and the uncertain line.
        for i in range(5):
            expect(rows.nth(i).locator(".match-toggle")).to_have_text("Choose match")
        expect(page.locator("#line-status")).to_contain_text("5 need a match")
        assert "ir-uncertain" in rows.nth(1).get_attribute("class")
        expect(rows.nth(1).locator(".ir-sub")).to_contain_text("Check AI reading")
        expect(page.locator("#reconciliation")).to_contain_text("Lines equal the subtotal (17,321.00)")
        expect(page.locator("#reconciliation")).to_contain_text("Subtotal plus VAT equals the invoice total (19,919.15)")
        _shot(page, "1-desktop-initial.png", full_page=True)

        # Line 1: exact code suggestion, chosen with two clicks.
        rows.nth(0).locator(".match-toggle").click()
        detail = page.locator(".ir-detail").nth(0)
        expect(detail.locator(".match-caption")).to_contain_text("not selected until you choose")
        detail.locator(".match-candidate").filter(has_text="MIC2055516PRI4").click()
        expect(rows.nth(0).locator(".match-toggle")).to_have_text("MIC2055516PRI4")
        expect(rows.nth(0).locator(".ir-stock")).to_contain_text("Stock 6 → 10")
        expect(detail).to_be_hidden()

        # Line 2 (uncertain): two Hankook suggestions, neither selected until the user picks one.
        rows.nth(1).locator(".match-toggle").click()
        detail = page.locator(".ir-detail").nth(1)
        expect(detail.locator(".line-source-warnings")).to_have_text("Pattern partly unreadable")
        expect(detail.locator(".match-candidate")).to_have_count(2)
        expect(rows.nth(1).locator(".match-toggle")).to_have_text("Choose match")
        _shot(page, "2-desktop-matching.png")
        detail.locator(".product-search").fill("kinergy")
        expect(detail.locator(".match-candidate")).to_have_count(1)
        detail.locator(".product-search").press("ArrowDown")
        page.keyboard.press("Enter")
        expect(rows.nth(1).locator(".match-toggle")).to_have_text("HAN1956515K435")

        # Line 3: not in stock list, so it becomes a new product without leaving the page.
        rows.nth(2).locator(".match-toggle").click()
        detail = page.locator(".ir-detail").nth(2)
        expect(detail.locator(".ir-empty")).to_be_visible()
        detail.locator(".propose-product").click()
        expect(rows.nth(2).locator(".match-toggle")).to_have_text("New: BRI2254517T005")
        expect(detail.locator(".ir-new-note")).to_be_visible()
        rows.nth(2).locator(".ir-expand").click()

        for i, code in ((3, "CON1756514EC6"), (4, "VALVE-TR414")):
            rows.nth(i).locator(".match-toggle").click()
            page.locator(".ir-detail").nth(i).locator(".match-candidate").filter(has_text=code).click()
        expect(page.locator("#line-status")).to_contain_text("4 matched")
        expect(page.locator("#line-status")).to_contain_text("1 new product")
        expect(page.locator("#next-unmatched")).to_have_count(0)

        # Inline edit: a wrong quantity is flagged on the row and in the totals immediately, then corrected.
        qty = rows.nth(3).locator('input[data-field="quantity"]')
        qty.fill("5")
        expect(rows.nth(3).locator(".line-check")).to_contain_text("Qty × unit price is 3,675.00, but the line total is 4,410.00")
        expect(page.locator("#reconciliation .is-ok")).to_have_count(3)  # line totals are unchanged, so totals still reconcile
        qty.fill("6")
        expect(rows.nth(3).locator(".line-check")).to_have_text("")

        # The original opens beside the table and loads only when asked.
        page.click("#toggle-original")
        expect(page.locator("#original-panel img")).to_have_attribute("src", f"/suppliers/invoices/{live['iid']}/original")
        _shot(page, "3-desktop-with-original.png")
        page.click("#toggle-original")

        # The action bar never covers the last row or the totals.
        page.evaluate("""() => { window.scrollTo(0, document.body.scrollHeight);
            document.querySelectorAll('*').forEach(el => { if (el.scrollHeight > el.clientHeight + 1 && /(auto|scroll)/.test(getComputedStyle(el).overflowY)) el.scrollTop = el.scrollHeight; }); }""")
        bar = page.locator(".ir-savebar").bounding_box()
        totals = page.locator("#totals").bounding_box()
        assert totals["y"] + totals["height"] <= bar["y"] + 1
        worst = page.evaluate(CONTRAST)
        assert worst[0][0] >= 4.5, worst

        page.click("#save-review")
        expect(page.locator("#review-message")).to_have_text("Draft saved. Stock has not changed.")
        expect(page.locator("#draft-state")).to_have_text("Saved draft v1")
        assert stock("MIC2055516PRI4")[0] == 6
        _shot(page, "4-desktop-ready.png", full_page=True)

        # Existing confirmation page and its safeguards are unchanged: explicit approval of the new product.
        page.click("#open-confirmation")
        page.wait_for_load_state()
        page.check(".approve-new")
        page.check("#explicit-confirmation")
        page.click("#confirm-form button[type=submit]")
        expect(page.locator("#confirmation-message")).to_contain_text("Stock added successfully")
        assert stock("MIC2055516PRI4")[0] == 10 and stock("BRI2254517T005")[0] == 2 and stock("CON1756514EC6")[0] == 16
        assert not errors, errors
        browser.close()


def test_compact_review_mobile(live):
    with sync_playwright() as p:
        browser = _browser(p)
        page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        _login(page, live["base"])
        page.goto(f"{live['base']}/suppliers/invoices/{live['iid']}/review")
        expect(page.locator(".ir-row")).to_have_count(5)
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
        first = page.locator(".ir-row").nth(0)
        assert first.locator('input[data-field="quantity"]').bounding_box()["height"] >= 36   # touch-sized inputs
        _shot(page, "5-mobile-initial.png", full_page=True)
        first.locator(".match-toggle").click()
        page.locator(".ir-detail").nth(0).locator(".match-candidate").first.wait_for()
        assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
        _shot(page, "6-mobile-matching.png")
        page.locator(".ir-detail").nth(0).locator(".match-candidate").filter(has_text="MIC2055516PRI4").click()
        expect(first.locator(".match-toggle")).to_have_text("MIC2055516PRI4")
        buttons = page.locator(".review-actions > *")
        assert all(buttons.nth(i).bounding_box()["height"] >= 36 for i in range(3))
        browser.close()
