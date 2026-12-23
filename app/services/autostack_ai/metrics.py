"""Verified, deterministic business calculations. Read-only; money in integer cents; no AI.

Definitions (they follow the existing AutoStack business rules):
- Sales: completed invoices, dated by business date (COALESCE(business_date, sale_date)). VAT is not separated:
  the POS records tax as 0, so sales are "as recorded at the POS".
- Product vs service revenue: each invoice's total (after its invoice-level discount) is shared over its lines
  in proportion to the line totals. This is for reporting only; no stored figure changes. The shares always add
  up exactly to the invoice total.
- Services: invoice lines of type "service", plus product rows filed under a service category or marked
  non-stock by the owner (older shops sold services as products).
- Money received: non-credit sales (cash, card, EFT) plus recorded debtor payments. Credit sales are NOT cash.
  These are recorded figures, not bank-reconciled.
- Debtor balance: amount_owed - total_paid_to_date - total_waived for open debts (not paid, cancelled or written
  off). Age is counted from the purchase date. Reminder dates are never treated as agreed payment deadlines.
- Stock value: physical stock on hand x last purchase cost, for products that have a cost. Products without a
  cost are counted, not guessed.
- Margins: no sale-line costs exist, so there is no exact historical gross profit. Margins here are estimates
  at today's last purchase cost and are labelled that way. There is no net profit: AutoStack holds no expenses.
"""
import json
import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

from ..stock_classification import is_physical, non_stock_codes, SERVICE_CATEGORIES
from ..stock_intelligence import StockIntelligenceEngine

INVOICE_DAY = "substr(COALESCE(i.business_date, i.sale_date), 1, 10)"
PAYMENT_DAY = "substr(COALESCE(ph.business_date, ph.payment_date), 1, 10)"
OPEN_DEBT = "d.is_paid = 0 AND COALESCE(d.status, '') NOT IN ('CANCELLED', 'WRITTEN_OFF')"
AGE_BUCKETS = ((0, 30, "0–30 days"), (31, 60, "31–60 days"), (61, 90, "61–90 days"), (91, None, "Over 90 days"))
DEFAULT_LEAD_DAYS = 7
DEFAULT_COVER_DAYS = 14
VAT_RATE = Decimal("0.15")
PRICES_INCLUDE_VAT_SETTING = "ai_prices_include_vat"   # "yes" | "no" | "" (unknown)


# ── money helpers ──────────────────────────────────────────────────────────────

def cents(value):
    """Integer cents from a stored REAL or string, rounded half up. Never through float arithmetic."""
    try:
        return int((Decimal(str(value or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return 0


def rand(value_cents):
    """R 1,234.56 from integer cents."""
    value_cents = int(value_cents)
    sign = "-" if value_cents < 0 else ""
    whole, part = divmod(abs(value_cents), 100)
    return f"{sign}R {whole:,}.{part:02d}"


def rand_whole(value_cents):
    """R 1,235 (rounded to the rand) for compact display."""
    value_cents = int(value_cents)
    sign = "-" if value_cents < 0 else ""
    whole = (abs(value_cents) + 50) // 100
    return f"{sign}R {whole:,}"


def pct_change(current, previous):
    """Percentage change to one decimal, or None when there is nothing to compare with."""
    if not previous:
        return None
    return float((Decimal(current - previous) * 100 / Decimal(previous)).quantize(Decimal("0.1"), ROUND_HALF_UP))


def pct(part, whole):
    if not whole:
        return None
    return float((Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"), ROUND_HALF_UP))


def allocate(total, weights):
    """Split integer `total` over integer `weights` proportionally; the parts always sum to `total`."""
    if not weights:
        return []
    base = sum(weights)
    if base <= 0:
        parts = [0] * len(weights)
        parts[0] = total
        return parts
    raw = [Decimal(total) * w / base for w in weights]
    parts = [int(r.to_integral_value(rounding="ROUND_FLOOR")) for r in raw]
    remainder = total - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (raw[i] - parts[i], weights[i]), reverse=True)
    for i in order[:remainder]:
        parts[i] += 1
    return parts


def qty(value):
    return f"{float(value or 0):g}"


# ── settings ───────────────────────────────────────────────────────────────────

def _setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row and row[0] is not None else default


def prices_include_vat(conn):
    value = str(_setting(conn, PRICES_INCLUDE_VAT_SETTING)).strip().lower()
    return {"yes": True, "no": False}.get(value)


# ── sales ──────────────────────────────────────────────────────────────────────

def _period_lines(conn, start, end, codes):
    """Completed invoices in [start, end] with their lines, each line carrying its share of the invoice total."""
    invoices = {}
    for r in conn.execute(f"""SELECT i.id, {INVOICE_DAY} AS day, i.total, i.discount, i.payment_method
                              FROM invoices i WHERE i.status='completed' AND {INVOICE_DAY} BETWEEN ? AND ?""",
                          (start.isoformat(), end.isoformat())):
        invoices[r["id"]] = {"id": r["id"], "day": r["day"], "total": cents(r["total"]),
                             "discount": cents(r["discount"]), "method": (r["payment_method"] or "cash").lower(),
                             "lines": []}
    if not invoices:
        return []
    rows = conn.execute(f"""
        SELECT ii.invoice_id, ii.item_type, ii.product_id, ii.service_id, ii.quantity, ii.total,
               p.code, p.name, p.category, p.brand, p.tyre_size, p.pattern, s.name AS service_name
        FROM invoice_items ii
        JOIN invoices i ON i.id = ii.invoice_id
        LEFT JOIN products p ON p.id = ii.product_id
        LEFT JOIN services s ON s.id = ii.service_id
        WHERE i.status='completed' AND {INVOICE_DAY} BETWEEN ? AND ?
        ORDER BY ii.id""", (start.isoformat(), end.isoformat())).fetchall()
    for r in rows:
        inv = invoices.get(r["invoice_id"])
        if inv is None:
            continue
        is_service = (r["item_type"] == "service" or
                      (r["product_id"] is not None and not is_physical(
                          {"category": r["category"], "code": r["code"]}, codes)))
        inv["lines"].append({
            "kind": "service" if is_service else "product",
            "legacy_service_product": bool(is_service and r["item_type"] != "service"),
            "product_id": r["product_id"], "service_id": r["service_id"],
            "name": (r["service_name"] if r["item_type"] == "service" else r["name"]) or "(deleted item)",
            "code": r["code"] or "", "brand": (r["brand"] or "").strip(), "size": (r["tyre_size"] or "").strip(),
            "pattern": (r["pattern"] or "").strip(),
            "quantity": float(r["quantity"] or 0), "line_cents": cents(r["total"]),
        })
    for inv in invoices.values():
        shares = allocate(inv["total"], [max(0, line["line_cents"]) for line in inv["lines"]])
        for line, share in zip(inv["lines"], shares):
            line["revenue_cents"] = share
    return list(invoices.values())


def sales_summary(conn, start, end, codes=None):
    codes = non_stock_codes(conn) if codes is None else codes
    invoices = _period_lines(conn, start, end, codes)
    total = sum(inv["total"] for inv in invoices)
    count = len(invoices)
    product = sum(l["revenue_cents"] for inv in invoices for l in inv["lines"] if l["kind"] == "product")
    service = sum(l["revenue_cents"] for inv in invoices for l in inv["lines"] if l["kind"] == "service")
    by_method = defaultdict(int)
    for inv in invoices:
        by_method[inv["method"]] += inv["total"]
    credit = by_method.get("credit", 0)
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "sales_cents": total, "invoice_count": count,
        "average_sale_cents": (total + count // 2) // count if count else 0,
        "product_revenue_cents": product, "service_revenue_cents": service,
        "unallocated_cents": total - product - service,
        "discount_cents": sum(inv["discount"] for inv in invoices),
        "credit_sales_cents": credit, "paid_at_sale_cents": total - credit,
        "by_method_cents": dict(by_method),
        "units_sold": round(sum(l["quantity"] for inv in invoices for l in inv["lines"] if l["kind"] == "product"), 2),
        "services_sold": round(sum(l["quantity"] for inv in invoices for l in inv["lines"] if l["kind"] == "service"), 2),
    }


def sales_comparison(conn, period, codes=None):
    codes = non_stock_codes(conn) if codes is None else codes
    current = sales_summary(conn, period.start, period.end, codes)
    previous = sales_summary(conn, period.compare.start, period.compare.end, codes) if period.compare else None
    change = {}
    if previous:
        for key in ("sales_cents", "invoice_count", "average_sale_cents", "product_revenue_cents",
                    "service_revenue_cents", "units_sold"):
            change[key] = pct_change(current[key], previous[key])
    return {"period": period.as_dict(), "current": current, "previous": previous, "change_pct": change}


def daily_sales(conn, start, end, codes=None):
    codes = non_stock_codes(conn) if codes is None else codes
    days = {}
    d = start
    while d <= end:
        days[d.isoformat()] = {"day": d.isoformat(), "product_cents": 0, "service_cents": 0, "total_cents": 0}
        d += timedelta(days=1)
    for inv in _period_lines(conn, start, end, codes):
        row = days.get(inv["day"])
        if row is None:
            continue
        row["total_cents"] += inv["total"]
        for line in inv["lines"]:
            row[f"{line['kind']}_cents"] += line["revenue_cents"]
    return list(days.values())


def top_sellers(conn, start, end, by="product", limit=10, codes=None):
    """Best sellers by units (products) or revenue (services), grouped by product, brand, tyre size or service."""
    if by not in ("product", "brand", "size", "service"):
        raise ValueError("Unknown grouping")
    codes = non_stock_codes(conn) if codes is None else codes
    groups = {}
    total_revenue = 0
    for inv in _period_lines(conn, start, end, codes):
        for line in inv["lines"]:
            if (by == "service") != (line["kind"] == "service"):
                continue
            total_revenue += line["revenue_cents"]
            if by == "product":
                key, label = ("p", line["product_id"]), line["name"]
            elif by == "brand":
                key = ("b", line["brand"].lower() or "")
                label = line["brand"] or "(brand not recorded)"
            elif by == "size":
                key = ("s", line["size"].upper().replace(" ", "") or "")
                label = line["size"] or "(size not recorded)"
            else:
                key = ("sv", line["name"].strip().lower())   # a legacy service product joins its service
                label = line["name"]
            g = groups.setdefault(key, {"label": label, "units": 0.0, "revenue_cents": 0, "invoices": set(),
                                        "product_id": line["product_id"] if by == "product" else None,
                                        "code": line["code"] if by == "product" else "",
                                        "brand": line["brand"] if by == "product" else "",
                                        "size": line["size"] if by == "product" else "",
                                        "pattern": line["pattern"] if by == "product" else ""})
            g["units"] += line["quantity"]
            g["revenue_cents"] += line["revenue_cents"]
            g["invoices"].add(inv["id"])
    ranked = sorted(groups.values(), key=lambda g: (g["revenue_cents"] if by == "service" else g["units"],
                                                   g["revenue_cents"]), reverse=True)
    result = []
    for g in ranked[:max(1, min(int(limit), 50))]:
        result.append({**{k: v for k, v in g.items() if k != "invoices"}, "units": round(g["units"], 2),
                       "sales_count": len(g["invoices"]), "revenue_share_pct": pct(g["revenue_cents"], total_revenue)})
    return result


# ── stock ──────────────────────────────────────────────────────────────────────

def stock_analysis(tenant_id, connect, today):
    """The stock engine over physical products, with every product's metrics (include_all)."""
    return StockIntelligenceEngine(tenant_id, lambda _tid: connect(), today=today).analyze_inventory(include_all=True)


def stock_value(analysis):
    products = analysis.get("products", [])
    in_stock = [p for p in products if p["current_stock"] > 0]
    costed = [p for p in in_stock if p["last_cost_price"] > 0]
    value = sum(cents(Decimal(str(p["current_stock"])) * Decimal(str(p["last_cost_price"]))) for p in costed)
    retail = sum(cents(Decimal(str(p["current_stock"])) * Decimal(str(p["selling_price"])))
                 for p in in_stock if p["selling_price"])
    units = sum(p["current_stock"] for p in in_stock)
    return {
        "value_at_cost_cents": value, "retail_value_cents": retail,
        "products_in_stock": len(in_stock), "units_in_stock": round(units, 2),
        "products_missing_cost": len(in_stock) - len(costed),
        "units_missing_cost": round(sum(p["current_stock"] for p in in_stock if p["last_cost_price"] <= 0), 2),
        "cost_coverage_pct": pct(len(costed), len(in_stock)),
        "basis": "Stock on hand x last purchase cost (excluding products with no cost price)",
    }


def slow_stock(analysis, limit=10):
    """Stock on hand with no sale in 90 days (dormant or never sold and older than 30 days), largest value first."""
    rows = []
    for p in analysis.get("products", []):
        if p["current_stock"] <= 0:
            continue
        flags = set(p["flags"])
        if not (flags & {"DORMANT", "NEVER_SOLD"}):
            continue
        value = cents(Decimal(str(p["current_stock"])) * Decimal(str(p["last_cost_price"]))) if p["last_cost_price"] > 0 else None
        rows.append({"product_id": p["product_id"], "code": p["product_code"], "name": p["product_name"],
                     "brand": p["brand"], "size": p["tyre_size"], "pattern": p["pattern"],
                     "stock": p["current_stock"], "value_at_cost_cents": value,
                     "days_since_last_sale": p["days_since_last_sale"], "never_sold": "NEVER_SOLD" in flags,
                     "reason": p["reason"]})
    rows.sort(key=lambda r: (r["value_at_cost_cents"] or 0, r["stock"]), reverse=True)
    return {"count": len(rows),
            "value_at_cost_cents": sum(r["value_at_cost_cents"] or 0 for r in rows),
            "missing_cost": sum(1 for r in rows if r["value_at_cost_cents"] is None),
            "items": rows[:limit]}


def stock_alerts(analysis, limit=10):
    """Products that are out, below or at their reorder level, or about to run out, most urgent first."""
    items = [i for i in analysis.get("attention_items", [])
             if i["stock_state"] != "ok" or "STOCK_COVER_LOW" in i["flags"]]
    order = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda i: (order[i["severity"]], -i["units_sold_30d"]))
    return [{"product_id": i["product_id"], "code": i["product_code"], "name": i["product_name"],
             "brand": i["brand"], "size": i["tyre_size"], "pattern": i["pattern"],
             "stock": i["current_stock"], "reorder_level": i["reorder_level"], "state": i["stock_state"],
             "severity": i["severity"], "sold_30d": i["units_sold_30d"], "sold_90d": i["units_sold_90d"],
             "days_left": i["estimated_days_remaining_30d"] if i["current_stock"] > 0 else 0,
             "reason": i["reason"]} for i in items[:limit]]


def _supplier_lead_times(conn):
    lead = {}
    for r in conn.execute("SELECT name, lead_time_days FROM suppliers"):
        name = str(r["name"] or "").strip().lower()
        if name and r["lead_time_days"] and int(r["lead_time_days"]) > 0:
            lead[name] = int(r["lead_time_days"])
    return lead


ORDER_NOW, ORDER_SOON, CAN_WAIT = "Order now", "Order soon", "Can wait"
INSUFFICIENT = "Insufficient information"
URGENCY_RANK = {ORDER_NOW: 0, ORDER_SOON: 1, CAN_WAIT: 2, INSUFFICIENT: 3}
MIN_SAFETY_DAYS = 3
REVIEW_DAYS = 7               # "soon": the safety stock would be reached within a week ...
REVIEW_DAYS_BELOW_LEVEL = 14  # ... or two weeks when the owner's own reorder level has already been reached
MIN_SALES_EVIDENCE = 2        # separate sales in 90 days: one bulk sale is not a sales speed
MIN_HISTORY_DAYS = 30


def safety_days(lead):
    """Extra days of stock kept for late deliveries and busy days: a quarter of the lead time, at least 3."""
    return max(MIN_SAFETY_DAYS, math.ceil(lead / 4))


def _cover_status(days_left, lead, below_level):
    buffer = lead + safety_days(lead)
    if days_left <= buffer:
        return ORDER_NOW
    return ORDER_SOON if days_left <= buffer + (REVIEW_DAYS_BELOW_LEVEL if below_level else REVIEW_DAYS) else CAN_WAIT


def purchase_urgency(stock, sold_30d, sold_90d, sales_90d, history_days, lead, lead_source="supplier", reorder_level=0):
    """(urgency, days of stock left or None, reason) for one product. Stock need only: it says nothing about cash.

    Order now: at the recent sales speed the stock runs out before a delivery ordered today, plus the safety stock.
    Order soon: that point is reached within a week (two weeks when already at the owner's reorder level).
    Can wait: the stock lasts longer. Being below the reorder level alone never makes an order urgent.
    Insufficient information: too few separate sales, or too short a history to tell those apart.
    """
    stock = max(0.0, float(stock or 0))
    below = bool(reorder_level) and stock <= reorder_level
    if sold_90d <= 0:
        return INSUFFICIENT, None, "No sales in the last 90 days, so there is no sales speed to base an order on."
    if sales_90d < MIN_SALES_EVIDENCE:
        return INSUFFICIENT, None, "Only one sale in the last 90 days, too little to judge how fast it sells."
    rate = sold_30d / 30.0 if sold_30d > 0 else sold_90d / 90.0
    days_left = round(stock / rate, 1)
    safety = safety_days(lead)
    delivery = f"{lead} days for delivery{'' if lead_source == 'supplier' else ' (estimated default)'}"
    need = f"{delivery} plus {safety} days of safety stock"
    if stock <= 0:
        if sold_30d <= 0:
            return ORDER_SOON, 0, "Out of stock. None sold in the last 30 days, possibly because there was none to sell."
        if rate * (lead + safety) < 1:
            return ORDER_SOON, 0, "Out of stock, but it sells slowly: less than one is likely to sell before a delivery arrives."
        return ORDER_NOW, 0, f"Out of stock and still selling: {qty(sold_30d)} sold in the last 30 days."
    status = _cover_status(days_left, lead, below)
    if 0 < history_days < MIN_HISTORY_DAYS and sold_30d > 0:
        # A 30-day average understates the speed of a product recorded for less time. Decide only if both agree.
        if _cover_status(stock / (sold_30d / history_days), lead, below) != status:
            return INSUFFICIENT, days_left, (f"Only {history_days} days of sales are recorded, too short to tell how "
                                             "long this stock will last.")
    if status == ORDER_NOW:
        reason = f"About {days_left:g} days of stock left, against {need}."
    elif status == ORDER_SOON:
        reason = (f"About {days_left:g} days of stock left. Within {'two weeks' if below else 'a week'} that will be "
                  f"down to {need}.")
    else:
        reason = f"About {days_left:g} days of stock left, more than a week beyond {need}."
        if below:
            reason = f"At or below its reorder level of {qty(reorder_level)}, but about {days_left:g} days of stock are left, more than a week beyond {need}."
    return status, days_left, reason


def _sales_evidence(conn, today):
    """product id -> (separate completed sales in 90 days, first of them), and the shop's first sale day."""
    since = (today - timedelta(days=90)).isoformat()
    rows = conn.execute(f"""SELECT ii.product_id, COUNT(DISTINCT i.id), MIN({INVOICE_DAY})
                            FROM invoice_items ii JOIN invoices i ON i.id = ii.invoice_id
                            WHERE i.status = 'completed' AND ii.product_id IS NOT NULL AND {INVOICE_DAY} >= ?
                            GROUP BY ii.product_id""", (since,)).fetchall()
    first = conn.execute(f"SELECT MIN({INVOICE_DAY}) FROM invoices i WHERE i.status = 'completed'").fetchone()[0]
    return {r[0]: (r[1], r[2]) for r in rows}, first


def _days_since(day, today):
    try:
        return (today - date.fromisoformat(str(day)[:10])).days
    except (TypeError, ValueError):
        return None


def purchase_suggestions(conn, analysis, cover_days=DEFAULT_COVER_DAYS, limit=15):
    """How urgently each selling product must be ordered, and how many to order when it must.

    Only "Order now" and "Order soon" products get a quantity: enough to cover lead time plus `cover_days` at the
    real sales speed (the last 30 days weighted 60%, the last 90 days 40%). Products that would need topping up
    but can wait, or whose sales are too few to judge, are listed without one. The totals cover the orders only.
    Nothing is ordered: the owner reviews the list and creates a purchase order themselves.
    `urgency` holds the status of every physical product, listed or not.
    """
    lead_times = _supplier_lead_times(conn)
    today = date.fromisoformat(analysis["business_date"])
    evidence, first_sale = _sales_evidence(conn, today)
    shop_days = _days_since(first_sale, today)
    rows, urgency = [], {}
    for p in analysis.get("products", []):
        supplier = (p["supplier"] or "").strip()
        lead = lead_times.get(supplier.lower())
        lead_source = "supplier" if lead else "default"
        lead = lead or DEFAULT_LEAD_DAYS
        sales, first = evidence.get(p["product_id"], (0, None))
        recorded = [d for d in (shop_days, _days_since(p["created_at"], today)) if d is not None]
        history = max(min(recorded, default=0), _days_since(first, today) or 0) + 1
        status, days_left, reason = purchase_urgency(p["current_stock"], p["units_sold_30d"], p["units_sold_90d"], sales,
                                                     history, lead, lead_source, p["reorder_level"])
        urgency[p["product_id"]] = status
        if p["units_sold_90d"] <= 0:
            continue
        daily = 0.6 * (p["units_sold_30d"] / 30.0) + 0.4 * (p["units_sold_90d"] / 90.0)
        need = math.ceil(daily * (lead + cover_days) - 1e-9)
        if p["reorder_level"] > 0:
            need = max(need, math.ceil(p["reorder_level"]))
        stock = max(0.0, p["current_stock"])
        order = math.ceil(need - stock)
        buy = status in (ORDER_NOW, ORDER_SOON)
        if buy:      # at least enough to leave the "soon" range at the recent speed
            order = max(order, 1, math.ceil(p["units_sold_30d"] / 30.0 * (lead + safety_days(lead) + REVIEW_DAYS) - stock - 1e-9))
        elif order <= 0:
            continue
        cost = p["last_cost_price"]
        rows.append({
            "product_id": p["product_id"], "code": p["product_code"], "name": p["product_name"],
            "brand": p["brand"], "size": p["tyre_size"], "pattern": p["pattern"], "supplier": supplier,
            "stock": p["current_stock"], "sold_30d": p["units_sold_30d"], "sold_90d": p["units_sold_90d"],
            "daily_demand": round(daily, 2), "lead_days": lead, "lead_source": lead_source,
            "safety_days": safety_days(lead), "cover_days": cover_days, "urgency": status,
            "order_qty": order if buy else None, "days_left": days_left,
            "unit_cost_cents": cents(cost) if cost > 0 else None,
            "estimated_cost_cents": cents(Decimal(str(cost)) * order) if buy and cost > 0 else None,
            "severity": {ORDER_NOW: "high", ORDER_SOON: "medium"}.get(status, "low"), "why": reason,
        })
    rows.sort(key=lambda r: (URGENCY_RANK[r["urgency"]], r["days_left"] if r["days_left"] is not None else 9999,
                             -r["sold_30d"]))
    orders = [r for r in rows if r["order_qty"]]
    costed = [r for r in orders if r["estimated_cost_cents"] is not None]
    return {"items": rows[:limit], "count": len(orders), "urgency": urgency,
            "now_count": sum(r["urgency"] == ORDER_NOW for r in orders),
            "total_units": sum(r["order_qty"] for r in orders),
            "estimated_cost_cents": sum(r["estimated_cost_cents"] for r in costed),
            "missing_cost": len(orders) - len(costed), "cover_days": cover_days,
            "default_lead": any(r["lead_source"] == "default" for r in rows),
            "basis": "Sales speed x (supplier lead time + cover days), less stock on hand; last purchase cost"}


# ── debtors and cash ───────────────────────────────────────────────────────────

def _waived_column(conn):
    return "total_waived" in {r[1] for r in conn.execute("PRAGMA table_info(debtors)")}


def debtor_summary(conn, today, limit=8):
    waived = "COALESCE(d.total_waived, 0)" if _waived_column(conn) else "0"
    rows = conn.execute(f"""SELECT d.id, d.name, d.amount_owed, d.total_paid_to_date, {waived} AS waived,
                                   d.date_of_purchase
                            FROM debtors d WHERE {OPEN_DEBT}""").fetchall()
    buckets = [{"label": label, "from": lo, "to": hi, "count": 0, "balance_cents": 0} for lo, hi, label in AGE_BUCKETS]
    open_debts = []
    unknown_age = 0
    for r in rows:
        balance = max(0, cents(r["amount_owed"]) - cents(r["total_paid_to_date"]) - cents(r["waived"]))
        if balance <= 0:
            continue
        try:
            age = (today - date.fromisoformat(str(r["date_of_purchase"])[:10])).days
        except (TypeError, ValueError):
            age = None
        if age is None:
            unknown_age += balance
        else:
            for b in buckets:
                if age >= b["from"] and (b["to"] is None or age <= b["to"]):
                    b["count"] += 1
                    b["balance_cents"] += balance
                    break
        open_debts.append({"debtor_id": r["id"], "name": r["name"], "balance_cents": balance, "age_days": age})
    open_debts.sort(key=lambda d: d["balance_cents"], reverse=True)
    total = sum(d["balance_cents"] for d in open_debts)
    over_60 = sum(b["balance_cents"] for b in buckets if b["from"] >= 61)
    ages = [d["age_days"] for d in open_debts if d["age_days"] is not None]
    return {"outstanding_cents": total, "debtor_count": len(open_debts), "buckets": buckets,
            "over_60_cents": over_60, "over_60_count": sum(b["count"] for b in buckets if b["from"] >= 61),
            "unknown_age_cents": unknown_age, "oldest_days": max(ages) if ages else None,
            "largest": open_debts[:limit],
            "basis": "Amount owed less payments and waivers; age from the purchase date (not a due date)"}


def collections(conn, start, end):
    """Debtor payments recorded in the period, and new credit given in the period."""
    paid = conn.execute(f"""SELECT COALESCE(SUM(CAST(ROUND(ph.amount_paid * 100) AS INTEGER)), 0), COUNT(*)
                            FROM payment_history ph WHERE {PAYMENT_DAY} BETWEEN ? AND ?""",
                        (start.isoformat(), end.isoformat())).fetchone()
    credit = conn.execute(f"""SELECT COALESCE(SUM(CAST(ROUND(i.total * 100) AS INTEGER)), 0), COUNT(*)
                              FROM invoices i WHERE i.status='completed' AND lower(i.payment_method)='credit'
                              AND {INVOICE_DAY} BETWEEN ? AND ?""", (start.isoformat(), end.isoformat())).fetchone()
    return {"collected_cents": int(paid[0]), "payment_count": int(paid[1]),
            "new_credit_cents": int(credit[0]), "credit_sale_count": int(credit[1])}


def average_days_to_pay(conn, today, lookback_days=180):
    rows = conn.execute("""SELECT date_of_purchase, last_payment_date FROM debtors
                           WHERE is_paid=1 AND COALESCE(status,'') NOT IN ('CANCELLED','WRITTEN_OFF')
                             AND last_payment_date IS NOT NULL AND date_of_purchase IS NOT NULL""").fetchall()
    days = []
    cutoff = today - timedelta(days=lookback_days)
    for r in rows:
        try:
            bought = date.fromisoformat(str(r[0])[:10])
            paid = date.fromisoformat(str(r[1])[:10])
        except (TypeError, ValueError):
            continue
        if paid >= cutoff and paid >= bought:
            days.append((paid - bought).days)
    return {"average_days": round(sum(days) / len(days)) if days else None, "debts_counted": len(days),
            "lookback_days": lookback_days}


def cash_flow(conn, period, codes=None):
    """Money received (non-credit sales + debtor payments) against credit given, with the comparison period."""
    def one(start, end):
        s = sales_summary(conn, start, end, codes)
        c = collections(conn, start, end)
        methods = {m: s["by_method_cents"].get(m, 0) for m in ("cash", "card", "eft")}
        return {"paid_at_sale_cents": s["paid_at_sale_cents"], "by_method_cents": methods,
                "debtor_payments_cents": c["collected_cents"], "debtor_payment_count": c["payment_count"],
                "received_cents": s["paid_at_sale_cents"] + c["collected_cents"],
                "credit_sales_cents": s["credit_sales_cents"], "credit_sale_count": c["credit_sale_count"]}
    current = one(period.start, period.end)
    previous = one(period.compare.start, period.compare.end) if period.compare else None
    return {"period": period.as_dict(), "current": current, "previous": previous,
            "change_pct": {"received_cents": pct_change(current["received_cents"], previous["received_cents"])}
            if previous else {},
            "basis": "Recorded cash, card and EFT sales plus recorded debtor payments; credit sales are not cash; "
                     "not bank-reconciled"}


# ── suppliers and margins ──────────────────────────────────────────────────────

def supplier_price_history(conn, limit=10, physical_ids=None):
    """Unit costs from CONFIRMED supplier invoices only. A change or comparison needs at least two purchases."""
    purchases = defaultdict(list)
    for r in conn.execute("""SELECT c.receipt_json, si.invoice_date, si.supplier_name
                             FROM supplier_invoice_confirmations c
                             JOIN supplier_invoices si ON si.id = c.supplier_invoice_id"""):
        try:
            receipt = json.loads(r["receipt_json"] or "{}")
        except ValueError:
            continue
        day = str(receipt.get("invoice_date") or r["invoice_date"] or "")[:10]
        supplier = str(receipt.get("supplier_name") or r["supplier_name"] or "").strip()
        for line in receipt.get("lines") or []:
            if line.get("service") or not line.get("product_id"):
                continue
            try:
                unit = Decimal(str(line.get("effective_unit_cost") or line.get("unit_cost")))
                quantity = Decimal(str(line.get("quantity")))
            except (InvalidOperation, ValueError, TypeError):
                continue
            if unit <= 0 or quantity <= 0:
                continue
            pid = int(line["product_id"])
            if physical_ids is not None and pid not in physical_ids:
                continue
            purchases[pid].append({"day": day, "supplier": supplier, "unit_cents": cents(unit),
                                   "quantity": float(quantity)})
    names = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, code, name, brand, tyre_size FROM products WHERE (deleted=0 OR deleted IS NULL)")}
    changes, comparisons = [], []
    for pid, rows in purchases.items():
        if pid not in names:
            continue
        rows.sort(key=lambda x: x["day"])
        info = names[pid]
        base = {"product_id": pid, "code": info["code"], "name": info["name"], "brand": info["brand"] or "",
                "size": info["tyre_size"] or "", "purchases": len(rows)}
        if len(rows) >= 2 and rows[-1]["unit_cents"] != rows[-2]["unit_cents"]:
            last, prev = rows[-1], rows[-2]
            changes.append({**base, "previous_cents": prev["unit_cents"], "previous_day": prev["day"],
                            "previous_supplier": prev["supplier"], "latest_cents": last["unit_cents"],
                            "latest_day": last["day"], "latest_supplier": last["supplier"],
                            "change_pct": pct_change(last["unit_cents"], prev["unit_cents"])})
        latest_by_supplier = {}
        for row in rows:
            latest_by_supplier[row["supplier"].lower()] = row
        if len(latest_by_supplier) >= 2:
            offers = sorted(latest_by_supplier.values(), key=lambda x: x["unit_cents"])
            comparisons.append({**base, "cheapest_supplier": offers[0]["supplier"], "cheapest_cents": offers[0]["unit_cents"],
                                "cheapest_day": offers[0]["day"], "dearest_supplier": offers[-1]["supplier"],
                                "dearest_cents": offers[-1]["unit_cents"], "dearest_day": offers[-1]["day"]})
    changes.sort(key=lambda c: abs(c["change_pct"] or 0), reverse=True)
    comparisons.sort(key=lambda c: c["dearest_cents"] - c["cheapest_cents"], reverse=True)
    return {"products_with_history": len(purchases), "changes": changes[:limit], "comparisons": comparisons[:limit],
            "basis": "Unit cost after invoice discounts, from confirmed supplier invoices only"}


def margin_estimate(conn, analysis, start, end, codes=None):
    """Estimated margins at TODAY's last purchase cost. Not historical gross profit: sale lines hold no cost."""
    codes = non_stock_codes(conn) if codes is None else codes
    include_vat = prices_include_vat(conn)
    divisor = (1 + VAT_RATE) if include_vat else Decimal(1)
    products = {p["product_id"]: p for p in analysis.get("products", [])}
    list_rows = []
    for p in products.values():
        if not p["selling_price"] or p["selling_price"] <= 0 or p["last_cost_price"] <= 0:
            continue
        sell = Decimal(str(p["selling_price"])) / divisor
        cost = Decimal(str(p["last_cost_price"]))
        margin = float(((sell - cost) * 100 / sell).quantize(Decimal("0.1"), ROUND_HALF_UP))
        list_rows.append({"product_id": p["product_id"], "code": p["product_code"], "name": p["product_name"],
                          "brand": p["brand"], "size": p["tyre_size"], "selling_cents": cents(p["selling_price"]),
                          "cost_cents": cents(cost), "margin_pct": margin, "sold_90d": p["units_sold_90d"]})
    below_cost = sorted([r for r in list_rows if r["margin_pct"] < 0], key=lambda r: r["margin_pct"])
    low_margin = sorted([r for r in list_rows if 0 <= r["margin_pct"] < 10 and r["sold_90d"] > 0],
                        key=lambda r: r["margin_pct"])
    revenue = covered = cost_total = 0
    for inv in _period_lines(conn, start, end, codes):
        for line in inv["lines"]:
            if line["kind"] != "product":
                continue
            revenue += line["revenue_cents"]
            p = products.get(line["product_id"])
            if p and p["last_cost_price"] > 0:
                covered += line["revenue_cents"]
                cost_total += cents(Decimal(str(p["last_cost_price"])) * Decimal(str(line["quantity"])))
    covered_ex = int((Decimal(covered) / divisor).to_integral_value(ROUND_HALF_UP))
    estimate = covered_ex - cost_total if covered else None
    return {
        "prices_include_vat": include_vat,
        "estimated_gross_profit_cents": estimate,
        "estimated_margin_pct": pct(estimate, covered_ex) if estimate is not None else None,
        "revenue_covered_cents": covered, "product_revenue_cents": revenue,
        "revenue_coverage_pct": pct(covered, revenue),
        "products_priced": len(list_rows), "below_cost": below_cost[:10], "below_cost_count": len(below_cost),
        "low_margin": low_margin[:10],
        "limitations": [
            "Estimate only: AutoStack does not store the cost of each sale, so today's last purchase cost is used.",
            "Products without a cost price are left out (see revenue coverage).",
            ("Selling prices are treated as including 15% VAT and supplier costs exclude VAT." if include_vat else
             "Selling prices are treated as excluding VAT." if include_vat is False else
             "Not yet set whether selling prices include VAT; prices are compared as recorded, which overstates "
             "margins by about 13 points if they include VAT."),
            "This is not net profit: AutoStack has no expense records.",
        ],
    }
