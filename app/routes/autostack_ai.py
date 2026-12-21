"""AutoStack AI page: calculated business overview, recommendations and Ask AutoStack AI.

Opening the page never calls the AI provider. AI calls happen only when the owner presses "Explain" or asks a
question, and only after the owner has turned AutoStack AI on and unlocked it with the owner code.
"""
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from ..main_db import get_user_by_id
from ..rate_limit import check_login_rate_limit, record_login_attempt
from ..services.autostack_ai import access, advisor, config, store
from ..services.autostack_ai import metrics as m
from ..services.autostack_ai.charts import daily_sales_svg
from ..services.autostack_ai.insights import build_overview
from ..services.autostack_ai.periods import KINDS, PeriodError
from ..services.stock_classification import MAX_NON_STOCK_CODES, NON_STOCK_SETTING, parse_non_stock_codes
from ..tenant_db import get_setting, save_setting
import json

autostack_ai_bp = Blueprint("autostack_ai", __name__, url_prefix="/ai")
autostack_ai_bp.app_template_filter("rand")(m.rand)
autostack_ai_bp.app_template_filter("rand_whole")(m.rand_whole)
autostack_ai_bp.app_template_filter("qty")(m.qty)


def _tid():
    return current_user.tenant_id


def _account():
    """The signed-in shop account (an impersonating administrator has no shop password to confirm)."""
    return get_user_by_id(int(current_user.id))


def _rate_key(kind):
    return f"ai-{kind}:{current_user.username}"


def _gate():
    """None when the page may be shown, otherwise the redirect to the setup or unlock page."""
    tid = _tid()
    if access.is_impersonating():
        return None
    if not access.is_enabled(tid):
        return redirect(url_for("autostack_ai.setup"))
    if not access.is_unlocked(tid):
        return redirect(url_for("autostack_ai.unlock", next=request.full_path if request.method == "GET" else None))
    return None


def _ai_state(tid):
    available, reason = config.ai_available()
    if access.is_impersonating():
        return False, "AI requests are not available while an administrator views this shop."
    return available, reason


@autostack_ai_bp.route("/")
@login_required
def index():
    gate = _gate()
    if gate:
        return gate
    tid = _tid()
    kind = request.args.get("period", "month")
    if kind not in KINDS:
        kind = "month"
    try:
        overview = build_overview(tid, kind, request.args.get("start"), request.args.get("end"))
    except PeriodError as exc:
        flash(str(exc), "warning")
        return redirect(url_for("autostack_ai.index"))
    ai_on, ai_reason = _ai_state(tid)
    return render_template(
        "autostack_ai.html", o=overview, chart=daily_sales_svg(overview["daily"], overview["daily_compare"]),
        period_kind=kind, ai_on=ai_on, ai_reason=ai_reason, usage=store.usage_summary(tid),
        impersonating=access.is_impersonating(), minutes_left=access.unlocked_minutes_left(tid),
        non_stock_codes=", ".join(sorted(parse_non_stock_codes(get_setting(tid, NON_STOCK_SETTING, "")))),
        prices_include_vat=get_setting(tid, m.PRICES_INCLUDE_VAT_SETTING, ""),
        budget_zar=get_setting(tid, store.MONTHLY_BUDGET_SETTING, ""),
        platform_budget=config.platform_monthly_budget_zar())


# ── turning on, unlocking, settings ────────────────────────────────────────────

@autostack_ai_bp.route("/setup", methods=["GET", "POST"])
@login_required
def setup():
    tid = _tid()
    if access.is_impersonating():
        return redirect(url_for("autostack_ai.index"))
    if access.is_enabled(tid):
        return redirect(url_for("autostack_ai.index"))
    if request.method == "POST":
        check_login_rate_limit(_rate_key("setup"))
        if not access.check_account_password(request.form.get("password"), _account()):
            record_login_attempt(_rate_key("setup"), False)
            flash("AutoStack AI was not turned on: the account password is incorrect.", "danger")
            return redirect(url_for("autostack_ai.setup"))
        record_login_attempt(_rate_key("setup"), True)
        try:
            access.enable(tid, request.form.get("code"), request.form.get("confirm"))
        except access.AccessError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("autostack_ai.setup"))
        flash("AutoStack AI is on. Use your owner code to open it next time.", "success")
        return redirect(url_for("autostack_ai.index"), code=303)
    return render_template("autostack_ai_gate.html", mode="setup", min_code=access.CODE_MIN)


@autostack_ai_bp.route("/unlock", methods=["GET", "POST"])
@login_required
def unlock():
    tid = _tid()
    if not access.is_enabled(tid):
        return redirect(url_for("autostack_ai.setup"))
    target = request.values.get("next") or ""
    if not target.startswith("/ai") or target.startswith("//"):
        target = url_for("autostack_ai.index")
    if request.method == "POST":
        check_login_rate_limit(_rate_key("unlock"))
        if access.try_unlock(tid, request.form.get("code")):
            record_login_attempt(_rate_key("unlock"), True)
            return redirect(target, code=303)
        record_login_attempt(_rate_key("unlock"), False)
        flash("That owner code is not correct.", "danger")
    return render_template("autostack_ai_gate.html", mode="unlock", next=target)


@autostack_ai_bp.route("/reset-code", methods=["POST"])
@login_required
def reset_code():
    """Forgotten owner code: the account password allows setting a new one (other sessions are locked)."""
    tid = _tid()
    if access.is_impersonating() or not access.is_enabled(tid):
        return redirect(url_for("autostack_ai.index"))
    check_login_rate_limit(_rate_key("settings"))
    if not access.check_account_password(request.form.get("password"), _account()):
        record_login_attempt(_rate_key("settings"), False)
        flash("The owner code was not changed: the account password is incorrect.", "danger")
        return redirect(url_for("autostack_ai.unlock"))
    record_login_attempt(_rate_key("settings"), True)
    try:
        access.change_code(tid, request.form.get("code"), request.form.get("confirm"))
    except access.AccessError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("autostack_ai.unlock"))
    flash("New owner code set.", "success")
    return redirect(url_for("autostack_ai.index"), code=303)


@autostack_ai_bp.route("/lock", methods=["POST"])
@login_required
def lock():
    access.lock(_tid())
    flash("AutoStack AI is locked.", "info")
    return redirect(url_for("dashboard.index"), code=303)


@autostack_ai_bp.route("/settings", methods=["POST"])
@login_required
def settings():
    gate = _gate()
    if gate:
        return gate
    if access.is_impersonating():
        abort(403)
    tid = _tid()
    action = request.form.get("action")
    if action == "preferences":
        raw = request.form.get("non_stock_codes", "")
        codes = [c.strip() for c in raw.replace("\n", ",").split(",") if c.strip()][:MAX_NON_STOCK_CODES]
        save_setting(tid, NON_STOCK_SETTING, json.dumps([c[:60] for c in codes]))
        vat = request.form.get("prices_include_vat", "")
        save_setting(tid, m.PRICES_INCLUDE_VAT_SETTING, vat if vat in ("yes", "no") else "")
        budget = request.form.get("budget_zar", "").strip()
        if budget:
            try:
                value = round(float(budget), 2)
            except ValueError:
                flash("Enter the monthly AI budget as a number of rand.", "danger")
                return redirect(url_for("autostack_ai.index", _anchor="ai-settings"))
            cap = float(config.platform_monthly_budget_zar())
            value = max(0.0, min(cap, value))
            save_setting(tid, store.MONTHLY_BUDGET_SETTING, f"{value:.2f}")
        else:
            save_setting(tid, store.MONTHLY_BUDGET_SETTING, "")
        store.cache_clear(tid)
        flash("AutoStack AI settings saved.", "success")
    elif action in ("change_code", "disable"):
        check_login_rate_limit(_rate_key("settings"))
        if not access.check_account_password(request.form.get("password"), _account()):
            record_login_attempt(_rate_key("settings"), False)
            flash("Not changed: the account password is incorrect.", "danger")
            return redirect(url_for("autostack_ai.index", _anchor="ai-settings"))
        record_login_attempt(_rate_key("settings"), True)
        if action == "disable":
            access.disable(tid)
            flash("AutoStack AI is off.", "info")
            return redirect(url_for("dashboard.index"), code=303)
        try:
            access.change_code(tid, request.form.get("code"), request.form.get("confirm"))
        except access.AccessError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("autostack_ai.index", _anchor="ai-settings"))
        flash("Owner code changed. Other devices must unlock again.", "success")
    else:
        abort(400)
    return redirect(url_for("autostack_ai.index", _anchor="ai-settings"), code=303)


# ── AI requests (JSON) ─────────────────────────────────────────────────────────

def _json_gate():
    tid = _tid()
    if not access.is_impersonating() and not (access.is_enabled(tid) and access.is_unlocked(tid)):
        return jsonify({"success": False, "error": "AutoStack AI is locked. Reload the page and unlock it."}), 403
    return None


@autostack_ai_bp.route("/api/ask", methods=["POST"])
@login_required
def api_ask():
    blocked = _json_gate()
    if blocked:
        return blocked
    tid = _tid()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(success=False, error="Expected a JSON object."), 400
    ai_on, reason = _ai_state(tid)
    try:
        result = advisor.ask(tid, body.get("question"), body.get("request_key"),
                             ai_allowed=ai_on and access.can_use_ai(tid), unavailable_reason=reason)
    except advisor.AdvisorError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "result": result, "usage": store.usage_summary(tid)})


@autostack_ai_bp.route("/api/explain", methods=["POST"])
@login_required
def api_explain():
    blocked = _json_gate()
    if blocked:
        return blocked
    tid = _tid()
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify(success=False, error="Expected a JSON object."), 400
    ai_on, reason = _ai_state(tid)
    try:
        result = advisor.explain(tid, body.get("period"), body.get("request_key"),
                                 ai_allowed=ai_on and access.can_use_ai(tid), unavailable_reason=reason)
    except advisor.AdvisorError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    return jsonify({"success": True, "result": result, "usage": store.usage_summary(tid)})
