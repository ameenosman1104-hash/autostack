"""Which products hold physical stock.

Services (wheel alignment, balancing, fitting) are sold through the services catalogue, but some shops also
filed them as products. Those rows always show 0 stock, so stock analysis must leave them out.

Two rules, both read-only:
- a product filed under a service category is not stock. These are the same categories the automatic stock
  alerts already leave out (shop_alerts.SERVICE_CATEGORIES); a test keeps the two lists equal;
- the owner can mark further products as non-stock in AutoStack AI settings. Those codes are stored in the
  existing settings table under NON_STOCK_SETTING, as a JSON list of product codes.
"""
import json

SERVICE_CATEGORIES = frozenset({"service", "services"})
NON_STOCK_SETTING = "ai_non_stock_codes"
MAX_NON_STOCK_CODES = 500


def parse_non_stock_codes(raw):
    """The stored JSON list of codes, normalised to lower case. Bad or missing values mean no codes."""
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(values, list):
        return frozenset()
    return frozenset(str(v).strip().lower() for v in values[:MAX_NON_STOCK_CODES] if str(v).strip())


def non_stock_codes(conn):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (NON_STOCK_SETTING,)).fetchone()
    return parse_non_stock_codes(row[0] if row else "")


def is_physical(product, codes=frozenset()):
    """True when the product holds stock: not filed under a service category and not marked non-stock."""
    category = str(product.get("category") or "").strip().lower()
    if category in SERVICE_CATEGORIES:
        return False
    code = product.get("product_code") or product.get("code") or ""
    return str(code).strip().lower() not in codes
