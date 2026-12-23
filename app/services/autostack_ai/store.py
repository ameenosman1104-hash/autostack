"""AI usage records, daily limits, the monthly budget and the AI answer cache. Per tenant database.

Every AI request is reserved first, inside one write transaction:
- a repeat of the same request key (double click, retry) returns the earlier result and is never charged twice;
- only one AI request runs at a time per shop;
- the daily limit and the monthly budget are checked against the worst-case cost before anything is sent.
After the call the reservation is completed with the real token counts and cost reported by the API.
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from ... import tenant_db
from ...db_migrations import AI_SCHEMA_STATEMENTS, ai_schema_present, ensure_ai_schema  # noqa: F401
from .. import shop_time
from . import config

STALE_RESERVATION = timedelta(minutes=2)
MONTHLY_BUDGET_SETTING = "ai_monthly_budget_zar"


class LimitReached(Exception):
    """The request cannot run now; message is safe to show to the owner."""


def _now():
    return shop_time.utc_now().astimezone(timezone.utc)


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


# ── budget and limits ──────────────────────────────────────────────────────────

def monthly_budget_zar(conn):
    """The shop's own budget, never above the platform cap."""
    cap = config.platform_monthly_budget_zar()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (MONTHLY_BUDGET_SETTING,)).fetchone()
    try:
        own = config.Decimal(str(row[0])) if row and str(row[0]).strip() else cap
    except Exception:
        own = cap
    return max(config.Decimal(0), min(cap, own))


def _month_prefix(business_date):
    return business_date[:7]


def usage_summary(tenant_id):
    conn = tenant_db.get_conn(tenant_id)
    try:
        try:                                  # opening the AI page also deletes expired rows
            if conn.execute("DELETE FROM ai_cache WHERE kind=? AND expires_at_utc <= ?", (REMOVED_KIND, _iso(_now()))).rowcount:
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            conn.rollback()
        today = shop_time.today_business_date(conn)
        return _usage(conn, today)
    finally:
        conn.close()


def _usage(conn, today):
    month = conn.execute("""SELECT COUNT(*), COALESCE(SUM(calls),0), COALESCE(SUM(input_tokens),0),
                                   COALESCE(SUM(cached_tokens),0), COALESCE(SUM(output_tokens),0),
                                   COALESCE(SUM(cost_micro_usd),0)
                            FROM ai_usage WHERE substr(business_date,1,7)=? AND status IN ('ok','error')""",
                         (_month_prefix(today),)).fetchone()
    day = {k: conn.execute("""SELECT COUNT(*) FROM ai_usage WHERE business_date=? AND kind=?
                              AND status IN ('ok','error','reserved')""", (today, k)).fetchone()[0]
           for k in ("ask", "explain")}
    cached = conn.execute("SELECT COUNT(*) FROM ai_usage WHERE substr(business_date,1,7)=? AND status='cached'",
                          (_month_prefix(today),)).fetchone()[0]
    budget = monthly_budget_zar(conn)
    spent = config.micro_usd_to_zar_cents(month[5])
    return {"month_requests": month[0], "month_calls": month[1], "input_tokens": month[2],
            "cached_tokens": month[3], "output_tokens": month[4], "cost_micro_usd": month[5],
            "cost_zar_cents": spent, "budget_zar_cents": int(budget * 100),
            "remaining_zar_cents": max(0, int(budget * 100) - spent), "cache_hits": cached,
            "questions_today": day["ask"], "question_limit": config.daily_question_limit(),
            "explains_today": day["explain"], "explain_limit": config.daily_explain_limit(),
            "model": config.model(), "usd_zar": str(config.usd_to_zar())}


def reserve(tenant_id, kind, request_key, worst_case_micro_usd):
    """Reserve one AI request. Returns ("new", id) or ("repeat", result_dict). Raises LimitReached."""
    conn = tenant_db.get_conn(tenant_id)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, status, result_json FROM ai_usage WHERE request_key=?", (request_key,)).fetchone()
        if row:
            conn.rollback()
            if row["result_json"]:
                return "repeat", json.loads(row["result_json"])
            raise LimitReached("This request is already being answered. Please wait a moment.")
        now = _now()
        today = shop_time.today_business_date(conn)
        # Reservations left behind by a crashed request stop counting as "running" after two minutes.
        conn.execute("UPDATE ai_usage SET status='error', detail='abandoned' WHERE status='reserved' AND created_at_utc < ?",
                     (_iso(now - STALE_RESERVATION),))
        if conn.execute("SELECT 1 FROM ai_usage WHERE status='reserved'").fetchone():
            raise LimitReached("Another AutoStack AI request for this shop is still running. Try again in a moment.")
        usage = _usage(conn, today)
        limit = usage["question_limit"] if kind == "ask" else usage["explain_limit"]
        used = usage["questions_today"] if kind == "ask" else usage["explains_today"]
        if used >= limit:
            raise LimitReached(f"Today's limit of {limit} AI {'questions' if kind == 'ask' else 'explanations'} "
                               "has been reached. The calculated figures are still shown.")
        worst = config.micro_usd_to_zar_cents(worst_case_micro_usd)
        if usage["cost_zar_cents"] + worst > usage["budget_zar_cents"]:
            raise LimitReached("This month's AutoStack AI budget has been reached. The calculated figures are still shown.")
        cur = conn.execute("""INSERT INTO ai_usage (request_key, kind, business_date, created_at_utc, status, model,
                              reserved_micro_usd) VALUES (?,?,?,?,?,?,?)""",
                           (request_key, kind, today, _iso(now), "reserved", config.model(), int(worst_case_micro_usd)))
        conn.commit()
        return "new", cur.lastrowid
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def finish(tenant_id, usage_id, status, calls=0, input_tokens=0, cached_tokens=0, output_tokens=0,
           result=None, detail=""):
    conn = tenant_db.get_conn(tenant_id)
    try:
        model_name = conn.execute("SELECT model FROM ai_usage WHERE id=?", (usage_id,)).fetchone()[0]
        cost = config.cost_micro_usd(model_name, input_tokens, cached_tokens, output_tokens)
        conn.execute("""UPDATE ai_usage SET status=?, calls=?, input_tokens=?, cached_tokens=?, output_tokens=?,
                        cost_micro_usd=?, result_json=?, detail=? WHERE id=?""",
                     (status, calls, input_tokens, cached_tokens, output_tokens, cost,
                      json.dumps(result) if result is not None else None, str(detail)[:200], usage_id))
        conn.commit()
        return cost
    finally:
        conn.close()


def record_cached(tenant_id, kind, request_key, result):
    """A cache hit: no AI call and no cost, but recorded so the owner can see it."""
    conn = tenant_db.get_conn(tenant_id)
    try:
        conn.execute("""INSERT OR IGNORE INTO ai_usage (request_key, kind, business_date, created_at_utc, status, model,
                        result_json) VALUES (?,?,?,?,?,?,?)""",
                     (request_key, kind, shop_time.today_business_date(conn), _iso(_now()), "cached", config.model(),
                      json.dumps(result)))
        conn.commit()
    finally:
        conn.close()


def previous_result(tenant_id, request_key):
    conn = tenant_db.get_conn(tenant_id)
    try:
        row = conn.execute("SELECT result_json FROM ai_usage WHERE request_key=? AND result_json IS NOT NULL",
                           (request_key,)).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()


# ── cache ──────────────────────────────────────────────────────────────────────

def cache_get(tenant_id, key):
    conn = tenant_db.get_conn(tenant_id)
    try:
        row = conn.execute("SELECT response_json FROM ai_cache WHERE cache_key=? AND expires_at_utc > ?",
                           (key, _iso(_now()))).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        conn.close()


def cache_put(tenant_id, key, kind, value, ttl):
    conn = tenant_db.get_conn(tenant_id)
    try:
        now = _now()
        conn.execute("DELETE FROM ai_cache WHERE expires_at_utc <= ?", (_iso(now),))
        conn.execute("INSERT OR REPLACE INTO ai_cache (cache_key, kind, response_json, created_at_utc, expires_at_utc) "
                     "VALUES (?,?,?,?,?)", (key, kind, json.dumps(value), _iso(now), _iso(now + ttl)))
        conn.commit()
    finally:
        conn.close()


# ── diagnostics ────────────────────────────────────────────────────────────────

REMOVED_KIND = "removed"                 # rows of the cache table that hold no answer (see diagnostics.py)
REMOVED_TTL = timedelta(days=30)
REMOVED_KEEP = 50


def record_removed(tenant_id, usage_id, entries):
    """Keep why statements were left out. Best effort: a failure here must never cost the owner their answer."""
    if not entries:
        return
    try:
        cache_put(tenant_id, f"removed-{int(usage_id):012d}", REMOVED_KIND, entries, REMOVED_TTL)
        conn = tenant_db.get_conn(tenant_id)
        try:
            conn.execute("DELETE FROM ai_cache WHERE kind=? AND cache_key NOT IN (SELECT cache_key FROM ai_cache WHERE kind=? "
                         "ORDER BY cache_key DESC LIMIT ?)", (REMOVED_KIND, REMOVED_KIND, REMOVED_KEEP))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        logging.getLogger(__name__).warning("AI diagnostics not saved: %s", type(exc).__name__)


def removed_statements(tenant_id):
    """This shop's unexpired records, newest first. For support only: no page or API returns them."""
    conn = tenant_db.get_conn(tenant_id)
    try:
        return [{"usage_id": int(key.rsplit("-", 1)[1]), "created_at_utc": created, "statements": json.loads(body)}
                for key, created, body in conn.execute(
                    "SELECT cache_key, created_at_utc, response_json FROM ai_cache WHERE kind=? AND expires_at_utc > ? "
                    "ORDER BY cache_key DESC", (REMOVED_KIND, _iso(_now())))]
    finally:
        conn.close()


def cache_clear(tenant_id):
    conn = tenant_db.get_conn(tenant_id)
    try:
        conn.execute("DELETE FROM ai_cache")
        conn.commit()
    finally:
        conn.close()
