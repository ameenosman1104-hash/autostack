"""The only data the AI can see: a fixed set of read-only tools over the verified calculations.

- Each tool takes fixed, enumerated arguments. Unknown tools or arguments are rejected; there is no free-form
  query, no SQL, no write, message, order or payment of any kind.
- The tenant comes from the signed-in session (ToolContext), never from the model.
- Results hold only aggregates and product data. Debtors appear as "Debtor 1", "Debtor 2" with balances and
  ages; customer names, phones and emails are never included.
- Every result carries `display` rows (label, value) that the page shows as the verified figures behind an
  answer, and the raw values used to check that every number in the AI's answer came from these results.
"""
import re
from datetime import date

from .. import shop_time
from ..stock_classification import non_stock_codes
from . import metrics as m
from .periods import resolve
from .privacy import clean_text
from .readonly import get_readonly_conn

PERIODS = ["today", "week", "month", "last_month", "last_30", "last_90"]
GROUPINGS = ["product", "brand", "size", "service"]


class ToolError(ValueError):
    pass


class ToolContext:
    """One tenant, one read-only connection, the stock analysis computed at most once."""

    def __init__(self, tenant_id, today=None):
        self.tenant_id = tenant_id
        self.conn = get_readonly_conn(tenant_id)
        self.today = today or date.fromisoformat(shop_time.today_business_date(self.conn))
        self.codes = non_stock_codes(self.conn)
        self._analysis = None
        self._purchasing = None

    @property
    def purchasing(self):
        if self._purchasing is None:
            self._purchasing = m.purchase_suggestions(self.conn, self.analysis, limit=100000)
        return self._purchasing

    @property
    def urgency(self):
        """Calculated purchasing urgency of every physical product, by the name the AI sees."""
        status = self.purchasing["urgency"]
        return {_label({"name": p["product_name"], "brand": p["brand"], "size": p["tyre_size"], "pattern": p["pattern"]}):
                status[p["product_id"]] for p in self.analysis["products"]}

    @property
    def analysis(self):
        if self._analysis is None:
            self._analysis = m.stock_analysis(self.tenant_id, lambda: get_readonly_conn(self.tenant_id), self.today)
        return self._analysis

    def period(self, kind):
        if kind not in PERIODS:
            raise ToolError("Unknown period")
        return resolve(kind, self.today)

    def close(self):
        self.conn.close()


def _label(item):
    name = clean_text(item.get("name") or item.get("label"))
    missing = [clean_text(b, 40) for b in (item.get("brand"), item.get("size"), item.get("pattern"))
               if b and str(b).lower() not in name.lower()]
    return f"{name} ({' '.join(missing)})" if missing else name


def _r(c):
    return m.rand(c) if c is not None else "not available"


def _pct(v):
    return f"{v:+g}%" if v is not None else "no comparison"


def _comparison_warning(p, change, current, previous, count=None):
    """Why a change against the comparison period may mislead, or None when it can be read normally."""
    if previous <= 0:
        return f"Nothing was recorded in {p.compare.label}, so no growth rate can be calculated." if current > 0 else None
    if change is not None and change >= 100 and (previous * 5 < current or (count is not None and count < 5)):
        sales = "" if count is None else f" from {count} sale{'s' if count != 1 else ''}"
        return (f"The comparison period ({p.compare.label}) recorded only {_r(previous)}{sales}. The {_pct(change)} "
                "change comes from that very low base and is not a normal growth rate.")
    if p.kind == "week" and p.days <= 3:
        return f"This week covers only {p.days} day{'s' if p.days != 1 else ''} so far, too short to show a trend."
    return None


# ── tools ──────────────────────────────────────────────────────────────────────

def sales_summary(ctx, period):
    p = ctx.period(period)
    s = m.sales_comparison(ctx.conn, p, ctx.codes)
    cur, prev, ch = s["current"], s["previous"], s["change_pct"]
    data = {
        "period": f"{p.label} ({p.start} to {p.end})",
        "compared_with": f"{p.compare.label} ({p.compare.start} to {p.compare.end})",
        "sales": _r(cur["sales_cents"]), "previous_sales": _r(prev["sales_cents"]),
        "sales_change_pct": ch["sales_cents"], "sales_difference": _r(cur["sales_cents"] - prev["sales_cents"]),
        "invoices": cur["invoice_count"], "previous_invoices": prev["invoice_count"],
        "average_sale": _r(cur["average_sale_cents"]), "previous_average_sale": _r(prev["average_sale_cents"]),
        "average_sale_change_pct": ch["average_sale_cents"],
        "tyre_and_product_revenue": _r(cur["product_revenue_cents"]),
        "service_revenue": _r(cur["service_revenue_cents"]),
        "service_share_pct": m.pct(cur["service_revenue_cents"], cur["sales_cents"]),
        "units_sold": cur["units_sold"], "previous_units_sold": prev["units_sold"],
        "credit_sales": _r(cur["credit_sales_cents"]), "paid_at_sale": _r(cur["paid_at_sale_cents"]),
        "invoice_discounts": _r(cur["discount_cents"]),
    }
    display = [("Sales", f"{data['sales']} ({_pct(data['sales_change_pct'])} vs {p.compare.label})"),
               (f"Sales, {p.compare.label}", data["previous_sales"]),
               ("Invoices", f"{cur['invoice_count']} (was {prev['invoice_count']})"),
               ("Average sale", f"{data['average_sale']} (was {data['previous_average_sale']})"),
               ("Tyres and products / services", f"{data['tyre_and_product_revenue']} / {data['service_revenue']}"),
               ("Credit sales (not yet paid)", data["credit_sales"])]
    warning = _comparison_warning(p, ch["sales_cents"], cur["sales_cents"], prev["sales_cents"], prev["invoice_count"])
    if warning:
        data["comparison_warning"] = warning
        display.insert(2, ("About this comparison", warning))
    notes = ["Sales are as recorded at the POS; VAT is not separated.",
             "Returns are not recorded in this version, so sales are not net of returns."]
    return data, display, notes


def top_sellers(ctx, by, period, limit):
    if by not in GROUPINGS:
        raise ToolError("Unknown grouping")
    p = ctx.period(period)
    rows = m.top_sellers(ctx.conn, p.start, p.end, by, limit, ctx.codes)
    items = []
    for i, r in enumerate(rows, 1):
        label = _label(r) if by == "product" else clean_text(r["label"])
        items.append({"rank": i, "item": label, "code": clean_text(r.get("code"), 40) or None,
                      "units": r["units"], "revenue": _r(r["revenue_cents"]),
                      "share_of_revenue_pct": r["revenue_share_pct"]})
    data = {"period": f"{p.label} ({p.start} to {p.end})", "grouped_by": by, "items": items}
    unit = "services" if by == "service" else "units"
    display = [(f"{it['rank']}. {it['item']}", f"{it['units']:g} {unit}, {it['revenue']}") for it in items]
    notes = [] if items else [f"No {by} sales recorded in this period."]
    if by in ("brand", "size"):
        notes.append("Grouped by each product's current brand and size as recorded in stock.")
    return data, display, notes


def stock_alerts(ctx, limit):
    rows = m.stock_alerts(ctx.analysis, limit)
    s = ctx.analysis["summary"]
    items = [{"product": _label(r), "code": clean_text(r["code"], 40), "state": r["state"].replace("_", " "),
              "purchase_urgency": ctx.purchasing["urgency"][r["product_id"]], "in_stock": r["stock"], "reorder_level": r["reorder_level"],
              "sold_last_30_days": r["sold_30d"], "sold_last_90_days": r["sold_90d"],
              "days_of_stock_left": r["days_left"], "summary": clean_text(r["reason"], 200)} for r in rows]
    data = {"out_of_stock": s["out_of_stock_count"], "below_reorder_level": s["below_reorder_count"],
            "at_reorder_level": s["at_reorder_count"], "physical_products": s["total_products"],
            "services_excluded": s["excluded_non_stock"], "items": items}
    display = [("Out of stock / below / at reorder level",
                f"{s['out_of_stock_count']} / {s['below_reorder_count']} / {s['at_reorder_count']}")]
    display += [(it["product"], f"{it['purchase_urgency']}: {it['summary']}") for it in items]
    return data, display, ["Services and non-stock items are excluded from stock analysis."]


LEAD_SOURCES = {"supplier": "set for this supplier", "default": "estimated default, not set for this supplier"}


def purchase_suggestions(ctx, limit):
    p = ctx.purchasing
    items = []
    for r in p["items"][:limit]:
        item = {"product": _label(r), "code": clean_text(r["code"], 40), "supplier": clean_text(r["supplier"]) or None,
                "purchase_urgency": r["urgency"], "in_stock": r["stock"], "sold_last_30_days": r["sold_30d"],
                "sold_last_90_days": r["sold_90d"], "days_of_stock_left": r["days_left"],
                "daily_demand": r["daily_demand"], "lead_time_days": r["lead_days"],
                "lead_time_source": LEAD_SOURCES[r["lead_source"]], "safety_stock_days": r["safety_days"],
                "why": clean_text(r["why"], 300)}
        if r["order_qty"]:       # a product that can wait has no quantity to order
            item.update(order_quantity=r["order_qty"], estimated_cost=_r(r["estimated_cost_cents"]))
        items.append(item)
    data = {"products_to_order": p["count"], "total_units": p["total_units"],
            "estimated_total_cost": _r(p["estimated_cost_cents"]), "products_without_cost": p["missing_cost"],
            "cover_days": p["cover_days"], "items": items}
    if not p["count"]:
        data = {"result": "No product needs ordering now or soon.", "items": items}
    display = [("Suggested order", f"{p['total_units']} units across {p['count']} products, about "
                                   f"{_r(p['estimated_cost_cents'])} at last cost" if p["count"] else "Nothing needs ordering now")]
    display += [(it["product"], it["purchase_urgency"]
                 + (f", {it['order_quantity']} units, {it['estimated_cost']}" if "order_quantity" in it else "") + f". {it['why']}")
                for it in items]
    notes = ["Suggestions only: nothing is ordered. Costs use each product's last purchase cost.",
             "Urgency shows what the stock needs, not what you can afford: AutoStack does not know your bank balance."]
    if p["default_lead"]:
        notes.append(f"Where a supplier has no lead time set, an estimated default of {m.DEFAULT_LEAD_DAYS} days is used. "
                     "Set the real one under Suppliers.")
    return data, display, notes


def slow_stock(ctx, limit):
    s = m.slow_stock(ctx.analysis, limit)
    items = [{"product": _label(r), "code": clean_text(r["code"], 40), "in_stock": r["stock"],
              "value_at_cost": _r(r["value_at_cost_cents"]), "days_since_last_sale": r["days_since_last_sale"],
              "never_sold": r["never_sold"]} for r in s["items"]]
    data = {"products": s["count"], "value_at_cost": _r(s["value_at_cost_cents"]),
            "products_without_cost": s["missing_cost"], "items": items}
    display = [("No sale in 90 days", f"{s['count']} products, {_r(s['value_at_cost_cents'])} at cost")]
    display += [(it["product"], f"{it['in_stock']:g} in stock, {it['value_at_cost']}"
                 + (", never sold" if it["never_sold"] else f", last sale {it['days_since_last_sale']} days ago"))
                for it in items]
    return data, display, ["'Never sold' means no sale recorded in AutoStack since the product was added."]


def stock_value(ctx):
    v = m.stock_value(ctx.analysis)
    data = {"value_at_last_cost": _r(v["value_at_cost_cents"]), "retail_value": _r(v["retail_value_cents"]),
            "products_in_stock": v["products_in_stock"], "units_in_stock": v["units_in_stock"],
            "products_without_cost": v["products_missing_cost"], "units_without_cost": v["units_missing_cost"],
            "cost_coverage_pct": v["cost_coverage_pct"]}
    display = [("Stock at last purchase cost", data["value_at_last_cost"]),
               ("Stock at selling price", data["retail_value"]),
               ("Products in stock without a cost price", str(v["products_missing_cost"]))]
    return data, display, [v["basis"] + "."]


def debtor_summary(ctx):
    d = m.debtor_summary(ctx.conn, ctx.today)
    month = ctx.period("month")
    collected = m.collections(ctx.conn, month.start, month.end)
    pay = m.average_days_to_pay(ctx.conn, ctx.today)
    data = {"outstanding": _r(d["outstanding_cents"]), "debtors": d["debtor_count"],
            "owed_over_60_days": _r(d["over_60_cents"]), "debtors_over_60_days": d["over_60_count"],
            "oldest_debt_days": d["oldest_days"],
            "age_buckets": [{"age": b["label"], "debtors": b["count"], "balance": _r(b["balance_cents"])}
                            for b in d["buckets"]],
            "largest_balances": [{"debtor": f"Debtor {i}", "balance": _r(x["balance_cents"]), "age_days": x["age_days"]}
                                 for i, x in enumerate(d["largest"][:5], 1)],
            "collected_this_month": _r(collected["collected_cents"]),
            "new_credit_this_month": _r(collected["new_credit_cents"]),
            "average_days_to_pay": pay["average_days"], "paid_debts_counted": pay["debts_counted"]}
    display = [("Outstanding", f"{data['outstanding']} from {d['debtor_count']} debtors"),
               ("Owed for over 60 days", f"{data['owed_over_60_days']} ({d['over_60_count']} debtors)")]
    display += [(b["age"], f"{b['balance']} ({b['debtors']})") for b in data["age_buckets"]]
    display += [("Collected / new credit this month", f"{data['collected_this_month']} / {data['new_credit_this_month']}")]
    notes = ["Age is counted from the purchase date. AutoStack holds no agreed due dates; reminder dates are not deadlines.",
             "Debtors are anonymised for the AI; names stay in AutoStack."]
    return data, display, notes


def cash_flow(ctx, period):
    p = ctx.period(period)
    c = m.cash_flow(ctx.conn, p, ctx.codes)
    cur, prev = c["current"], c["previous"]
    data = {"period": f"{p.label} ({p.start} to {p.end})", "money_received": _r(cur["received_cents"]),
            "previous_money_received": _r(prev["received_cents"]),
            "money_received_change_pct": c["change_pct"].get("received_cents"),
            "paid_at_sale": _r(cur["paid_at_sale_cents"]),
            "cash": _r(cur["by_method_cents"]["cash"]), "card": _r(cur["by_method_cents"]["card"]),
            "eft": _r(cur["by_method_cents"]["eft"]), "debtor_payments": _r(cur["debtor_payments_cents"]),
            "credit_sales_not_yet_paid": _r(cur["credit_sales_cents"]),
            "credit_minus_collected": _r(cur["credit_sales_cents"] - cur["debtor_payments_cents"])}
    display = [("Money received", f"{data['money_received']} ({_pct(data['money_received_change_pct'])})"),
               ("Cash / card / EFT", f"{data['cash']} / {data['card']} / {data['eft']}"),
               ("Debtor payments", data["debtor_payments"]),
               ("Credit sales (not cash)", data["credit_sales_not_yet_paid"])]
    warning = _comparison_warning(p, data["money_received_change_pct"], cur["received_cents"], prev["received_cents"])
    if warning:
        data["comparison_warning"] = warning
    return data, display, [c["basis"] + "."]


def supplier_prices(ctx):
    s = m.supplier_price_history(ctx.conn, 8, {p["product_id"] for p in ctx.analysis["products"]})
    data = {"products_with_purchase_history": s["products_with_history"],
            "cost_changes": [{"product": _label(c), "previous_cost": _r(c["previous_cents"]),
                              "previous_date": c["previous_day"], "previous_supplier": clean_text(c["previous_supplier"]),
                              "latest_cost": _r(c["latest_cents"]), "latest_date": c["latest_day"],
                              "latest_supplier": clean_text(c["latest_supplier"]), "change_pct": c["change_pct"]}
                             for c in s["changes"]],
            "supplier_comparisons": [{"product": _label(c), "cheapest_supplier": clean_text(c["cheapest_supplier"]),
                                      "cheapest_cost": _r(c["cheapest_cents"]), "dearest_supplier": clean_text(c["dearest_supplier"]),
                                      "dearest_cost": _r(c["dearest_cents"])} for c in s["comparisons"]]}
    display = [(c["product"], f"{c['previous_cost']} → {c['latest_cost']} ({_pct(c['change_pct'])})")
               for c in data["cost_changes"]]
    display += [(c["product"], f"{c['cheapest_supplier']} {c['cheapest_cost']} vs {c['dearest_supplier']} {c['dearest_cost']}")
                for c in data["supplier_comparisons"]]
    notes = [s["basis"] + "."]
    if not s["changes"] and not s["comparisons"]:
        notes.append("Not enough confirmed supplier invoices yet to compare prices (at least two purchases of a product are needed).")
    return data, display, notes


def margin_estimate(ctx, period):
    p = ctx.period(period)
    g = m.margin_estimate(ctx.conn, ctx.analysis, p.start, p.end, ctx.codes)
    data = {"period": f"{p.label} ({p.start} to {p.end})",
            "estimated_gross_profit_on_products": _r(g["estimated_gross_profit_cents"]),
            "estimated_margin_pct": g["estimated_margin_pct"], "revenue_coverage_pct": g["revenue_coverage_pct"],
            "selling_prices_include_vat": g["prices_include_vat"],
            "priced_below_last_cost": [{"product": _label(r), "selling_price": _r(r["selling_cents"]),
                                        "last_cost": _r(r["cost_cents"]), "margin_pct": r["margin_pct"]} for r in g["below_cost"][:5]],
            "low_margin_sellers": [{"product": _label(r), "margin_pct": r["margin_pct"], "sold_last_90_days": r["sold_90d"]}
                                   for r in g["low_margin"][:5]]}
    margin_line = "Insufficient sales or purchase cost data to estimate a margin."
    if data["estimated_margin_pct"] is not None and g["revenue_coverage_pct"] is not None:
        margin_line = (f"{data['estimated_gross_profit_on_products']} ({data['estimated_margin_pct']}% margin, "
                       f"covers {g['revenue_coverage_pct']}% of product revenue)")
    display = [("Estimated gross profit on products (estimate)", margin_line)]
    display += [(r["product"], f"Sells {r['selling_price']}, last cost {r['last_cost']}") for r in data["priced_below_last_cost"]]
    return data, display, g["limitations"]


def data_limits(ctx):
    v = m.stock_value(ctx.analysis)
    history = ctx.conn.execute(f"SELECT MIN({m.INVOICE_DAY}) FROM invoices i WHERE i.status='completed'").fetchone()[0]
    data = {"first_sale_recorded": str(history)[:10] if history else None,
            "products_in_stock_without_cost": v["products_missing_cost"],
            "selling_prices_include_vat": m.prices_include_vat(ctx.conn),
            "returns_recorded": False, "expenses_recorded": False, "sale_line_costs_recorded": False}
    display = [("First POS sale recorded", data["first_sale_recorded"] or "none"),
               ("Products in stock without a cost price", str(v["products_missing_cost"]))]
    notes = ["AutoStack does not record expenses, so net profit cannot be calculated.",
             "The cost of each sale is not stored, so gross profit can only be estimated at today's costs.",
             "Returns are not recorded in this version."]
    return data, display, notes


def _limit(value, low=1, high=10):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ToolError("Invalid limit")
    if not low <= value <= high:
        raise ToolError("Invalid limit")
    return value


_PERIOD = {"type": "string", "enum": PERIODS, "description": "today, week (Monday to today), month (1st to today), "
                                                             "last_month, last_30 or last_90 days"}
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 10, "description": "How many items, 1 to 10"}

TOOLS = {
    "sales_summary": (sales_summary, "Sales total, invoices, average sale, product vs service revenue and credit "
                      "sales for a period, compared with the equivalent previous period.", {"period": _PERIOD}),
    "top_sellers": (top_sellers, "Best sellers for a period, grouped by product, tyre brand, tyre size or service.",
                    {"by": {"type": "string", "enum": GROUPINGS}, "period": _PERIOD, "limit": _LIMIT}),
    "stock_alerts": (stock_alerts, "Physical products out of stock, below or at reorder level, or about to run out.",
                     {"limit": _LIMIT}),
    "purchase_suggestions": (purchase_suggestions, "What to order, how urgently and how many, from sales speed, stock "
                             "and supplier lead time, with estimated cost.", {"limit": _LIMIT}),
    "slow_stock": (slow_stock, "Stock on hand with no sale in 90 days and the money tied up in it.", {"limit": _LIMIT}),
    "stock_value": (stock_value, "Money tied up in stock at last purchase cost, and at selling price.", {}),
    "debtor_summary": (debtor_summary, "Money owed by debtors: total, age buckets, largest balances (anonymised), "
                       "collections and new credit this month.", {}),
    "cash_flow": (cash_flow, "Money received (cash, card, EFT, debtor payments) against credit given for a period.",
                  {"period": _PERIOD}),
    "supplier_prices": (supplier_prices, "Supplier cost changes and supplier comparisons from confirmed supplier "
                        "invoices.", {}),
    "margin_estimate": (margin_estimate, "ESTIMATED gross profit and margins at today's last purchase cost, and "
                        "products priced below cost.", {"period": _PERIOD}),
    "data_limits": (data_limits, "What data AutoStack does not have (expenses, sale costs, returns, VAT basis).", {}),
}


# A broad question needs the whole business, not three parts of it. The planner asks for one "business_review" and
# the server runs this fixed set. The tools are local calculations, so breadth adds no AI call.
REVIEW = "business_review"
REVIEW_TOOLS = [("sales_summary", {"period": None}), ("cash_flow", {"period": None}),
                ("top_sellers", {"by": "product", "period": None, "limit": 3}),
                ("top_sellers", {"by": "service", "period": None, "limit": 3}),
                ("stock_alerts", {"limit": 4}), ("purchase_suggestions", {"limit": 4}), ("slow_stock", {"limit": 4}),
                ("debtor_summary", {}), ("margin_estimate", {"period": None})]
_FUTURE = re.compile(r"\b(?:next|coming|upcoming)\s+(?:[\w-]+\s+){0,2}(?:days?|weeks?|months?)\b|\bnext week\b|\btomorrow\b|"
                     r"\b[\w]+[- ]days?\s+(?:\w+\s+){0,2}plan\b|\baction plan\b", re.I)
_PAST = re.compile(r"\b(?:this|last|past|previous)\s+(?:week|month|\w+\s+days)\b|\btoday\b|\byesterday\b|\bso far\b", re.I)


def plan_periods(question, plan):
    """"The next seven days" is when the owner will act, not the period to analyse. For a question that only looks
    ahead, history comes from the last 30 days instead of a week or month that may have just started."""
    if not _FUTURE.search(question) or _PAST.search(question):
        return plan
    return [(name, {**args, "period": "last_30"} if args.get("period") in ("today", "week", "month") else args)
            for name, args in plan]


def expand_review(plan):
    """Replace a business_review call with its fixed tools; other calls add only what the review does not cover."""
    period = next((args.get("period") for name, args in plan if name == REVIEW), None)
    if period not in PERIODS:
        return [(name, args) for name, args in plan if name != REVIEW]
    covered = {name for name, _ in REVIEW_TOOLS}
    return ([(name, {k: (period if k == "period" else v) for k, v in args.items()}) for name, args in REVIEW_TOOLS]
            + [(name, args) for name, args in plan if name != REVIEW and name not in covered][:1])


def openai_tool_definitions():
    defs = [{"type": "function", "name": REVIEW, "strict": True,
             "description": "Everything needed for broad advice: sales, money received, best products and services, "
                            "stock alerts, what to order, slow stock, debtors and estimated margins.",
             "parameters": {"type": "object", "properties": {"period": _PERIOD}, "required": ["period"],
                            "additionalProperties": False}}]
    for name, (_fn, description, props) in TOOLS.items():
        defs.append({"type": "function", "name": name, "description": description, "strict": True,
                     "parameters": {"type": "object", "properties": props, "required": list(props),
                                    "additionalProperties": False}})
    return defs


def run_tool(ctx, name, args, ref):
    if name not in TOOLS:
        raise ToolError("Unknown tool")
    fn, _description, props = TOOLS[name]
    if not isinstance(args, dict) or set(args) != set(props):
        raise ToolError("Invalid arguments")
    clean = {}
    for key, spec in props.items():
        value = args[key]
        if "enum" in spec:
            if value not in spec["enum"]:
                raise ToolError("Invalid argument")
            clean[key] = value
        else:
            clean[key] = _limit(value, spec.get("minimum", 1), spec.get("maximum", 10))
    data, display, notes = fn(ctx, **clean)
    return {"ref": ref, "tool": name, "arguments": clean, "data": data,
            "display": [[str(a), str(b)] for a, b in display], "notes": notes}


# ── deterministic routing (used when the AI is unavailable or over its limit) ──

_ROUTES = [
    (("order", "buy", "purchase", "restock", "replenish"), [("purchase_suggestions", {"limit": 8})]),
    (("not selling", "slow", "dead", "not moving", "tied up", "sitting"), [("slow_stock", {"limit": 8})]),
    (("stock value", "worth", "money in stock", "tied", "inventory value"), [("stock_value", {})]),
    (("owe", "owed", "debtor", "outstanding", "credit", "collect"), [("debtor_summary", {})]),
    (("cash", "cash flow", "received", "money in"), [("cash_flow", {"period": "month"})]),
    (("service", "alignment", "balancing", "fitment", "puncture"),
     [("top_sellers", {"by": "service", "period": "month", "limit": 5})]),
    (("size",), [("top_sellers", {"by": "size", "period": "last_90", "limit": 8})]),
    (("brand",), [("top_sellers", {"by": "brand", "period": "last_90", "limit": 8})]),
    (("best", "top", "selling", "popular", "fast"), [("top_sellers", {"by": "product", "period": "last_30", "limit": 8})]),
    (("supplier", "cost price", "increase"), [("supplier_prices", {})]),
    (("margin", "profit", "below cost"), [("margin_estimate", {"period": "month"})]),
    (("out of stock", "low stock", "reorder", "running out", "shortage"), [("stock_alerts", {"limit": 8})]),
    (("sales", "turnover", "revenue", "month", "week", "today", "compare", "last month"),
     [("sales_summary", {"period": "month"})]),
]


def route(question):
    """Pick tools for a question without AI, by keywords. Falls back to the sales summary."""
    q = " " + str(question or "").lower() + " "
    chosen = []
    for words, tools in _ROUTES:
        if any(w in q for w in words):
            for t in tools:
                if t not in chosen:
                    chosen.append(t)
        if len(chosen) >= 2:
            break
    if "last month" in q:
        chosen = [(n, {**a, "period": "last_month"} if "period" in a else a) for n, a in chosen]
    elif "today" in q:
        chosen = [(n, {**a, "period": "today"} if "period" in a else a) for n, a in chosen]
    elif "week" in q:
        chosen = [(n, {**a, "period": "week"} if "period" in a else a) for n, a in chosen]
    return plan_periods(q, chosen or [("sales_summary", {"period": "month"})])
