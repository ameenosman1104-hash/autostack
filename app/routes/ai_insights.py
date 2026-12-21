"""Legacy stock-insights API, now calculated only (no AI call). Kept so existing links and clients keep working."""

from flask import Blueprint, jsonify
from flask_login import login_required, current_user

from app.services.ai_insights import stock_summary
from app.services.autostack_ai.config import ai_available
from app.services.autostack_ai import access
from app.services.autostack_ai.readonly import ensure_current, get_readonly_conn
from app.services.stock_intelligence import StockIntelligenceEngine

ai_insights_bp = Blueprint("ai_insights", __name__, url_prefix="/api/ai")


@ai_insights_bp.before_request
def require_owner():
    access.reject_platform_access()
    if current_user.is_authenticated:
        tid = current_user.tenant_id
        if not access.can_view(tid):
            return jsonify(success=False, error="Unlock AutoStack AI to access its data."), 403


@ai_insights_bp.after_request
def private_response(response):
    response.headers["Cache-Control"] = "no-store, private"
    return response



@ai_insights_bp.route("/stock-insights", methods=["GET"])
@login_required
def get_stock_insights():
    tid = current_user.tenant_id
    try:
        ensure_current(tid)
        analysis = StockIntelligenceEngine(tid, lambda _t: get_readonly_conn(tid)).analyze_inventory()
        return jsonify({"success": True, "data": {**stock_summary(analysis, limit=10), "calculated": True}}), 200
    except Exception:
        return jsonify({"success": False, "error": "Stock summary unavailable"}), 500


@ai_insights_bp.route("/health", methods=["GET"])
@login_required
def health_check():
    """Whether AI explanations are configured. No model name, tenant id or key details are returned."""
    available, _reason = ai_available()
    return jsonify({"success": True, "ai_service_available": available}), 200
