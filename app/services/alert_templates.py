"""Editable wording for the six business alerts.

Each alert has a template the owner can change in Settings. The figures are filled in by AutoStack through
placeholders. Required placeholders (the list, and the total for money alerts) cannot be left out: Settings refuses a
template without them, and if a saved template is ever missing one, the missing figures are added at the end so an
alert never goes out without them. Only the placeholders listed here are replaced; any other text is left as typed.
"""
import re

from app.tenant_db import get_setting

PLACEHOLDERS = {
    "{business}": "your business name",
    "{date}": "today's date",
    "{count}": "how many items, debtors or sales",
    "{list}": "the list of items, debtors or payment methods",
    "{total}": "the money total",
}

TEMPLATES = {
    "low_stock": {
        "label": "Low stock alert",
        "default": "LOW STOCK:\n{list}",
        "required": ("{list}",),
    },
    "out_of_stock": {
        "label": "Out of stock alert",
        "default": "OUT OF STOCK:\n{list}",
        "required": ("{list}",),
    },
    "debtors": {
        "label": "Outstanding debtors report",
        "default": "OUTSTANDING DEBTORS:\n  {count} debtor(s) owe {total}\n{list}",
        "required": ("{list}", "{total}"),
    },
    "overdue": {
        "label": "Overdue payments alert",
        "default": "OVERDUE PAYMENTS:\n  {count} overdue payment(s) totalling {total}\n{list}",
        "required": ("{list}", "{total}"),
    },
    "purchase_order": {
        "label": "Suggested purchase order",
        "default": "SUGGESTED PURCHASE ORDER:\n{list}\n  Estimated total: {total}",
        "required": ("{list}", "{total}"),
    },
    "daily_sales": {
        "label": "Daily sales summary",
        "default": "DAILY SALES SUMMARY:\n  Date: {date}\n  Completed sales: {count}\n  Total: {total}\n{list}",
        "required": ("{count}", "{total}", "{list}"),
    },
}
ORDER = tuple(TEMPLATES)
MAX_LENGTH = 1000
LEGACY_LOW_STOCK_KEY = "notification_message"   # the old "Low Stock Alert Message" box, kept as saved
FILLED_LATER = {"{list}": "", "{total}": "Total: {total}", "{count}": "Count: {count}"}


def setting_key(kind):
    return f"alert_template_{kind}"


def _legacy_low_stock(tid):
    text = (get_setting(tid, LEGACY_LOW_STOCK_KEY, "") or "").strip()
    return text.replace("{product_list}", "{list}") if text else ""


def saved(tid, kind):
    """The shop's wording for this alert: its own template, the old low-stock message, or the default."""
    text = (get_setting(tid, setting_key(kind), "") or "").strip()
    if not text and kind == "low_stock":
        text = _legacy_low_stock(tid)
    return text or TEMPLATES[kind]["default"]


def is_custom(tid, kind):
    return saved(tid, kind) != TEMPLATES[kind]["default"]


def validate(kind, text):
    """The cleaned template, or ValueError with a plain reason. A blank template means 'use the default'."""
    info = TEMPLATES[kind]
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    text = text.replace("{product_list}", "{list}")
    if len(text) > MAX_LENGTH:
        raise ValueError(f"The {info['label'].lower()} message is too long (most {MAX_LENGTH} characters).")
    missing = [p for p in info["required"] if p not in text]
    if missing:
        raise ValueError(f"The {info['label'].lower()} message must include {' and '.join(missing)} so the figures "
                         "are not left out.")
    return text


def render(tid, kind, values):
    """Fill the shop's template. values: business, date, count, list (lines), total."""
    text = saved(tid, kind)
    for placeholder in TEMPLATES[kind]["required"]:
        if placeholder not in text:                    # never send an alert without its figures
            text += "\n" + (FILLED_LATER[placeholder] or placeholder)
    filled = {"{business}": values.get("business", ""), "{date}": values.get("date", ""),
              "{count}": str(values.get("count", "")), "{list}": "\n".join(values.get("list") or []),
              "{total}": values.get("total", "")}
    # One pass, so a product or debtor name that happens to contain "{total}" is never replaced.
    return re.sub(r"\{(business|date|count|list|total)\}", lambda m: filled[m.group(0)], text).rstrip()
