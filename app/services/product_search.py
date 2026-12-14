"""POS product search over name, code, category, brand, tyre size, pattern and imported tyre metadata.

Every word of the query must match the product (AND). A tyre size in the query (``205/55R16``, ``2055516``,
``205 55 16``, ``205/55/16`` or the partial ``205/55``) is compared field by field with the product's parsed size,
so ``205/55`` never matches a ``215/55`` and the compact form never matches arbitrary digits in a name. Results are
ranked so exact code/barcode and exact size matches come first.

The query runs against the signed-in shop's own database only, with parameterised SQL and deleted products
excluded. Matching happens in Python because tyre sizes are stored in free text in many spellings.
"""
import json
import re

from ..tenant_db import get_conn

MAX_QUERY = 100
MAX_RESULTS = 50

# Keys in a product's imported extra_data that hold searchable product metadata (lower-case, spaces as "_").
_META_KEYS = {
    "barcode": "barcode", "ean": "barcode", "upc": "barcode", "sku": "sku",
    "model": "pattern", "pattern": "pattern", "pattern_model": "pattern", "tread": "pattern",
    "brand": "brand", "make": "brand", "manufacturer": "brand",
    "width": "width", "section_width": "width", "tyre_width": "width",
    "profile": "profile", "aspect": "profile", "aspect_ratio": "profile", "tyre_profile": "profile",
    "rim": "rim", "rim_size": "rim", "rim_diameter": "rim", "diameter": "rim", "wheel_diameter": "rim",
    "tyre_size": "size", "tire_size": "size", "size": "size",
}

# Query sizes: full (with or without separators) and width/profile only. Rim may carry a construction letter (R/ZR).
_QUERY_FULL = re.compile(r"(?<![\d.])(\d{3})\s*[/\s-]?\s*(\d{2})\s*(?:[/\s-]\s*|z?r\s*)(\d{2})(?![\d.])")
_QUERY_COMPACT = re.compile(r"(?<![\d.])(\d{3})(\d{2})(\d{2})(?![\d.])")
_QUERY_PARTIAL = re.compile(r"(?<![\d.])(\d{3})\s*/\s*(\d{2})(?![\d.])")
# Product sizes in text. "205/55R16", "205/55 R16", "205/55/16", "205/55-16" (rim optional after a "/"),
# "205 55 16" / "205-55-R16", and compact "2055516" (also inside codes such as "MIC2055516PRI4").
_PRODUCT_SIZE = re.compile(r"(?<![\d.])(\d{3})\s*/\s*(\d{2})(?:\s*(?:[/\s-]\s*|z?r\s*|-?r?f?\s*r\s*)(\d{2}))?(?![\d])", re.I)
_PRODUCT_SPACED = re.compile(r"(?<![\d.])(\d{3})[\s-]+(\d{2})[\s-]+(?:z?r\s*)?(\d{2})(?![\d.])", re.I)
_PRODUCT_COMPACT = re.compile(r"(?<![\d.])(\d{3})(\d{2})(\d{2})(?![\d.])")
_NUMERIC = re.compile(r"^[\d\s.,]+$")


def _plausible(width, profile="", rim=""):
    """Only real passenger/4x4/light-truck tyre dimensions count as sizes, so stray numbers are not read as one."""
    if not (125 <= int(width) <= 355 and int(width) % 5 == 0):
        return False
    if profile and not (25 <= int(profile) <= 95 and int(profile) % 5 == 0):
        return False
    return not rim or 10 <= int(rim) <= 24


def _size_in(text, compact=True):
    for pattern in ((_PRODUCT_SIZE, _PRODUCT_SPACED, _PRODUCT_COMPACT) if compact else (_PRODUCT_SIZE, _PRODUCT_SPACED)):
        for found in pattern.finditer(text):
            width, profile, rim = found.group(1), found.group(2), found.group(3) or ""
            if _plausible(width, profile, rim):
                return width, profile, rim
    return None


def _clean(value):
    return str(value or "").strip()


def _metadata(extra_data):
    """Values from imported columns, by kind. Columns of no known kind are collected under "other" (text only:
    plain numbers such as prices or quantities are left out so "205" never matches a price of 2050)."""
    try:
        extra = json.loads(extra_data or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(extra, dict):
        return {}
    found = {}
    for key, value in extra.items():
        if isinstance(value, (dict, list)):
            continue
        text = _clean(value)
        if not text:
            continue
        kind = _META_KEYS.get(re.sub(r"[\s/-]+", "_", str(key).strip().lower()))
        if kind:
            found.setdefault(kind, []).append(text[:120])
        elif not _NUMERIC.match(text) and len(found.get("other", [])) < 40:
            found.setdefault("other", []).append(text[:120])
    return found


def _digits(value):
    match = re.match(r"\s*(\d+)(?:\.0+)?\s*$", _clean(value))
    return match.group(1) if match else ""


def product_size(tyre_size, name, meta, code="", other_text=()):
    """(width, profile, rim) for a product: tyre_size, imported size or width/profile/rim, then name, code and
    other imported text. Every candidate must be a plausible tyre size."""
    for text in [tyre_size, *meta.get("size", [])]:
        found = _size_in(_clean(text))
        if found:
            return found
    width = next((d for d in map(_digits, meta.get("width", [])) if len(d) == 3 and _plausible(d)), "")
    if width:
        profile = next((d for d in map(_digits, meta.get("profile", [])) if len(d) == 2), "")
        rim = next((d for d in map(_digits, meta.get("rim", [])) if len(d) == 2), "")
        return width, profile, rim
    for text in (name, code, *other_text):
        found = _size_in(_clean(text))
        if found:
            return found
    return ("", "", "")


def parse_query(query):
    """Split a query into a size constraint (width, profile, rim) and the remaining lower-case words."""
    text = _clean(query)[:MAX_QUERY].lower()
    size = None
    for pattern in (_QUERY_FULL, _QUERY_COMPACT, _QUERY_PARTIAL):
        found = next((m for m in pattern.finditer(text) if _plausible(*m.groups())), None)
        if found:
            groups = found.groups()
            size = (groups[0], groups[1], groups[2] if len(groups) > 2 else "")
            text = text[:found.start()] + " " + text[found.end():]
            break
    words = [w for w in re.split(r"[\s,;]+", text) if w]
    return size, words


def _score(product, size, words, query_lc, psize, fields):
    """None when the product doesn't match; otherwise a rank (higher first)."""
    exact_id = query_lc in fields["code"] or query_lc in fields["barcode"] or query_lc in fields["sku"]
    if exact_id:  # an exact code, barcode or SKU always matches, even one that looks like a compact tyre size
        return 2000 + (5 if (product["current_stock"] or 0) > 0 else 0)
    score = 0
    if size:
        width, profile, rim = size
        if psize[0] != width or (profile and psize[1] != profile) or (rim and psize[2] != rim):
            return None
        score += 300 if rim else 200
    for word in words:
        hit = 0
        for name, values in fields.items():
            for value in values:
                if word == value:
                    hit = max(hit, 60 if name in ("code", "barcode", "sku", "brand", "pattern") else 40)
                elif value.startswith(word):
                    hit = max(hit, 25)
                elif word in value:
                    hit = max(hit, 10)
        if word.isdigit() and len(word) in (2, 3) and word in psize:
            hit = max(hit, 30)  # "205" or "16" on its own: width, profile or rim ranks above a code fragment
        if not hit:
            return None
        score += hit
    if fields["name"] and fields["name"][0].startswith(query_lc):
        score += 50
    if (product["current_stock"] or 0) > 0:
        score += 5
    return score


_HAYSTACK = ("(COALESCE(name,'')||' '||COALESCE(code,'')||' '||COALESCE(category,'')||' '||COALESCE(brand,'')"
             "||' '||COALESCE(supplier,'')"
             "||' '||COALESCE(tyre_size,'')||' '||COALESCE(pattern,'')||' '||COALESCE(extra_data,''))")
_PREFILTER_TERMS = 8


def _prefilter(size, words):
    """A parameterised SQL condition that keeps every row the Python matcher could accept (a superset).

    Each word, and the size's width, must appear somewhere in the row's text. Words that JSON would escape in
    extra_data (quotes, backslashes, non-ASCII) are left to the Python matcher so the prefilter never hides a match.
    """
    terms = ([size[0]] if size else []) + [w for w in words if w.isascii() and '"' not in w and "\\" not in w]
    clauses, params = [], []
    for term in terms[:_PREFILTER_TERMS]:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        clauses.append(f" AND {_HAYSTACK} LIKE ? ESCAPE '\\'")
        params.append(f"%{escaped}%")
    return "".join(clauses), params


def details(product):
    """Brand, tyre size and pattern for display, from the product's columns or its imported columns, as search shows them."""
    meta = _metadata(product.get("extra_data"))
    psize = product_size(product.get("tyre_size"), product.get("name"), meta, product.get("code"), meta.get("other", ()))
    return {
        "brand": _clean(product.get("brand")) or next(iter(meta.get("brand", [])), ""),
        "tyre_size": _clean(product.get("tyre_size")) or (
            f"{psize[0]}/{psize[1]}R{psize[2]}" if psize[0] and psize[1] and psize[2] else ""),
        "pattern": _clean(product.get("pattern")) or next(iter(meta.get("pattern", [])), ""),
    }


def search_products(tid, query, limit=MAX_RESULTS):
    """Ranked, non-deleted products of shop ``tid`` that match ``query``; [] for a blank query."""
    query_lc = _clean(query)[:MAX_QUERY].lower()
    if not query_lc:
        return []
    size, words = parse_query(query_lc)
    if not size and not words:
        return []
    where, params = _prefilter(size, words)
    conn = get_conn(tid)
    try:
        rows = conn.execute(
            """SELECT id, code, name, category, supplier, brand, tyre_size, pattern, condition, current_stock,
                      selling_price, extra_data
               FROM products WHERE (deleted=0 OR deleted IS NULL)""" + where,
            params,
        ).fetchall()
    finally:
        conn.close()
    ranked = []
    for row in rows:
        product = dict(row)
        meta = _metadata(product.pop("extra_data"))
        fields = {
            "code": [_clean(product["code"]).lower()],
            "name": [_clean(product["name"]).lower()],
            "category": [_clean(product["category"]).lower()],
            "supplier": [_clean(product.pop("supplier")).lower()],
            "brand": [v.lower() for v in [_clean(product["brand"]), *meta.get("brand", [])] if v],
            "pattern": [v.lower() for v in [_clean(product["pattern"]), *meta.get("pattern", [])] if v],
            "tyre_size": [v.lower() for v in [_clean(product["tyre_size"]), *meta.get("size", [])] if v],
            "barcode": [v.lower() for v in meta.get("barcode", [])],
            "sku": [v.lower() for v in meta.get("sku", [])],
            "other": [v.lower() for v in meta.get("other", [])],
        }
        psize = product_size(product["tyre_size"], product["name"], meta, product["code"], meta.get("other", ()))
        score = _score(product, size, words, query_lc, psize, fields)
        if score is None:
            continue
        product["pattern"] = _clean(product["pattern"]) or next(iter(meta.get("pattern", [])), "")
        product["brand"] = _clean(product["brand"]) or next(iter(meta.get("brand", [])), "")
        product["tyre_size"] = _clean(product["tyre_size"]) or (
            f"{psize[0]}/{psize[1]}R{psize[2]}" if psize[0] and psize[1] and psize[2] else "")
        ranked.append((-score, _clean(product["name"]).lower(), product["id"], product))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked[:limit]]
