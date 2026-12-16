"""Cash-Up across midnight (Africa/Johannesburg): a cash-up left open stays visible and closable under its own date,
open cash-ups are resolved oldest first, and nothing is moved to another business date."""
import re
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app import create_app
from app.main_db import create_tenant, update_tenant
from app.services import cashup as cu
from app.services import shop_time
from app.tenant_db import add_debtor, add_payment, get_conn, init_tenant_db

PASSWORD = "cashup-midnight-password"
EVENING = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)        # 23:00 on 16 December in Johannesburg
AFTER_MIDNIGHT = datetime(2026, 12, 16, 22, 5, tzinfo=timezone.utc) # 00:05 on 17 December in Johannesburg


@pytest.fixture
def clock(monkeypatch):
    moment = {"now": EVENING}
    monkeypatch.setattr(shop_time, "utc_now", lambda: moment["now"])
    return moment


@pytest.fixture
def shop(clock):
    """The reported case: R500 float and R300 cash debtor receipts on 16 December, still open at midnight."""
    username = f"midnight_{uuid4().hex[:10]}"
    tid, err = create_tenant("Midnight Shop", username, f"{username}@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    update_tenant(tid, is_admin=1)
    debtor = add_debtor(tid, "Holder", "", "h@example.com", 5000, "2026-12-01", "email", 28, "")
    cu.open_day(tid, "2026-12-16", 50000, "owner")
    add_payment(tid, debtor, 300, payment_method="cash")
    clock["now"] = AFTER_MIDNIGHT
    app = create_app()
    app.config.update(TESTING=True)
    client = app.test_client()
    page = client.get("/login").get_data(as_text=True)
    token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": token})
    return {"tid": tid, "debtor": debtor, "client": client}


def _page(shop):
    return shop["client"].get("/cashup/").get_data(as_text=True)


def _post(shop, url, **data):
    token = re.search(r'name="csrf_token" value="([^"]+)"', _page(shop)).group(1)
    return shop["client"].post(url, data=dict(data, csrf_token=token), follow_redirects=True).get_data(as_text=True)


def _rows(tid, sql, *args):
    conn = get_conn(tid)
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def test_the_receipt_and_float_keep_their_own_date(shop):
    assert _rows(shop["tid"], "SELECT business_date, amount_paid FROM payment_history") == \
        [{"business_date": "2026-12-16", "amount_paid": 300}]
    figures = cu.day_summary(shop["tid"], "2026-12-16")
    assert (figures["opening_float_cents"], figures["cash_receipts_cents"], figures["expected_cash_cents"]) == \
        (50000, 30000, 80000)


def test_after_midnight_the_page_shows_the_open_cash_up_from_yesterday(shop):
    page = _page(shop)
    assert 'id="previousOpen"' in page and "Still open from 2026-12-16" in page
    assert 'id="cashupDate">2026-12-16<' in page and "R 800.00" in page and "R 500.00" in page
    assert 'name="business_date" value="2026-12-16"' in page and "Close the cash-up for 2026-12-16" in page
    assert 'action="/cashup/open"' not in page                       # no way to open 17 December yet


def test_todays_transactions_are_shown_apart_and_not_counted_in_yesterday(shop):
    add_payment(shop["tid"], shop["debtor"], 50, payment_method="cash")
    assert _rows(shop["tid"], "SELECT business_date FROM payment_history ORDER BY id")[-1]["business_date"] == "2026-12-17"
    page = _page(shop)
    today = page[page.index('id="todaySoFar"'):]
    assert "Today (2026-12-17) so far" in today and "R 50.00" in today[:600]
    assert cu.day_summary(shop["tid"], "2026-12-16")["expected_cash_cents"] == 80000


def test_another_cash_up_cannot_be_opened_while_yesterday_is_open(shop):
    with pytest.raises(cu.CashUpError, match="2026-12-16 is still open"):
        cu.open_day(shop["tid"], "2026-12-17", 10000, "owner")
    page = _post(shop, "/cashup/open", opening_float="100")
    assert "still open" in page
    assert cu.cash_up_status(shop["tid"], "2026-12-17") is None


def test_yesterday_closes_after_midnight_under_its_own_date(shop):
    add_payment(shop["tid"], shop["debtor"], 50, payment_method="cash")        # today's, must not be counted
    page = _post(shop, "/cashup/close", business_date="2026-12-16", counted_cash="800", confirm="yes")
    assert "Cash-up for 2026-12-16 closed. Variance R 0.00" in page
    closed = cu.cash_up_status(shop["tid"], "2026-12-16")
    assert closed["status"] == "closed"
    assert (closed["opening_float_cents"], closed["cash_receipts_cents"], closed["expected_cash_cents"],
            closed["counted_cash_cents"], closed["variance_cents"]) == (50000, 30000, 80000, 80000, 0)
    lines = _rows(shop["tid"], "SELECT business_date, amount_cents FROM cash_up_lines")
    assert lines == [{"business_date": "2026-12-16", "amount_cents": 30000}]
    page = _page(shop)                                               # now today, ready to open
    assert 'id="previousOpen"' not in page and 'action="/cashup/open"' in page
    _post(shop, "/cashup/open", opening_float="200")
    assert cu.day_summary(shop["tid"], "2026-12-17")["expected_cash_cents"] == 20000 + 5000


def test_closing_twice_closes_once(shop):
    first = _post(shop, "/cashup/close", business_date="2026-12-16", counted_cash="800", confirm="yes")
    assert "closed" in first
    again = _post(shop, "/cashup/close", business_date="2026-12-16", counted_cash="900", confirm="yes",
                  variance_explanation="second try")
    assert "out of date" in again
    with pytest.raises(cu.CashUpError, match="no open cash-up"):
        cu.close_day(shop["tid"], "2026-12-16", 90000, "owner", variance_explanation="second try")
    assert cu.cash_up_status(shop["tid"], "2026-12-16")["counted_cash_cents"] == 80000


def test_a_form_for_another_day_closes_nothing(shop):
    page = _post(shop, "/cashup/close", business_date="2026-12-17", counted_cash="800", confirm="yes")
    assert "out of date" in page and cu.cash_up_status(shop["tid"], "2026-12-16")["status"] == "open"


def test_cash_movements_and_late_counts_wait_until_yesterday_is_closed(shop):
    page = _post(shop, "/cashup/movement", kind="cash_removed", amount="100", reason="banking")
    assert "Close the cash-up for 2026-12-16" in page
    page = _post(shop, "/cashup/late/include", source_type="payment", source_id="1")
    assert "Close the cash-up for 2026-12-16" in page
    assert _rows(shop["tid"], "SELECT id FROM cash_movements") == []


def test_several_open_cash_ups_are_closed_oldest_first(shop):
    conn = get_conn(shop["tid"])                                     # as left by the version before this fix
    conn.execute("INSERT INTO cash_ups (business_date, status, opening_float_cents, opened_by, opened_at_utc) "
                 "VALUES ('2026-12-14', 'open', 10000, 'owner', '2026-12-14 06:00:00')")
    conn.commit(); conn.close()
    page = _page(shop)
    assert "Still open from 2026-12-14" in page and "Also still open: 2026-12-16" in page
    with pytest.raises(cu.CashUpError, match="Close the cash-up for 2026-12-14 first"):
        cu.close_day(shop["tid"], "2026-12-16", 80000, "owner")
    assert "out of date" in _post(shop, "/cashup/close", business_date="2026-12-16", counted_cash="800", confirm="yes")
    assert "2026-12-14 closed" in _post(shop, "/cashup/close", business_date="2026-12-14", counted_cash="100",
                                         confirm="yes")
    assert "Still open from 2026-12-16" in _page(shop)
    assert "2026-12-16 closed" in _post(shop, "/cashup/close", business_date="2026-12-16", counted_cash="800",
                                         confirm="yes")
    assert [r["business_date"] for r in cu.history(shop["tid"])] == ["2026-12-16", "2026-12-14"]
