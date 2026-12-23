"""The AutoStack AI overview: every calculation for one period, plus ranked, specific recommendations.

Recommendations are rules over the calculated figures (no AI). Each one names the products, amounts and the
reason, and links to the page where the owner acts. Where data is missing, the recommendation says so instead
of guessing.
"""
from datetime import date

from .. import shop_time
from ..stock_classification import non_stock_codes
from . import metrics as m
from .periods import resolve
from .readonly import ensure_current, get_readonly_conn

MAX_PRIORITIES = 6


def business_today(tenant_id):
    conn = get_readonly_conn(tenant_id)
    try:
        return date.fromisoformat(shop_time.today_business_date(conn))
    finally:
        conn.close()


def build_overview(tenant_id, kind="month", start=None, end=None, today=None):
    ensure_current(tenant_id)
    conn = get_readonly_conn(tenant_id)
    try:
        today = today or date.fromisoformat(shop_time.today_business_date(conn))
        period = resolve(kind, today, start, end)
        codes = non_stock_codes(conn)
        analysis = m.stock_analysis(tenant_id, lambda: get_readonly_conn(tenant_id), today)
        sales = m.sales_comparison(conn, period, codes)
        overview = {
            "today": today.isoformat(),
            "period": period.as_dict(),
            "sales": sales,
            "daily": m.daily_sales(conn, period.start, period.end, codes),
            "daily_compare": (m.daily_sales(conn, period.compare.start, period.compare.end, codes)
                              if period.compare and period.compare.days <= 92 else []),
            "top_products": m.top_sellers(conn, period.start, period.end, "product", 8, codes),
            "top_sizes": m.top_sellers(conn, period.start, period.end, "size", 8, codes),
            "top_brands": m.top_sellers(conn, period.start, period.end, "brand", 8, codes),
            "top_services": m.top_sellers(conn, period.start, period.end, "service", 8, codes),
            "stock_summary": analysis["summary"],
            "stock_alerts": m.stock_alerts(analysis, 10),
            "stock_value": m.stock_value(analysis),
            "slow_stock": m.slow_stock(analysis, 8),
            "purchasing": m.purchase_suggestions(conn, analysis),
            "debtors": m.debtor_summary(conn, today),
            "cash": m.cash_flow(conn, period, codes),
            "days_to_pay": m.average_days_to_pay(conn, today),
            "suppliers": m.supplier_price_history(conn, 6, {p["product_id"] for p in analysis["products"]}),
            "margins": m.margin_estimate(conn, analysis, period.start, period.end, codes),
            "history_days": _history_days(conn, today),
        }
    finally:
        conn.close()
    overview["priorities"] = priorities(overview)
    return overview


def _history_days(conn, today):
    row = conn.execute(f"SELECT MIN({m.INVOICE_DAY}) FROM invoices i WHERE i.status='completed'").fetchone()
    try:
        return (today - date.fromisoformat(str(row[0])[:10])).days + 1 if row and row[0] else 0
    except ValueError:
        return 0


def _product_label(item):
    name = item.get("name") or ""
    missing = [b for b in (item.get("brand"), item.get("size"), item.get("pattern"))
               if b and str(b).lower() not in name.lower()]
    return f"{name} ({' '.join(missing)})" if missing else name


def _names(items, n=3):
    labels = [_product_label(i) for i in items[:n]]
    more = len(items) - n
    return ", ".join(labels) + (f" and {more} more" if more > 0 else "")


def priorities(o):
    """Ranked, specific findings. Each: kind, severity, title, detail, action {label, endpoint, args}."""
    found = []
    alerts = o["stock_alerts"]
    purchasing = o["purchasing"]

    sellers_out = [a for a in alerts if a["state"] == "out_of_stock" and a["severity"] == "high"]
    if sellers_out:
        found.append({"kind": "stock", "severity": "high",
                      "title": f"{len(sellers_out)} selling product{'s are' if len(sellers_out) > 1 else ' is'} out of stock",
                      "detail": "; ".join(f"{_product_label(a)} sold {m.qty(a['sold_30d'])} in the last 30 days"
                                          for a in sellers_out[:3])
                                + (f", and {len(sellers_out) - 3} more" if len(sellers_out) > 3 else "") + ".",
                      "action": {"label": "Review purchase order", "endpoint": "po.index"}})

    if purchasing["count"]:
        cost = purchasing["estimated_cost_cents"]
        cost_text = (f" (about {m.rand_whole(cost)} at last cost"
                     + (f"; {purchasing['missing_cost']} without a cost price" if purchasing["missing_cost"] else "")
                     + ")") if cost else " (no cost prices recorded, so the amount is unknown)"
        urgent = [i for i in purchasing["items"] if i["urgency"] == m.ORDER_NOW]
        found.append({"kind": "purchasing", "severity": "high" if purchasing["now_count"] else "medium",
                      "title": f"Order {purchasing['total_units']} units across {purchasing['count']} products{cost_text}",
                      "detail": "Based on each product's sales speed and lead time, to cover the next "
                                f"{purchasing['cover_days']} days. "
                                + (f"Order now: {_names(urgent, 2)}." if urgent else "None is urgent; order soon.")
                                + " This is what the stock needs; check your available cash first.",
                      "action": {"label": "See purchasing suggestions", "anchor": "purchasing"}})

    sales = o["sales"]
    change = sales["change_pct"].get("sales_cents")
    if change is not None and abs(change) >= 10 and sales["previous"]:
        cur, prev = sales["current"]["sales_cents"], sales["previous"]["sales_cents"]
        direction = "down" if change < 0 else "up"
        found.append({"kind": "sales", "severity": "medium" if change < 0 else "low",
                      "title": f"Sales are {abs(change):g}% {direction} on {sales['period']['compare']['label']}",
                      "detail": f"{m.rand_whole(cur)} from {sales['current']['invoice_count']} invoices against "
                                f"{m.rand_whole(prev)} from {sales['previous']['invoice_count']}. Average sale "
                                f"{m.rand_whole(sales['current']['average_sale_cents'])} vs "
                                f"{m.rand_whole(sales['previous']['average_sale_cents'])}.",
                      "action": {"label": "See sales", "anchor": "sales"}})

    debtors = o["debtors"]
    if debtors["over_60_cents"]:
        found.append({"kind": "debtors", "severity": "high" if debtors["over_60_cents"] >= 0.3 * debtors["outstanding_cents"] else "medium",
                      "title": f"{m.rand_whole(debtors['over_60_cents'])} has been owed for over 60 days",
                      "detail": f"{debtors['over_60_count']} debtor{'s' if debtors['over_60_count'] != 1 else ''}, "
                                f"out of {m.rand_whole(debtors['outstanding_cents'])} outstanding in total. Oldest: "
                                f"{debtors['oldest_days']} days since purchase. Follow up personally on the largest balances.",
                      "action": {"label": "Open debtors", "endpoint": "debtors.index"}})
    cash = o["cash"]["current"]
    if cash["credit_sales_cents"] > cash["debtor_payments_cents"] and cash["credit_sales_cents"] >= 100000:
        found.append({"kind": "cash", "severity": "medium",
                      "title": f"More credit given than collected ({o['period']['label']})",
                      "detail": f"New credit sales {m.rand_whole(cash['credit_sales_cents'])}; debtor payments received "
                                f"{m.rand_whole(cash['debtor_payments_cents'])}. Outstanding balances are growing.",
                      "action": {"label": "Open debtors", "endpoint": "debtors.index"}})

    slow = o["slow_stock"]
    if slow["count"]:
        value = slow["value_at_cost_cents"]
        found.append({"kind": "slow_stock", "severity": "medium" if value >= 500000 else "low",
                      "title": (f"{m.rand_whole(value)} at cost is tied up in {slow['count']} products with no sale in 90 days"
                                if value else f"{slow['count']} products in stock have not sold in 90 days"),
                      "detail": f"Largest: {_names(slow['items'], 3)}. "
                                + ("AutoStack has less than 90 days of sales history: confirm actual demand and earlier sales first. "
                                   "If they are low, consider" if o["history_days"] < 90 else "Consider") + " a promotion, a bundle with fitting, "
                                "or asking the supplier about a return or swap."
                                + (f" {slow['missing_cost']} have no cost price, so the value is incomplete." if slow["missing_cost"] else ""),
                      "action": {"label": "See slow stock", "anchor": "stock"}})

    margins = o["margins"]
    if margins["below_cost_count"]:
        found.append({"kind": "pricing", "severity": "high",
                      "title": f"{margins['below_cost_count']} product{'s are' if margins['below_cost_count'] > 1 else ' is'} priced below last purchase cost",
                      "detail": "; ".join(f"{_product_label(r)}: sells at {m.rand(r['selling_cents'])}, last cost "
                                          f"{m.rand(r['cost_cents'])}" for r in margins["below_cost"][:3]) + ".",
                      "action": {"label": "Check prices", "endpoint": "inventory.index"}})

    rises = [c for c in o["suppliers"]["changes"] if (c["change_pct"] or 0) >= 5]
    if rises:
        c = rises[0]
        found.append({"kind": "supplier", "severity": "low",
                      "title": f"Supplier cost up {c['change_pct']:g}% on {_product_label(c)}",
                      "detail": f"{m.rand(c['previous_cents'])} ({c['previous_supplier']}, {c['previous_day']}) to "
                                f"{m.rand(c['latest_cents'])} ({c['latest_supplier']}, {c['latest_day']}). Check the selling price still covers it."
                                + (f" {len(rises) - 1} other products also rose 5% or more." if len(rises) > 1 else ""),
                      "action": {"label": "Supplier invoices", "endpoint": "supplier_invoices.review_index"}})

    value = o["stock_value"]
    if value["products_in_stock"] and value["products_missing_cost"] and (value["cost_coverage_pct"] or 0) < 90:
        found.append({"kind": "data", "severity": "low",
                      "title": f"{value['products_missing_cost']} products in stock have no cost price",
                      "detail": "Stock value, margins and purchasing costs leave them out. Confirming supplier "
                                "invoices fills cost prices in automatically.",
                      "action": {"label": "Open stock", "endpoint": "inventory.index"}})

    if not o["history_days"]:
        found.append({"kind": "data", "severity": "low",
                      "title": "No completed sales recorded yet",
                      "detail": "Sales trends, best sellers, slow stock and purchase quantities need POS sales. "
                                "AutoStack AI will not guess them; they appear once sales are recorded.",
                      "action": {"label": "Open POS", "endpoint": "pos.index"}})
    elif o["history_days"] < 30:
        found.append({"kind": "data", "severity": "low",
                      "title": f"Only {o['history_days']} days of sales recorded",
                      "detail": "Trends, fast and slow movers and purchase quantities become reliable after about "
                                "90 days of POS sales.", "action": None})

    rank = {"high": 0, "medium": 1, "low": 2}
    found.sort(key=lambda f: rank[f["severity"]])
    return found[:MAX_PRIORITIES]
