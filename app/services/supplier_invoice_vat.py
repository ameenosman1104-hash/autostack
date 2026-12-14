"""Supplier invoice VAT: detection from the existing extraction, calculation and consistency checks.

Nothing here calls the AI provider. Detection works only from figures already read from the invoice, and every
value it fills in is labelled with where it came from so the review screen can show it:

  invoice     read from the printed invoice by the existing scan
  detected    worked out from printed figures (for example 870.00 VAT on 5,800.00 is 15%)
  calculated  computed from a rate (missing line VAT, or VAT on a discount)
  default     the invoice's default VAT % applied to a line
  manual      entered or overridden by the user

Detected and calculated values are never trusted on their own: confirmation still requires every line, the
invoice subtotal, VAT and total to reconcile with the printed figures.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
HUNDRED = Decimal(100)
TOLERANCE = Decimal("0.02")
TREATMENTS = {"standard": "Standard", "zero_rated": "Zero-rated", "exempt": "Exempt"}


def number(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def vat_from_rate(line_total, rate, inclusive):
    """VAT on a line. VAT-inclusive totals already contain the VAT, so it is extracted, never added again."""
    line_total, rate = number(line_total), number(rate)
    if line_total is None or rate is None:
        return None
    if inclusive:
        return (line_total * rate / (HUNDRED + rate)).quantize(CENT, ROUND_HALF_UP)
    return (line_total * rate / HUNDRED).quantize(CENT, ROUND_HALF_UP)


def rate_from_amounts(line_total, vat, inclusive):
    line_total, vat = number(line_total), number(vat)
    if line_total is None or vat is None:
        return None
    net = line_total - vat if inclusive else line_total
    if net <= 0 or vat < 0:
        return None
    return (vat * HUNDRED / net).quantize(CENT, ROUND_HALF_UP)


def line_tolerance(quantity):
    """Suppliers often round VAT per unit; allow half a cent per unit, never less than two cents."""
    quantity = number(quantity)
    return max(TOLERANCE, (quantity or 0) * Decimal("0.005"))


def _near(a, b, tolerance=TOLERANCE):
    return a is not None and b is not None and abs(a - b) <= tolerance


def _store(value):
    return None if value is None else str(value)


def detect(draft, source):
    """Fill VAT details on a draft built from a fresh extraction. Saved drafts are never passed here."""
    items = draft["items"]
    source_items = source.get("items") or []
    subtotal, vat, total = number(draft.get("subtotal")), number(draft.get("vat")), number(draft.get("invoice_total"))

    # Supplier does not charge VAT: stated by the invoice, or every printed VAT figure is zero.
    charges = source.get("supplier_charges_vat")
    stated = charges is False
    if charges is None and vat == 0 and items and all(number(i.get("vat")) in (None, Decimal(0)) for i in items):
        charges = False
    draft["supplier_charges_vat"] = charges

    # Whether line totals include VAT: from the scan, else from which printed total the lines add up to.
    if charges is False:
        draft["line_totals_include_vat"] = False
        draft["line_totals_include_vat_source"] = "invoice" if stated else "detected"
    elif draft.get("line_totals_include_vat") is not None:
        draft["line_totals_include_vat_source"] = "invoice"
    else:
        # Only both printed totals can tell the bases apart; one total alone (or no VAT figure) is left for the user.
        totals = [number(i.get("line_total")) for i in items]
        if items and None not in totals and subtotal is not None and total is not None:
            lines_sum = sum(totals, Decimal(0))
            to_subtotal, to_total = _near(lines_sum, subtotal), _near(lines_sum, total)
            if to_subtotal != to_total:
                draft["line_totals_include_vat"] = to_total
                draft["line_totals_include_vat_source"] = "detected"
    inclusive = draft.get("line_totals_include_vat")

    # Line rates: printed, else worked out from the printed line VAT.
    for index, item in enumerate(items):
        printed = source_items[index] if index < len(source_items) else {}
        item["vat_treatment"] = printed.get("vat_treatment") if printed.get("vat_treatment") in TREATMENTS else None
        if charges is False:
            item["vat_rate"], item["vat_rate_source"] = "0", "detected"
        elif number(printed.get("vat_rate")) is not None:
            item["vat_rate"], item["vat_rate_source"] = _store(number(printed.get("vat_rate"))), "invoice"
        elif inclusive is not None and (rate := rate_from_amounts(item.get("line_total"), item.get("vat"), inclusive)) is not None:
            item["vat_rate"], item["vat_rate_source"] = _store(rate), "detected"
        else:
            item["vat_rate"], item["vat_rate_source"] = None, None
        if item["vat_treatment"] in ("zero_rated", "exempt"):
            item["vat_rate"], item["vat_rate_source"] = "0", item["vat_rate_source"] or "invoice"
        item["vat_source"] = "invoice" if number(item.get("vat")) is not None else None

    # Default rate: printed on the invoice; else the one rate every taxed line shares; else, when no line shows its
    # VAT, the invoice VAT over the subtotal if that is a whole (or half) percentage. Otherwise left for the user.
    default, default_source = None, None
    if charges is False:
        default, default_source = Decimal(0), "detected"
    elif number(source.get("vat_rate")) is not None:
        default, default_source = number(source.get("vat_rate")), "invoice"
    else:
        taxed = {number(i["vat_rate"]) for i in items if number(i.get("vat_rate")) not in (None, Decimal(0))}
        if len(taxed) == 1:
            default, default_source = taxed.pop(), "detected"
        elif not taxed and subtotal and vat is not None and vat > 0:
            overall = vat * HUNDRED / subtotal
            if abs(overall * 2 - (overall * 2).to_integral_value()) <= Decimal("0.02"):
                default, default_source = (overall * 2).to_integral_value() / 2, "detected"
    draft["default_vat_rate"] = _store(default.quantize(CENT) if default is not None else None)
    draft["default_vat_rate_source"] = default_source

    # Missing line VAT: calculated when the line has a rate (its own or the default) and a known VAT basis.
    for item in items:
        if number(item.get("vat")) is not None or inclusive is None:
            continue
        rate, rate_source = number(item.get("vat_rate")), item.get("vat_rate_source")
        if rate is None and default is not None:
            rate, rate_source = default, "default"
        calculated = vat_from_rate(item.get("line_total"), rate, inclusive)
        if calculated is not None:
            item.update(vat=_store(calculated), vat_source="calculated", vat_rate=_store(rate.quantize(CENT)),
                        vat_rate_source=rate_source)
    for item in items:
        if item.get("vat_treatment") is None and number(item.get("vat_rate")) not in (None, Decimal(0)):
            item["vat_treatment"] = "standard"
    return draft


def line_vat_problem(item, inclusive):
    """A line's VAT must match its VAT % unless the user deliberately overrode the amount."""
    rate, vat = number(item.get("vat_rate")), number(item.get("vat"))
    treatment = item.get("vat_treatment")
    if treatment in ("zero_rated", "exempt") and ((vat or 0) != 0 or (rate or 0) != 0):
        return f"{TREATMENTS[treatment]} items have no VAT; set the VAT % and VAT amount to 0"
    if rate is None and vat is not None and item.get("vat_source") == "calculated":
        return "this VAT was calculated from a VAT % that is no longer set. Enter the VAT % or the VAT amount"
    if rate is None or vat is None or inclusive is None or item.get("vat_source") == "manual":
        return None
    expected = vat_from_rate(item.get("line_total"), rate, inclusive)
    if expected is not None and abs(expected - vat) > line_tolerance(item.get("quantity")):
        return (f"VAT {vat:,.2f} does not match {rate.normalize():f}% of the line total ({expected:,.2f}). "
                "Correct the VAT %, or enter the VAT amount as an override")
    return None


def _odd_rate(rate):
    """Real VAT rates are whole or half percentages; anything else suggests a misread amount."""
    return rate is not None and abs(rate * 2 - (rate * 2).to_integral_value()) > Decimal("0.02")


def calculated_vat_established(draft):
    """True when every calculated line VAT follows from figures printed on the invoice itself (mirrored in the
    review screen): a printed VAT % for the line, a printed price basis, and line VAT less any VAT on the discount
    equal to the printed invoice VAT."""
    items, vat = draft["items"], number(draft.get("vat"))
    if draft.get("line_totals_include_vat_source") != "invoice" or vat is None:
        return False
    printed_default = draft.get("default_vat_rate_source") == "invoice"
    for item in items:
        if item.get("vat_source") == "calculated" and not (
                item.get("vat_rate_source") == "invoice" or (item.get("vat_rate_source") == "default" and printed_default)):
            return False
    line_vat = [number(item.get("vat")) for item in items]
    if None in line_vat:
        return False
    return _near(sum(line_vat, Decimal(0)) - (number(draft.get("discount_vat")) or Decimal(0)), vat)


def needs_vat_confirmation(draft):
    """Reasons the VAT treatment was not read directly from the invoice and must be confirmed by the user.

    Values the user entered themselves (source "manual") are their own decision and need no further confirmation.
    The same rules run in the review screen; the server's answer is the one that blocks confirmation."""
    reasons = []
    if draft.get("line_totals_include_vat_source") == "detected":
        if draft.get("supplier_charges_vat") is False:
            reasons.append("The invoice does not say that no VAT is charged; this was worked out from its totals.")
        else:
            reasons.append("Prices were worked out as " + ("including" if draft.get("line_totals_include_vat") else "excluding") +
                           " VAT from the invoice totals.")
    # With no VAT charged, zero line VAT follows from that decision, which is itself either stated or flagged above.
    # Calculated line VAT is also fully established when the invoice prints the VAT %, the price basis and the
    # invoice VAT, and the calculated amounts add up to that printed VAT.
    calculated = [] if draft.get("supplier_charges_vat") is False or calculated_vat_established(draft) else \
        [str(i + 1) for i, item in enumerate(draft["items"]) if item.get("vat_source") == "calculated"]
    if calculated:
        reasons.append(("Line " if len(calculated) == 1 else "Lines ") + ", ".join(calculated) +
                       ": VAT was not printed and was calculated from the VAT %.")
    for index, item in enumerate(draft["items"]):
        rate = number(item.get("vat_rate"))
        if item.get("vat_rate_source") == "detected" and _odd_rate(rate):
            reasons.append(f"Line {index + 1}: the printed VAT works out to {rate.normalize():f}%, which is unusual.")
    return reasons


def scanned_vat(source):
    """VAT the scan read from the invoice itself (the larger of the invoice VAT and the line VAT), or None.

    Used so "No VAT charged" can never hide VAT that is printed on the invoice."""
    printed = [number(source.get("vat"))]
    lines = [number(item.get("vat")) for item in source.get("items") or []]
    printed.append(sum((v for v in lines if v is not None), Decimal(0)) if any(v is not None for v in lines) else None)
    found = [v for v in printed if v is not None]
    return max(found) if found else None


def vat_notices(draft):
    """Review-screen notices; they explain where VAT figures came from and never block saving a draft."""
    notices = []
    inclusive = draft.get("line_totals_include_vat")
    if draft.get("line_totals_include_vat_source") == "detected" and draft.get("supplier_charges_vat") is not False:
        notices.append("Line totals were detected as " + ("including" if inclusive else "excluding") +
                       " VAT from the printed totals. Check this against the invoice.")
    if draft.get("supplier_charges_vat") is False:
        notices.append("No VAT is charged on this invoice.")
    elif draft.get("default_vat_rate") is None and any(number(i.get("vat")) is None for i in draft["items"]):
        notices.append("Enter the invoice's VAT % so missing line VAT can be calculated.")
    for index, item in enumerate(draft["items"]):
        if item.get("vat_source") == "calculated":
            notices.append(f"Line {index + 1}: VAT was calculated at {item.get('vat_rate')}%. Check it against the invoice.")
        problem = line_vat_problem(item, inclusive)
        if problem:
            notices.append(f"Line {index + 1}: {problem}.")
    return notices
