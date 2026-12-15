"""Customer identity rules shared by Job Cards and the customer API.

A phone number identifies a customer. Numbers are compared by their digits, so '082 123 4567' and
'0821234567' are the same customer. Names are not unique: two people can share a name.
"""
import re

PHONE_RE = re.compile(r"^[0-9+()\-\s]{7,50}$")
MIN_PHONE_DIGITS = 7
MAX_NAME = 200


class CustomerError(ValueError):
    """Validation or duplicate error that is safe to show to the user.

    For a duplicate phone number, `existing` holds the customer who already has it, so the screen can offer to select them.
    """

    def __init__(self, message, existing=None):
        super().__init__(message)
        self.existing = existing


def phone_digits(value):
    return re.sub(r"\D", "", str(value or ""))


def phone_key(value):
    """The digits used to compare numbers. A South African +27 number is the same as its 0-prefixed form."""
    digits = phone_digits(value)
    if digits.startswith("27") and len(digits) == 11:
        digits = "0" + digits[2:]
    return digits


def validate_new_customer(name, phone):
    name = str(name or "").strip()
    phone = str(phone or "").strip()
    if not name:
        raise CustomerError("Enter the customer's name")
    if len(name) > MAX_NAME:
        raise CustomerError(f"Customer name is too long (maximum {MAX_NAME} characters)")
    if not PHONE_RE.match(phone) or len(phone_digits(phone)) < MIN_PHONE_DIGITS:
        raise CustomerError("Enter a valid phone number (at least 7 digits)")
    return name, phone


def find_customer_by_phone(conn, phone, exclude_id=None):
    """Return the existing customer with this phone number in this tenant's database, or None."""
    digits = phone_key(phone)
    if len(digits) < MIN_PHONE_DIGITS:
        return None
    for row in conn.execute("SELECT id, name, phone FROM customers WHERE phone <> ''").fetchall():
        if row["id"] != exclude_id and phone_key(row["phone"]) == digits:
            return dict(row)
    return None


def refuse_duplicate_phone(conn, phone, exclude_id=None):
    existing = find_customer_by_phone(conn, phone, exclude_id)
    if existing:
        raise CustomerError("This phone number already belongs to a customer. Select them instead of creating a duplicate.",
                            existing={"id": existing["id"], "name": existing["name"], "phone": existing["phone"]})


# ── One customer service for every section ───────────────────────────────────
# Customers, POS, Quotations, Job Cards and Debtors all create, match and search customers through the functions
# below, against the shop's single customers table.
#
# - A matching phone number is the same customer: creation is refused and the existing customer is offered.
# - A matching email address or name is only a suggestion: creation stops once so the user can pick the existing
#   customer, and goes ahead when the user confirms it is a different person. Nothing is ever merged automatically.
# - Vehicles live in the vehicles table (any number per customer, one owner per registration). A registration that
#   belongs to someone else is never moved; it is reported as a conflict.

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_EMAIL = 200
REG_SPLIT = re.compile(r"[,;/\n]+")
REG_RE = re.compile(r"^[A-Z0-9]{2,12}$")


def normalise_email(value):
    return str(value or "").strip().lower()


def normalise_name(value):
    return " ".join(str(value or "").split()).lower()


def registration_key(value):
    """A registration as stored in vehicles ('ca 123-456' -> 'CA123456'), or None when it is not a registration."""
    reg = re.sub(r"[\s\-]", "", str(value or "")).upper()
    return reg if REG_RE.match(reg) else None


def registrations_in(text):
    """Every valid registration in a free-text field, e.g. 'CA 123 456, CY 98-76'."""
    out = []
    for part in REG_SPLIT.split(str(text or "")):
        reg = registration_key(part)
        if reg and reg not in out:
            out.append(reg)
    return out


def _brief(row, reason=None):
    item = {"id": row["id"], "name": row["name"], "phone": row["phone"] or "", "email": row["email"] or ""}
    if reason:
        item["reason"] = reason
    return item


def matches(conn, phone="", email="", name="", exclude_id=None):
    """{'phone': the customer with this phone number or None, 'similar': customers with the same email or name}."""
    same_phone = find_customer_by_phone(conn, phone, exclude_id) if phone else None
    similar, mail, plain = [], normalise_email(email), normalise_name(name)
    if mail or plain:
        for row in conn.execute("SELECT id, name, phone, email FROM customers").fetchall():
            if row["id"] == exclude_id or (same_phone and row["id"] == same_phone["id"]):
                continue
            if mail and normalise_email(row["email"]) == mail:
                similar.append(_brief(row, "same email"))
            elif plain and normalise_name(row["name"]) == plain:
                similar.append(_brief(row, "same name"))
    if same_phone:
        same_phone = _brief(conn.execute("SELECT id, name, phone, email FROM customers WHERE id=?",
                                         (same_phone["id"],)).fetchone(), "same phone number")
    return {"phone": same_phone, "similar": similar[:10]}


class SimilarCustomers(CustomerError):
    """Customers with the same email or name exist. The user chooses one, or confirms a new customer."""

    def __init__(self, similar):
        names = ", ".join(f"{c['name']} ({c['reason']})" for c in similar[:3])
        super().__init__(f"Similar customers already exist: {names}. Select one, or confirm this is a new customer.")
        self.similar = similar


def validate_details(name, phone="", email="", require_phone=False):
    name = " ".join(str(name or "").split())
    phone, email = str(phone or "").strip(), str(email or "").strip()
    if not name:
        raise CustomerError("Enter the customer's name")
    if len(name) > MAX_NAME:
        raise CustomerError(f"Customer name is too long (maximum {MAX_NAME} characters)")
    if phone or require_phone:
        if not PHONE_RE.match(phone) or len(phone_digits(phone)) < MIN_PHONE_DIGITS:
            raise CustomerError("Enter a valid phone number (at least 7 digits)")
    if email and (len(email) > MAX_EMAIL or not EMAIL_RE.match(email)):
        raise CustomerError("Enter a valid email address")
    return name, phone, email


def add_vehicles(conn, customer_id, registrations):
    """Add registrations to a customer's vehicles. Returns conflicts with other owners; never moves a vehicle."""
    conflicts = []
    for reg in registrations:
        row = conn.execute("""SELECT v.customer_id, c.name FROM vehicles v LEFT JOIN customers c ON c.id = v.customer_id
                              WHERE v.registration=?""", (reg,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO vehicles (customer_id, registration) VALUES (?, ?)", (customer_id, reg))
        elif row["customer_id"] != customer_id:
            conflicts.append({"registration": reg, "owner_id": row["customer_id"], "owner_name": row["name"] or ""})
    return conflicts


def create_customer(tid=None, *, conn=None, name, phone="", email="", notes="", vehicle_registration="",
                    require_phone=False, confirm_similar=False, blank_as_null=False):
    """Create a customer through the shared rules. Returns {'customer': {...}, 'vehicle_conflicts': [...]}.

    Pass conn to create inside the caller's write transaction (it must already hold BEGIN IMMEDIATE); otherwise the
    check and the insert run in their own locked transaction, so two requests at once cannot both create.
    Raises CustomerError (phone number already used, with .existing) or SimilarCustomers (with .similar).
    """
    from app.tenant_db import get_conn
    name, phone, email = validate_details(name, phone, email, require_phone)
    own = conn is None
    if own:
        conn = get_conn(tid)
        conn.execute("BEGIN IMMEDIATE")
    try:
        found = matches(conn, phone, email, name)
        if found["phone"]:
            raise CustomerError("This phone number already belongs to a customer. Select them instead of creating "
                                "a duplicate.", existing=found["phone"])
        if found["similar"] and not confirm_similar:
            raise SimilarCustomers(found["similar"])
        reg_text = str(vehicle_registration or "").strip()[:100]
        blank = (lambda v: v or None) if blank_as_null else (lambda v: v)   # each section keeps its stored form
        cur = conn.execute("""INSERT INTO customers (name, phone, email, vehicle_registration, notes)
                              VALUES (?, ?, ?, ?, ?)""", (name, blank(phone), blank(email), blank(reg_text),
                                                          str(notes or "")[:2000]))
        customer_id = cur.lastrowid
        conflicts = add_vehicles(conn, customer_id, registrations_in(reg_text))
        customer = dict(conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone())
        if own:
            conn.commit()
        return {"customer": customer, "vehicle_conflicts": conflicts}
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()


def error_payload(exc):
    """JSON body for a CustomerError, so every screen can offer the existing or similar customers."""
    body = {"success": False, "error": str(exc)}
    if exc.existing:
        body["existing_customer"] = exc.existing
    if isinstance(exc, SimilarCustomers):
        body["similar_customers"] = exc.similar
    return body


def search(conn, term, limit=20):
    """Customers matching a name, phone number (any spacing, 0 or +27), email or any of their registrations."""
    term = str(term or "").strip()
    if not term:
        return []
    like = f"%{term}%"
    clauses = ["c.name LIKE ?", "c.email LIKE ?", "c.phone LIKE ?", "c.vehicle_registration LIKE ?"]
    params = [like, like, like, like]
    digits = phone_digits(term)
    if len(digits) >= 3:
        stripped = "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(c.phone,' ',''),'-',''),'(',''),')',''),'+','')"
        clauses.append(f"{stripped} LIKE ?")
        params.append(f"%{digits}%")
        if digits.startswith("0") and len(digits) >= 4:
            clauses.append(f"{stripped} LIKE ?")
            params.append(f"%27{digits[1:]}%")
    reg = re.sub(r"[\s\-]", "", term).upper()
    if reg:
        clauses.append("EXISTS (SELECT 1 FROM vehicles v WHERE v.customer_id = c.id AND v.registration LIKE ?)")
        params.append(f"%{reg}%")
    rows = conn.execute(f"SELECT c.* FROM customers c WHERE {' OR '.join(clauses)} ORDER BY c.name LIMIT ?",
                        params + [int(limit)]).fetchall()
    out = [dict(r) for r in rows]
    if out:
        ids = [c["id"] for c in out]
        regs = {}
        for v in conn.execute(f"SELECT customer_id, registration FROM vehicles WHERE customer_id IN "
                              f"({','.join('?' * len(ids))}) ORDER BY registration", ids):
            regs.setdefault(v["customer_id"], []).append(v["registration"])
        for c in out:
            c["vehicles"] = regs.get(c["id"], [])
    return out


LEGACY_SYNC_KEY = "customer_vehicles_synced"


def sync_legacy_vehicles(tid):
    """Once per shop: copy registrations typed on customer records into the vehicles table.

    Only unambiguous registrations are copied. A registration already in vehicles, or typed on more than one
    customer, is left alone and shown as a conflict on the customer's profile. Customer records are not changed.
    """
    from app.tenant_db import get_conn, get_setting, save_setting
    if get_setting(tid, LEGACY_SYNC_KEY, "") == "1":
        return
    conn = get_conn(tid)
    try:
        conn.execute("BEGIN IMMEDIATE")
        owners = {}
        for row in conn.execute("SELECT id, vehicle_registration FROM customers "
                                "WHERE COALESCE(vehicle_registration,'') <> '' ORDER BY id").fetchall():
            for reg in registrations_in(row["vehicle_registration"]):
                owners.setdefault(reg, set()).add(row["id"])
        for reg, ids in owners.items():
            if len(ids) == 1 and not conn.execute("SELECT 1 FROM vehicles WHERE registration=?", (reg,)).fetchone():
                conn.execute("INSERT INTO vehicles (customer_id, registration) VALUES (?, ?)", (next(iter(ids)), reg))
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')", (LEGACY_SYNC_KEY,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def vehicle_conflicts(conn, customer):
    """Registrations typed on this customer's record that belong to, or are also typed on, another customer."""
    out = []
    for reg in registrations_in(customer.get("vehicle_registration")):
        row = conn.execute("""SELECT v.customer_id, c.name FROM vehicles v LEFT JOIN customers c ON c.id=v.customer_id
                              WHERE v.registration=?""", (reg,)).fetchone()
        if row and row["customer_id"] != customer["id"]:
            out.append({"registration": reg, "owner_id": row["customer_id"], "owner_name": row["name"] or "",
                        "kind": "registered"})
        elif not row:
            others = [r for r in conn.execute("SELECT id, name, vehicle_registration FROM customers WHERE id<>? AND "
                                              "COALESCE(vehicle_registration,'')<>''", (customer["id"],)).fetchall()
                      if reg in registrations_in(r["vehicle_registration"])]
            for other in others:
                out.append({"registration": reg, "owner_id": other["id"], "owner_name": other["name"], "kind": "typed"})
    return out
