"""Compact stock summary for the Inventory page. Deterministic: no AI call, ever.

The earlier version sent stock data to OpenAI on every Inventory page load, but its call used Chat Completions
arguments on the Responses API (messages=, response_format=, max_tokens=), so it always failed before any
request and showed fallback text such as "0 units below reorder level". The Inventory page now shows the
calculated summary directly; AI explanations live on the AutoStack AI page, on request only.

AIInsights.DEFAULT_MODEL is kept because the supplier invoice scanner uses it as its last-resort model name.
Changing AutoStack AI's own model (AUTOSTACK_AI_MODEL) does not affect the scanner.
"""
from typing import Any, Dict


class AIInsights:
    # Read by supplier_invoice_extraction as its fallback model. Do not change without checking the scanner.
    DEFAULT_MODEL = "gpt-5.4-nano"


def stock_summary(analysis: Dict[str, Any], limit: int = 3) -> Dict[str, Any]:
    """Counts by stock state and the most urgent physical products, with specific calculated reasons."""
    summary = analysis.get("summary", {})
    urgent = [i for i in analysis.get("attention_items", [])
              if i["stock_state"] != "ok" or "STOCK_COVER_LOW" in i["flags"]]
    order = {"high": 0, "medium": 1, "low": 2}
    urgent.sort(key=lambda i: (order[i["severity"]], -i["units_sold_30d"]))
    return {
        "out_of_stock": summary.get("out_of_stock_count", 0),
        "below_reorder": summary.get("below_reorder_count", 0),
        "at_reorder": summary.get("at_reorder_count", 0),
        "high_priority": summary.get("high_priority_count", 0),
        "excluded_non_stock": summary.get("excluded_non_stock", 0),
        "total_products": summary.get("total_products", 0),
        "items": [{"product_id": i["product_id"], "name": i["product_name"], "code": i["product_code"],
                   "brand": i["brand"], "size": i["tyre_size"], "pattern": i["pattern"],
                   "stock": i["current_stock"], "reorder_level": i["reorder_level"], "state": i["stock_state"],
                   "severity": i["severity"], "reason": i["reason"]} for i in urgent[:limit]],
    }
