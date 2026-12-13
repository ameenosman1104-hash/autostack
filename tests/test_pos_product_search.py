"""Stage 4G: POS product search over every product field, in every tyre-size spelling, for the signed-in shop only.

All products are synthetic. Each test gets its own data folder (conftest).
"""
import json
import re

import pytest

from app import create_app
from app.main_db import create_tenant
from app.services.product_search import parse_query, product_size, search_products, _metadata
from app.tenant_db import add_product, complete_sale, get_conn, init_tenant_db

PASSWORD = "pos-product-search-password"


def _product(tid, code, name, *, brand="", size="", pattern="", category="Tyres", stock=4, price=1500.0,
             condition="New", extra=None, deleted=False):
    pid = add_product(tid, code, name, category=category, current_stock=stock, selling_price=price,
                      extra_data=json.dumps(extra or {}))
    conn = get_conn(tid)
    try:
        conn.execute("UPDATE products SET brand=?, tyre_size=?, pattern=?, condition=?, deleted=? WHERE id=?",
                     (brand, size, pattern, condition, 1 if deleted else 0, pid))
        conn.commit()
    finally:
        conn.close()
    return pid


def _stock_shop(tid):
    _product(tid, "MIC-PRI4-2055516", "Michelin Primacy 4 205/55R16 91V", brand="Michelin", size="205/55R16",
             pattern="Primacy 4", price=1899)
    _product(tid, "MIC-PRI4-2155516", "Michelin Primacy 4 215/55R16 93V", brand="Michelin", size="215/55R16",
             pattern="Primacy 4")
    _product(tid, "BRI-T005-2055516", "Bridgestone Turanza T005", brand="Bridgestone", size="205/55 R16",
             pattern="Turanza T005")
    _product(tid, "CON-PC6-2056016", "Continental PremiumContact 6", brand="Continental", size="205/60R16",
             pattern="PremiumContact 6")
    _product(tid, "MIC-PS4-2055517", "Michelin Pilot Sport 4 205/55ZR17", brand="Michelin", size="205/55ZR17",
             pattern="Pilot Sport 4")
    _product(tid, "IMP-001", "Imported passenger tyre", extra={
        "Width": "205", "Profile": 55, "Rim Diameter": "16", "Barcode": "6001234567890",
        "Model": "EcoContact 6", "Brand": "Continental"})
    _product(tid, "GY-ZERO-2055516", "Goodyear EfficientGrip 205/55R16", brand="Goodyear", size="205/55R16",
             pattern="EfficientGrip", stock=0)
    _product(tid, "WW-205", "Wheel weights 205g box", category="Accessories", condition="")
    _product(tid, "1234567", "Valve stem pack", category="Accessories", condition="")
    _product(tid, "DEL-MIC-2055516", "Deleted Michelin Primacy 205/55R16", brand="Michelin", size="205/55R16",
             pattern="Primacy 4", deleted=True)


@pytest.fixture
def shop():
    tid, err = create_tenant("Search Tyres", "search_shop", "search@example.com", PASSWORD)
    assert not err
    init_tenant_db(tid)
    _stock_shop(tid)
    other, err = create_tenant("Other Tyres", "search_other", "other@example.com", PASSWORD)
    assert not err
    init_tenant_db(other)
    _product(other, "OTHER-MIC-2055516", "Other shop Michelin Primacy 4 205/55R16", brand="Michelin",
             size="205/55R16", pattern="Primacy 4")
    return {"tid": tid, "other": other}


def _codes(tid, query):
    return [p["code"] for p in search_products(tid, query)]


def _csrf(client, path="/login"):
    page = client.get(path).text
    found = re.search(r'(?:name="csrf_token" value|name="csrf-token" content)="([^"]+)"', page)
    return found.group(1) if found else ""


def _login(client, username):
    return client.post("/login", data={"username": username, "password": PASSWORD, "csrf_token": _csrf(client)})


SIZE_205_55_16 = {"MIC-PRI4-2055516", "BRI-T005-2055516", "IMP-001", "GY-ZERO-2055516"}


@pytest.mark.parametrize("query", ["205/55R16", "2055516", "205 55 16", "205/55/16", "205/55r16", "205/55 R16",
                                   "205-55-16", "205/55ZR16"])
def test_every_full_size_spelling_finds_exactly_that_size(shop, query):
    assert set(_codes(shop["tid"], query)) == SIZE_205_55_16


def test_partial_size_matches_width_and_profile_only(shop):
    assert set(_codes(shop["tid"], "205/55")) == SIZE_205_55_16 | {"MIC-PS4-2055517"}


def test_width_alone_finds_every_205_and_ranks_tyres_before_code_fragments(shop):
    codes = _codes(shop["tid"], "205")
    assert set(codes) >= SIZE_205_55_16 | {"MIC-PS4-2055517", "CON-PC6-2056016"}
    assert "MIC-PRI4-2155516" not in codes, "215 is a different width"
    assert codes.index("WW-205") > codes.index("CON-PC6-2056016"), "a sized tyre ranks above a code fragment"


@pytest.mark.parametrize("query,expected", [
    ("Michelin", {"MIC-PRI4-2055516", "MIC-PRI4-2155516", "MIC-PS4-2055517"}),
    ("michelin", {"MIC-PRI4-2055516", "MIC-PRI4-2155516", "MIC-PS4-2055517"}),
    ("Primacy", {"MIC-PRI4-2055516", "MIC-PRI4-2155516"}),
    ("205 Michelin", {"MIC-PRI4-2055516", "MIC-PS4-2055517"}),
    ("205/55R16 Michelin", {"MIC-PRI4-2055516"}),
    ("Michelin 2055516", {"MIC-PRI4-2055516"}),
    ("MICHELIN primacy 215", {"MIC-PRI4-2155516"}),
    ("turanza t005", {"BRI-T005-2055516"}),
    ("Bridg", {"BRI-T005-2055516"}),
    ("EcoContact", {"IMP-001"}),
    ("Continental 205/55R16", {"IMP-001"}),
    ("6001234567890", {"IMP-001"}),
    ("accessories", {"WW-205", "1234567"}),
    ("valve", {"1234567"}),
    ("gy-zero", {"GY-ZERO-2055516"}),
])
def test_brand_pattern_metadata_category_code_and_combined_terms(shop, query, expected):
    assert set(_codes(shop["tid"], query)) == expected


def test_exact_code_and_barcode_rank_first_even_when_they_look_like_a_size(shop):
    assert _codes(shop["tid"], "1234567")[0] == "1234567", "exact code first; partial barcode matches may follow"
    assert _codes(shop["tid"], "mic-pri4-2055516")[0] == "MIC-PRI4-2055516"
    assert _codes(shop["tid"], "6001234567890")[0] == "IMP-001"


def test_exact_size_and_in_stock_products_rank_first(shop):
    codes = _codes(shop["tid"], "205/55R16 Michelin")
    assert codes == ["MIC-PRI4-2055516"]
    codes = _codes(shop["tid"], "205/55R16")
    assert codes[-1] == "GY-ZERO-2055516", "out-of-stock tyres follow in-stock ones of the same size"


def test_no_match_and_blank_queries_return_nothing(shop):
    assert _codes(shop["tid"], "999/99R99") == []
    assert _codes(shop["tid"], "Pirelli") == []
    assert _codes(shop["tid"], "Michelin 225") == []
    assert _codes(shop["tid"], "") == []
    assert _codes(shop["tid"], "   ") == []


def test_deleted_products_never_appear(shop):
    for query in ("DEL-MIC", "Deleted", "205/55R16", "Primacy", "Michelin"):
        assert not [c for c in _codes(shop["tid"], query) if c.startswith("DEL-")], query


def test_size_parsing_is_strict_enough_to_avoid_noise():
    assert parse_query("205/55R16 Michelin") == (("205", "55", "16"), ["michelin"])
    assert parse_query("205") == (None, ["205"])
    assert parse_query("12345678")[0] is None, "longer numbers are not sizes"
    assert product_size("", "Call 0825559999", {}) == ("", "", ""), "phone numbers in names are not sizes"
    assert product_size("", "Batch 1234567", {}) == ("", "", ""), "implausible digits are not a size"
    assert product_size("", "2055516 HANKOOK VENTUS", {}) == ("205", "55", "16"), "compact size in a name counts"
    assert product_size("", "Primacy 4", {}, "MIC2055516PRI4") == ("205", "55", "16"), "size inside a code counts"
    assert product_size("205/55 R16 91V", "", {}) == ("205", "55", "16")
    assert product_size("", "x", _metadata('{"width": 205.0, "aspect ratio": "55", "rim": "16"}')) == ("205", "55", "16")
    assert _metadata("not json") == {} and _metadata("[1, 2]") == {}


def test_long_and_hostile_queries_are_harmless(shop):
    assert _codes(shop["tid"], "' OR 1=1 --") == []
    assert _codes(shop["tid"], "%") == []
    assert _codes(shop["tid"], "_") == []
    assert _codes(shop["tid"], "Michelin" + " x" * 500) == []


def test_endpoint_returns_details_for_the_signed_in_shop_only(shop):
    client = create_app().test_client()
    assert client.get("/pos/products/search?q=Michelin").status_code in (302, 401)
    assert _login(client, "search_shop").status_code == 302
    rows = client.get("/pos/products/search?q=205/55R16 Michelin").get_json()
    assert [r["code"] for r in rows] == ["MIC-PRI4-2055516"]
    assert rows[0] | {"id": 0} == {"id": 0, "code": "MIC-PRI4-2055516", "name": "Michelin Primacy 4 205/55R16 91V",
                                   "category": "Tyres", "brand": "Michelin", "tyre_size": "205/55R16",
                                   "pattern": "Primacy 4", "condition": "New", "current_stock": 4,
                                   "selling_price": 1899.0}
    imported = client.get("/pos/products/search?q=EcoContact").get_json()[0]
    assert (imported["brand"], imported["tyre_size"], imported["pattern"]) == ("Continental", "205/55R16", "EcoContact 6")
    assert client.get("/pos/products/search?q=").get_json() == []
    assert client.get("/pos/products/search?q=OTHER-MIC").get_json() == []
    tenant_override = client.get(f"/pos/products/search?q=Other shop&tenant_id={shop['other']}").get_json()
    assert tenant_override == []
    codes = [r["code"] for r in client.get("/pos/products/search?q=205/55R16").get_json()]
    assert "OTHER-MIC-2055516" not in codes and not [c for c in codes if c.startswith("DEL-")]

    other = create_app().test_client()
    assert _login(other, "search_other").status_code == 302
    assert [r["code"] for r in other.get("/pos/products/search?q=Michelin").get_json()] == ["OTHER-MIC-2055516"]


def test_zero_stock_products_are_listed_but_cannot_be_sold(shop):
    tid = shop["tid"]
    zero = search_products(tid, "GY-ZERO")[0]
    assert zero["current_stock"] == 0
    with pytest.raises(ValueError, match="Insufficient stock"):
        complete_sale(tid, "stage4g-zero-stock", [{"type": "product", "id": zero["id"], "quantity": 1}])
    conn = get_conn(tid)
    try:
        assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
        assert conn.execute("SELECT current_stock FROM products WHERE id=?", (zero["id"],)).fetchone()[0] == 0
    finally:
        conn.close()


def test_sql_prefilter_never_hides_a_python_match(shop):
    tid = shop["tid"]
    _product(tid, "ETE-1", "Pneu ÉTÉ 195/65R15", brand="Kléber", size="195/65R15", pattern='Quadraxer "2"',
             extra={"Modèle": "x", "Model": "Dynaxer HP4"})
    assert _codes(tid, "été") == ["ETE-1"], "SQLite LIKE does not case-fold non-ASCII; Python must decide"
    assert _codes(tid, "kléber 195/65r15") == ["ETE-1"]
    assert _codes(tid, '"2"') == ["ETE-1"]
    assert _codes(tid, "dynaxer") == ["ETE-1"]
    assert _codes(tid, "50%") == [] and _codes(tid, "a_b") == []
