"""What may leave AutoStack in an AI request.

Allowed: totals, counts, age buckets, product codes, product names, sizes, brands, patterns and supplier names,
and the shop's own figures. Never: customer or debtor names, phone numbers, emails, vehicle registrations,
notes, usernames, passwords, tokens or keys.

Defence in depth:
- the tools build their results from aggregates and product data only (debtors become "Debtor 1", "Debtor 2");
- every text value is cleaned: control characters removed, length capped, angle brackets and backticks dropped;
- before sending, the whole request is scanned for any customer or debtor name, phone and email held in the
  shop's database, and for anything shaped like an email address or phone number; matches are replaced.
"""
import re
import unicodedata

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+27|0027|0)\s?\d{2}[\s-]?\d{3}[\s-]?\d{4}(?!\d)")
SECRET = re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}\b|\bya29\.[A-Za-z0-9_.-]+")
REMOVED = "[removed]"


def clean_text(value, max_len=80):
    """Untrusted shop text (product names, supplier names) made safe to place inside AI input data."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = re.sub(r"[<>`{}\[\]\\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def sensitive_terms(conn):
    """Names, phones and emails of customers and debtors in this shop (lower case, 4+ characters)."""
    terms = set()
    for table in ("customers", "debtors"):
        try:
            rows = conn.execute(f"SELECT name, phone, email FROM {table}").fetchall()
        except Exception:
            continue
        for row in rows:
            for value in row:
                value = str(value or "").strip().lower()
                if len(value) >= 4:
                    terms.add(value)
    for row in conn.execute("SELECT vehicle_registration FROM customers").fetchall():
        value = str(row[0] or "").strip().lower()
        if len(value) >= 4:
            terms.add(value)
    return terms


def scrub(text, terms=()):
    """Remove emails, phone numbers, key-like strings and any known customer/debtor term."""
    text = EMAIL.sub(REMOVED, text)
    text = PHONE.sub(REMOVED, text)
    text = SECRET.sub(REMOVED, text)
    lowered = text.lower()
    for term in sorted(terms, key=len, reverse=True):
        if term in lowered:
            text = re.sub(re.escape(term), REMOVED, text, flags=re.IGNORECASE)
            lowered = text.lower()
    return text


def contains_sensitive(text, terms=()):
    lowered = text.lower()
    return bool(EMAIL.search(text) or PHONE.search(text) or SECRET.search(text)
                or any(term in lowered for term in terms))
