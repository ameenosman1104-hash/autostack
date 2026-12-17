"""Cash movement reasons: chosen from a list for the movement type, "Other" needs an explanation, checked on the server,
and the dropdown resets with the type on desktop and phone. Existing reasons and the cash figures are unchanged."""
import re
import threading
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app import create_app
from app.main_db import create_tenant, update_tenant
from app.services import cashup as cu
from app.services import shop_time
from app.tenant_db import get_conn, init_tenant_db

PASSWORD = "cashup-reasons-password"
MOMENT = datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)       # 11:00 on 17 December in Johannesburg
DAY = "2026-12-17"


@pytest.fixture
def shop(monkeypatch):
    monkeypatch.setattr(shop_time, "utc_now", lambda: MOMENT)
    username = "reasons_" + uuid4().hex[:8]
    tid, err = create_tenant("Reasons Shop", username, f"{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    update_tenant(tid, is_admin=1)
    cu.open_day(tid, DAY, 50_000, "owner")
    app = create_app()
    app.config.update(TESTING=True)
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return {"tid": tid, "username": username, "client": client, "app": app}


def record(shop, **data):
    page = shop["client"].get("/cashup/").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    return shop["client"].post("/cashup/movement", data=dict(data, csrf_token=token),
                               follow_redirects=True).get_data(as_text=True)


def saved(shop):
    return [(m["kind"], m["amount_cents"], m["reason"]) for m in cu.movements(shop["tid"], DAY)]


@pytest.mark.parametrize("kind, choice, effect", [
    ("cash_added", "Extra change", +2_000), ("cash_removed", "Bank deposit", -2_000),
    ("expense", "Electricity", -2_000), ("paid_out", "Supplier payment", -2_000)])
def test_a_listed_reason_is_saved_and_the_cash_figures_are_unchanged(shop, kind, choice, effect):
    page = record(shop, kind=kind, amount="20", reason_choice=choice)
    assert "Cash movement recorded" in page
    assert saved(shop) == [(kind, 2_000, choice)]
    assert cu.day_summary(shop["tid"], DAY)["expected_cash_cents"] == 50_000 + effect


@pytest.mark.parametrize("data, message", [
    ({"kind": "expense"}, "Choose a reason"),
    ({"kind": "expense", "reason": "Tea"}, "Choose a reason"),                            # the old free-text field
    ({"kind": "cash_added", "reason_choice": "Supplier payment"}, "reasons listed for this type"),
    ({"kind": "expense", "reason_choice": "Lunch money"}, "reasons listed for this type"),
    ({"kind": "paid_out", "reason_choice": "Other"}, "Explain the reason"),
    ({"kind": "paid_out", "reason_choice": "Other", "reason_other": "  x "}, "Explain the reason"),
], ids=["no-reason", "old-free-text", "reason-of-another-type", "made-up-reason", "other-blank", "other-too-short"])
def test_the_server_refuses_a_missing_or_wrong_reason(shop, data, message):
    page = record(shop, amount="20", **data)
    assert message in page
    assert saved(shop) == [] and cu.day_summary(shop["tid"], DAY)["expected_cash_cents"] == 50_000


def test_other_needs_and_keeps_an_explanation(shop):
    record(shop, kind="expense", amount="15", reason_choice="Other", reason_other="  Tea   for the team ")
    assert saved(shop) == [("expense", 1_500, "Other: Tea for the team")]


def test_existing_reasons_are_kept_and_still_counted(shop):
    conn = get_conn(shop["tid"])
    conn.execute("INSERT INTO cash_movements (business_date, kind, amount_cents, reason, actor, recorded_at_utc) "
                 "VALUES (?, 'cash_removed', 20000, 'wifi for house', 'admin', '2026-12-17 08:00:00')", (DAY,))
    conn.commit(); conn.close()
    page = shop["client"].get("/cashup/").get_data(as_text=True)
    assert "wifi for house" in page
    assert cu.day_summary(shop["tid"], DAY)["expected_cash_cents"] == 30_000


def test_the_page_offers_each_types_reasons_and_the_refund_warning(shop):
    page = shop["client"].get("/cashup/").get_data(as_text=True)
    for reasons in cu.MOVEMENT_REASONS.values():
        for reason in reasons:
            assert f'"{reason}"' in page, reason
    assert 'id="refundWarning" hidden' in page and "already done in POS" in page
    assert '<option value="" selected>Choose a reason</option>' in page


@pytest.mark.parametrize("viewport", [{"width": 1280, "height": 900}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_the_dropdown_follows_the_type_in_a_real_browser(shop, viewport):
    from playwright.sync_api import sync_playwright
    from werkzeug.serving import make_server
    server = make_server("127.0.0.1", 0, shop["app"], threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
            except Exception:
                browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport=viewport)
            page.goto(base + "/login")
            page.fill('input[name="username"]', shop["username"])
            page.fill('input[name="password"]', PASSWORD)
            page.click('button[type="submit"]')
            page.goto(base + "/cashup/")
            options = lambda: page.eval_on_selector_all("#reasonChoice option", "els => els.map(e => e.value)")
            assert options() == ["", "Extra change", "Owner added money", "Additional float", "Other"]
            page.select_option("#movementKind", "paid_out")
            assert options() == ["", "Supplier payment", "Staff wages", "Customer refund", "Other"]
            page.select_option("#reasonChoice", "Customer refund")
            assert page.is_visible("#refundWarning")
            page.select_option("#reasonChoice", "Other")
            assert page.is_visible("#reasonOther") and not page.is_visible("#refundWarning")
            page.fill("#reasonOther", "Change for a taxi")
            page.select_option("#movementKind", "expense")                  # changing the type resets the reason
            assert page.input_value("#reasonChoice") == "" and not page.is_visible("#reasonOther")
            page.fill("#movementAmount", "30")
            page.click("text=Record movement")                               # no reason chosen: the browser stops it
            assert saved(shop) == []
            page.select_option("#reasonChoice", "Fuel")
            page.click("text=Record movement")
            page.wait_for_load_state()
            assert "Cash movement recorded" in page.text_content("body")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
            browser.close()
    finally:
        server.shutdown()
    assert saved(shop) == [("expense", 3_000, "Fuel")]
