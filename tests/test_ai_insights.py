"""Inventory-page stock summary (formerly the per-page-load OpenAI stock insights). Calculated only, no AI call."""
import json
import re

import pytest

from app import tenant_db
from app.main_db import create_tenant, init_main_db
from app.services.ai_insights import AIInsights, stock_summary

PASSWORD = "Test-password-123"


def _item(code, state, severity, sold30, flags=()):
    return {"product_id": hash(code) % 1000, "product_name": code, "product_code": code, "brand": "", "tyre_size": "",
            "pattern": "", "current_stock": 0, "reorder_level": 4, "stock_state": state, "severity": severity,
            "units_sold_30d": sold30, "flags": list(flags), "reason": f"{code} reason"}


def test_scanner_fallback_model_kept():
    assert AIInsights.DEFAULT_MODEL == "gpt-5.4-nano"


def test_summary_counts_are_not_capped_and_urgent_first():
    analysis = {"summary": {"out_of_stock_count": 3, "below_reorder_count": 7, "at_reorder_count": 2,
                            "high_priority_count": 4, "excluded_non_stock": 1, "total_products": 40},
                "attention_items": [_item("LOW", "below_reorder", "medium", 9), _item("OK", "ok", "low", 1),
                                    _item("OUT", "out_of_stock", "high", 2), _item("OUT2", "out_of_stock", "high", 8),
                                    _item("COVER", "ok", "high", 30, ["STOCK_COVER_LOW"])]}
    out = stock_summary(analysis, limit=3)
    assert (out["out_of_stock"], out["below_reorder"], out["at_reorder"]) == (3, 7, 2)
    assert out["excluded_non_stock"] == 1
    assert [i["code"] for i in out["items"]] == ["COVER", "OUT2", "OUT"]
    assert all(i["reason"] for i in out["items"])


def test_empty_analysis():
    out = stock_summary({"summary": {}, "attention_items": []})
    assert out["items"] == [] and out["out_of_stock"] == 0


@pytest.fixture
def client(monkeypatch):
    init_main_db()
    tid, err = create_tenant("Insight Tyres", "insight", "insight@example.test", PASSWORD)
    assert not err
    tenant_db.init_tenant_db(tid)
    tenant_db.add_product(tid, "SVC-1", "Wheel alignment", category="Services", current_stock=0, reorder_level=0)
    tenant_db.add_product(tid, "TY-1", "Test tyre 195/65R15", category="Tyres", current_stock=0, reorder_level=4)
    import openai
    monkeypatch.setattr(openai, "OpenAI", lambda *a, **k: pytest.fail("no AI call expected"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    from app import create_app
    app = create_app()
    app.config.update(TESTING=True)
    c = app.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").get_data(as_text=True)).group(1)
    c.post("/login", data={"username": "insight", "password": PASSWORD, "csrf_token": token})
    return c


@pytest.fixture
def owner(client):
    meta = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
    code = "synthetic-owner-code"
    setup = client.post("/ai/setup", data={"password": PASSWORD, "code": code,
                                          "confirm": code, "csrf_token": meta})
    assert setup.status_code == 303
    return client


def test_locked_stock_insights_and_inventory_summary_are_private(client):
    assert client.get("/api/ai/stock-insights").status_code == 403
    assert client.get("/api/ai/health").status_code == 403
    html = client.get("/inventory/").text
    assert "Stock summary" not in html
    assert "Test tyre" in html


def test_stock_insights_endpoint_is_calculated_and_excludes_services(owner):
    data = owner.get("/api/ai/stock-insights").get_json()
    assert data["success"] and data["data"]["calculated"] is True
    codes = [i["code"] for i in data["data"]["items"]]
    assert "TY-1" in codes and "SVC-1" not in codes
    assert data["data"]["excluded_non_stock"] == 1


def test_health_reveals_no_configuration_details(owner):
    body = owner.get("/api/ai/health").get_json()
    assert set(body) == {"success", "ai_service_available"}
    assert "sk-" not in json.dumps(body)


def test_inventory_page_has_summary_without_ai_fetch(owner):
    html = owner.get("/inventory/").get_data(as_text=True)
    assert "Stock summary" in html and "/api/ai/stock-insights" not in html
    assert "0 units below" not in html
