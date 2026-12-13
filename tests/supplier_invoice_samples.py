"""Realistic, synthetic supplier invoices for the review screen tests. No real supplier or customer data."""
import json
from io import BytesIO

from app.tenant_db import get_conn

TID = 10

PRODUCTS = [
    # id, code, name, stock, brand, size, pattern
    (21, "MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", 6, "Michelin", "205/55R16", "Primacy 4"),
    (22, "HAN1956515K435", "Hankook Kinergy Eco2 195/65R15 91H", 3, "Hankook", "195/65R15", "Kinergy Eco2"),
    (23, "HAN1956515VP3", "Hankook Ventus Prime 3 195/65R15 91V", 0, "Hankook", "195/65R15", "Ventus Prime 3"),
    (24, "CON1756514EC6", "Continental EcoContact 6 175/65R14 82T", 10, "Continental", "175/65R14", "EcoContact 6"),
    (25, "VALVE-TR414", "Valve TR414", 120, "", "", ""),
]


def _line(code, description, brand, size, pattern, qty, unit, total, vat, confidence="high", warnings=()):
    return {"product_code": code, "product_description": description, "brand": brand, "tyre_size": size,
            "pattern_model": pattern, "quantity": qty, "unit_cost": unit, "line_total": total, "vat": vat,
            "page": 1, "confidence": confidence, "warnings": list(warnings)}


def stock_invoice():
    """Five stock lines, VAT-exclusive line totals, 15% VAT."""
    items = [
        _line("MIC2055516PRI4", "Michelin Primacy 4 205/55R16 91V", "Michelin", "205/55R16", "Primacy 4", 4, 1450.00, 5800.00, 870.00),
        _line("HAN1956515", "Hankook 195/65R15 91H", "Hankook", "195/65R15", None, 4, 865.00, 3460.00, 519.00,
              confidence="low", warnings=["Pattern partly unreadable"]),
        _line("BRI2254517T005", "Bridgestone Turanza T005 225/45R17 94W", "Bridgestone", "225/45R17", "Turanza T005", 2, 1780.50, 3561.00, 534.15),
        _line("CON1756514EC6", "Continental EcoContact 6 175/65R14 82T", "Continental", "175/65R14", "EcoContact 6", 6, 735.00, 4410.00, 661.50),
        _line("VALVE-TR414", "Valve TR414", None, None, None, 20, 4.50, 90.00, 13.50),
    ]
    return {"supplier_name": "Durun Tyre Distributors", "invoice_number": "DT-88231", "invoice_date": "2026-12-12",
            "subtotal": 17321.00, "vat": 2598.15, "invoice_total": 19919.15, "currency": "ZAR", "page_count": 1,
            "line_totals_include_vat": False, "items": items, "review_flags": ["items[1].uncertain"]}


def invoice_png(data):
    """A plain invoice image so the original preview shows something realistic."""
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (900, 1100), "white")
    d = ImageDraw.Draw(img)
    d.text((40, 40), data["supplier_name"].upper(), fill="black")
    d.text((40, 60), "12 Synthetic Industrial Rd, Durban  |  VAT 4000000000", fill="black")
    d.text((640, 40), "TAX INVOICE", fill="black")
    d.text((640, 60), f"No: {data['invoice_number']}", fill="black")
    d.text((640, 80), f"Date: {data['invoice_date']}", fill="black")
    y = 160
    d.text((40, y), "Code            Description                                   Qty     Unit     Total", fill="black")
    d.line((40, y + 16, 860, y + 16), fill="black")
    for item in data["items"]:
        y += 26
        d.text((40, y), f"{(item['product_code'] or '')[:15]:<16}{item['product_description'][:44]:<46}{item['quantity']:>4}  {item['unit_cost']:>8.2f} {item['line_total']:>9.2f}", fill="black")
    y += 50
    for label, key in (("Subtotal", "subtotal"), ("Discount", "discount"), ("VAT 15%", "vat"), ("TOTAL", "invoice_total")):
        if key in data:
            d.text((620, y), f"{label:<12}{data[key]:>12.2f}", fill="black"); y += 22
    buffer = BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def create(client, data, products=PRODUCTS):
    """Upload the invoice image, mark it extracted with `data`, and add the shop's products."""
    response = client.post("/suppliers/invoices/upload", data={
        "supplier_name": data["supplier_name"], "invoice_number": data["invoice_number"],
        "file": (BytesIO(invoice_png(data)), "invoice.png")})
    assert response.status_code == 201, response.json
    iid = response.json["invoice_id"]
    conn = get_conn(TID)
    conn.execute("UPDATE supplier_invoices SET status='extracted', extracted_json=? WHERE id=?", (json.dumps(data), iid))
    for pid, code, name, stock, brand, size, pattern in products:
        conn.execute("""INSERT OR IGNORE INTO products (id, code, name, current_stock, brand, tyre_size, pattern, extra_data,
                        selling_price, last_cost_price) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                     (pid, code, name, stock, brand, size, pattern,
                      json.dumps({"brand": brand, "size": size, "pattern": pattern}), 1999.0, 1000.0))
    conn.commit()
    conn.close()
    return iid
