"""POS search must find products that arrived through the real spreadsheet import, not only hand-built rows.

A typical tyre-shop stock sheet keeps brand, size and pattern in their own columns, or writes the size into the
description ("2055516 HANKOOK ..."). The import screens (upload -> map -> review -> confirm) are driven exactly as a
browser would, using the importer's own guessed column mapping, and the POS search API is then queried.
All data is synthetic.
"""
import io
import re

import pytest

from app import create_app
from app.main_db import create_tenant
from app.tenant_db import get_conn, init_tenant_db

PASSWORD = "imported-search-password"

STOCK_SHEET = """Stock Code,Description,Brand,Size,Pattern,Load/Speed,Qty On Hand,Cost Price,Selling Price
MIC2055516PRI4,Primacy 4 91V,Michelin,205/55R16,Primacy 4,91V,8,1450,1899
BRI2055516T005,Turanza T005 91V,Bridgestone,205/55 R16,Turanza T005,91V,4,1300,1750
CON2056016PC6,PremiumContact 6 92V,Continental,205/60R16,PremiumContact 6,92V,6,1400,1820
DUN1956515SPT,SP Touring R1 88T,Dunlop,195/65R15,SP Touring R1,88T,10,900,1199
GY2155517EGP,EfficientGrip Performance 2,Goodyear,215/55R17,EfficientGrip Performance 2,94W,0,1700,2199
HAN2055516VP3,2055516 HANKOOK VENTUS PRIME 3,,,,91V,5,1100,1450
FIR2055516RH,205 55 16 FIRESTONE ROADHAWK,,,,91V,3,1000,1350
"""


def _csrf(text):
    return re.search(r'(?:name="csrf_token" value|name="csrf-token" content)="([^"]+)"', text).group(1)


def _hidden(text, name):
    found = re.search(rf'name="{name}"\s+value="([^"]*)"', text)
    return found.group(1) if found else None


def _guessed_mapping(text):
    return dict(re.findall(r'name="(map_[a-z_]+)" list="colList"\s+class="[^"]*"\s+value="([^"]*)"', text))


def _review_rows(text, field):
    return re.findall(rf'<input name="{field}"\s+class="[^"]*" value="([^"]*)"', text)


@pytest.fixture
def imported_shop():
    tid, err = create_tenant("Imported Tyres", "imported_shop", "imported@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    client = create_app().test_client()
    login = client.get("/login").text
    assert client.post("/login", data={"username": "imported_shop", "password": PASSWORD,
                                       "csrf_token": _csrf(login)}).status_code == 302

    page = client.get("/inventory/import").text
    mapped = client.post("/inventory/import", data={
        "phase": "upload", "source": "file", "delimiter": ",", "has_header": "1", "dup_handling": "add",
        "csrf_token": _csrf(page), "csv_file": (io.BytesIO(STOCK_SHEET.encode()), "stock.csv"),
    }, content_type="multipart/form-data")
    assert mapped.status_code == 200, mapped.text[:500]
    mapping = _guessed_mapping(mapped.text)
    review = client.post("/inventory/import", data={
        "phase": "review", "csrf_token": _csrf(mapped.text), "csv_b64": _hidden(mapped.text, "csv_b64"),
        "dup_handling": "add", **mapping,
    })
    assert review.status_code == 200, review.text[:500]
    form = {"phase": "confirm", "csrf_token": _csrf(review.text),
            "rows_json": _hidden(review.text, "rows_json"), "dup_handling": "add"}
    if _hidden(review.text, "batch_id"):
        form["batch_id"] = _hidden(review.text, "batch_id")
    lists = {}
    for field in ("name", "code", "category", "unit", "current_stock", "reorder_level", "last_cost_price",
                  "supplier", "selling_price", "brand", "tyre_size", "pattern"):
        values = _review_rows(review.text, field)
        if values:
            lists[field] = values
    confirm = client.post("/inventory/import", data={**form, **lists})
    assert confirm.status_code == 302, confirm.text[:500]
    return {"tid": tid, "client": client, "mapping": mapping}


def _search(client, query):
    response = client.get("/pos/products/search", query_string={"q": query})
    assert response.status_code == 200
    return [row["code"] for row in response.get_json()]


def test_import_keeps_brand_size_pattern_and_selling_price(imported_shop):
    mapping = imported_shop["mapping"]
    assert mapping.get("map_brand") == "Brand" and mapping.get("map_tyre_size") == "Size"
    assert mapping.get("map_pattern") == "Pattern" and mapping.get("map_selling_price") == "Selling Price"
    assert mapping.get("map_cost") == "Cost Price" and mapping.get("map_supplier") == ""
    conn = get_conn(imported_shop["tid"])
    try:
        row = conn.execute("SELECT * FROM products WHERE code='MIC2055516PRI4'").fetchone()
    finally:
        conn.close()
    assert (row["brand"], row["tyre_size"], row["pattern"]) == ("Michelin", "205/55R16", "Primacy 4")
    assert row["selling_price"] == 1899 and row["last_cost_price"] == 1450 and row["current_stock"] == 8
    assert '"Load/Speed": "91V"' in row["extra_data"], "unmapped columns are kept, not dropped"


@pytest.mark.parametrize("query,expected", [
    ("Michelin", {"MIC2055516PRI4"}),
    ("michelin primacy", {"MIC2055516PRI4"}),
    ("Primacy", {"MIC2055516PRI4"}),
    ("Turanza", {"BRI2055516T005"}),
    ("hankook", {"HAN2055516VP3"}),
    ("Firestone Roadhawk", {"FIR2055516RH"}),
    ("MIC2055516PRI4", {"MIC2055516PRI4"}),
    ("dun1956515", {"DUN1956515SPT"}),
    ("205/55R16", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
    ("2055516", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
    ("205 55 16", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
    ("205/55/16", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
    ("205/55", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
    ("205/55R16 Michelin", {"MIC2055516PRI4"}),
    ("205 Michelin", {"MIC2055516PRI4"}),
    ("195/65R15", {"DUN1956515SPT"}),
    ("215/55R17 goodyear", {"GY2155517EGP"}),
    ("91V", {"MIC2055516PRI4", "BRI2055516T005", "HAN2055516VP3", "FIR2055516RH"}),
])
def test_pos_search_finds_imported_products(imported_shop, query, expected):
    assert set(_search(imported_shop["client"], query)) == expected


def test_size_queries_do_not_pull_in_other_sizes(imported_shop):
    codes = _search(imported_shop["client"], "205")
    assert {"MIC2055516PRI4", "CON2056016PC6", "HAN2055516VP3", "FIR2055516RH"} <= set(codes)
    assert "DUN1956515SPT" not in codes and "GY2155517EGP" not in codes
    assert _search(imported_shop["client"], "205/60R16") == ["CON2056016PC6"]
    assert _search(imported_shop["client"], "225/45R17") == []
