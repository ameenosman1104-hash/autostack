"""A realistic FAKE tyre shop for AutoStack AI tests and screenshots. No real people or businesses.

Everything is dated relative to TODAY so figures are deterministic. Customer names, phones and emails are
deliberately distinctive ("Zebulon Quixote", "0829990001", "zq@fake-customer.test") so tests can prove they
never reach an AI request.
"""
import json
import random
import uuid
from datetime import date, timedelta

from app.tenant_db import add_customer, add_payment, add_product, add_service, add_supplier, complete_sale, get_conn

TODAY = date(2026, 12, 15)
PII = {"names": ["Zebulon Quixote", "Ophelia Wrenfeather", "Barnaby Okonkwo-Vale"],
       "phones": ["0829990001", "0829990002", "0829990003"],
       "emails": ["zq@fake-customer.test", "ow@fake-customer.test", "bov@fake-customer.test"],
       "registrations": ["ZQX 123 GP", "OWF 456 GP", "BOV 789 GP"]}

# code, name, category, brand, size, pattern, final stock, reorder, cost, sell, supplier, weekly demand, first sale day
PRODUCTS = [
    ("BR-1956515", "Bridgestone Turanza T005 195/65R15", "Tyres", "Bridgestone", "195/65R15", "Turanza T005", 2, 4, 950, 1450, "Tyre Wholesale SA", 3.0, 120),
    ("CO-2055516", "Continental PremiumContact 6 205/55R16", "Tyres", "Continental", "205/55R16", "PremiumContact 6", 0, 4, 1150, 1750, "Tyre Wholesale SA", 2.0, 120),
    ("DU-1856514", "Dunlop SP Touring R1 185/65R14", "Tyres", "Dunlop", "185/65R14", "SP Touring R1", 4, 4, 720, 1050, "Budget Tyres Direct", 1.5, 120),
    ("FI-1757013", "Firestone F600 175/70R13", "Tyres", "Firestone", "175/70R13", "F600", 12, 4, 560, 820, "Budget Tyres Direct", 1.2, 120),
    ("HA-2156016", "Hankook Kinergy Eco2 215/60R16", "Tyres", "Hankook", "215/60R16", "Kinergy Eco2", 8, 2, 0, 1300, "Tyre Wholesale SA", 0.6, 120),
    ("RS-1955015", "Roadstone Eurovis 195/50R15", "Tyres", "Roadstone", "195/50R15", "Eurovis", 6, 2, 800, 780, "Budget Tyres Direct", 0.8, 120),
    ("PI-2254517", "Pirelli P Zero 225/45R17", "Tyres", "Pirelli", "225/45R17", "P Zero", 6, 2, 1650, 2400, "Tyre Wholesale SA", 0.0, 0),
    ("BF-2656517", "BFGoodrich All-Terrain T/A KO2 265/65R17", "Tyres", "BFGoodrich", "265/65R17", "All-Terrain T/A KO2", 4, 0, 2600, 3400, "Tyre Wholesale SA", 0.0, 0),
    ("VALVE-STD", "Tubeless valve", "Accessories", "", "", "", 50, 20, 15, 40, "Budget Tyres Direct", 6.0, 120),
    ("WA-LEGACY", "Wheel alignment", "Services", "", "", "", 0, 0, 0, 350, "", 0.0, 0),
]
SERVICES = [("Fitment and balancing", 150, 5.0), ("Wheel alignment", 350, 2.0), ("Puncture repair", 120, 1.5)]


def _set(tid, sql, params=()):
    conn = get_conn(tid)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def build_shop(tid, seed=7):
    rng = random.Random(seed)
    add_supplier(tid, "Tyre Wholesale SA", lead_time_days=5)
    add_supplier(tid, "Budget Tyres Direct", lead_time_days=10)
    pids = {}
    for code, name, cat, brand, size, pattern, _stock, reorder, cost, sell, supplier, *_ in PRODUCTS:
        pids[code] = add_product(tid, code, name, category=cat, current_stock=10_000, reorder_level=reorder,
                                 last_cost_price=cost, supplier=supplier, selling_price=sell,
                                 brand=brand, tyre_size=size, pattern=pattern)
    _set(tid, "UPDATE products SET created_at=?", ((TODAY - timedelta(days=200)).isoformat() + " 08:00:00",))
    sids = {name: add_service(tid, name, price) for name, price, _ in SERVICES}
    customers = [add_customer(tid, PII["names"][i], phone=PII["phones"][i], email=PII["emails"][i],
                              vehicle_registration=PII["registrations"][i]) for i in range(3)]

    # Sales over the last 120 days. Demand ramps up in the most recent month for the two best sellers.
    for days_ago in range(120, -1, -1):
        day = TODAY - timedelta(days=days_ago)
        if day.weekday() == 6:
            continue
        for code, *rest in PRODUCTS:
            weekly, first = rest[-2], rest[-1]
            if weekly <= 0 or days_ago > first:
                continue
            boost = 1.6 if code in ("BR-1956515", "CO-2055516") and days_ago <= 30 else 1.0
            if code == "PI-2254517":
                continue
            if rng.random() < weekly * boost / 6:
                quantity = 2 if code != "VALVE-STD" else 4
                method = rng.choices(["cash", "card", "eft", "credit"], [4, 4, 2, 1])[0]
                items = [{"type": "product", "id": pids[code], "quantity": quantity}]
                if code != "VALVE-STD":
                    items.append({"type": "service", "id": sids["Fitment and balancing"], "quantity": quantity})
                kwargs = {"customer_id": rng.choice(customers)} if method == "credit" else {}
                complete_sale(tid, str(uuid.uuid4()), items, payment_method=method, sale_date=day.isoformat(),
                              discount=50 if rng.random() < 0.15 else 0, **kwargs)
        for name, _price, weekly in SERVICES[1:]:
            if rng.random() < weekly / 6:
                complete_sale(tid, str(uuid.uuid4()), [{"type": "service", "id": sids[name], "quantity": 1}],
                              payment_method=rng.choice(["cash", "card"]), sale_date=day.isoformat())
        if days_ago % 9 == 0:   # the legacy alignment "product" still gets sold on old habits
            complete_sale(tid, str(uuid.uuid4()), [{"type": "product", "id": pids["WA-LEGACY"], "quantity": 1}],
                          payment_method="cash", sale_date=day.isoformat())
    # The Pirelli last sold 120 days ago (dormant).
    complete_sale(tid, str(uuid.uuid4()), [{"type": "product", "id": pids["PI-2254517"], "quantity": 2}],
                  payment_method="cash", sale_date=(TODAY - timedelta(days=120)).isoformat())

    # Final stock levels (sales above ran against a large opening stock).
    for code, _n, _c, _b, _s, _p, stock, *_ in PRODUCTS:
        _set(tid, "UPDATE products SET current_stock=? WHERE id=?", (stock, pids[code]))

    # Some debtors paid; one older imported debt (no invoice).
    conn = get_conn(tid)
    try:
        debtors = conn.execute("SELECT id, amount_owed, date_of_purchase FROM debtors ORDER BY id").fetchall()
    finally:
        conn.close()
    for i, d in enumerate(debtors):
        bought = date.fromisoformat(str(d["date_of_purchase"])[:10])
        if (TODAY - bought).days > 25 and i % 3 != 2:
            add_payment(tid, d["id"], float(d["amount_owed"]), payment_date=(bought + timedelta(days=21)).isoformat(),
                        payment_method="eft", idempotency_key=f"fixture-pay-{i}")
    conn = get_conn(tid)
    try:
        conn.execute("""INSERT INTO debtors (name, phone, email, amount_owed, date_of_purchase, notes, status)
                        VALUES (?,?,?,?,?,?,?)""", (PII["names"][1], PII["phones"][1], PII["emails"][1], 4200,
                                                     (TODAY - timedelta(days=95)).isoformat(), "Imported", "DUE"))
        # Two confirmed supplier invoices for the best seller: the cost went up.
        for n, (days_ago, supplier, unit) in enumerate([(70, "Tyre Wholesale SA", "880.00"), (12, "Tyre Wholesale SA", "950.00")]):
            day = (TODAY - timedelta(days=days_ago)).isoformat()
            sid = conn.execute("""INSERT INTO supplier_invoices (supplier_name, invoice_number, invoice_date, file_name,
                                  file_path, status, created_by) VALUES (?,?,?,?,?,?,?)""",
                               (supplier, f"TW-{1000 + n}", day, "fake.pdf", "fake.pdf", "processed", "fixture")).lastrowid
            receipt = {"invoice_date": day, "supplier_name": supplier, "lines": [
                {"product_id": pids["BR-1956515"], "service": False, "quantity": "8", "unit_cost": unit,
                 "effective_unit_cost": unit, "net": str(float(unit) * 8)}]}
            conn.execute("""INSERT INTO supplier_invoice_confirmations (supplier_invoice_id, identity_key, review_version,
                            snapshot_hash, receipt_json, actor) VALUES (?,?,?,?,?,?)""",
                         (sid, f"fixture-{n}", 1, "x", json.dumps(receipt), "fixture"))
        conn.commit()
    finally:
        conn.close()
    return {"pids": pids, "sids": sids, "customers": customers}
