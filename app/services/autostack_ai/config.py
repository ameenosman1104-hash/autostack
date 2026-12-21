"""AutoStack AI configuration: model, verified prices and cost controls.

The model is set by AUTOSTACK_AI_MODEL, separate from OPENAI_MODEL / AUTOSTACK_INVOICE_MODEL, so changing it
never affects the supplier invoice scanner. Only models with a verified price below can be used: an unknown
model switches the AI layer off (the calculated pages keep working) rather than spending at an unknown rate.

The default, gpt-6-luna with reasoning effort "none", was approved after the controlled quality test of
2026-12-21 (best accuracy, lowest cost). Prices are USD per 1M tokens, from OpenAI's official model pages,
checked 2026-12-21:
  gpt-6-luna    input 0.10, cached input 0.01, output 0.50
  gpt-5.4-nano  input 0.20, cached input 0.02, output 1.25 (deprecated by OpenAI)
  gpt-5.4-mini  input 0.75, cached input 0.075, output 4.50
"""
import os
from decimal import Decimal

PRICES_CHECKED = "2026-12-21"
PRICES_USD_PER_MILLION = {
    "gpt-6-luna": {"input": Decimal("0.10"), "cached": Decimal("0.01"), "output": Decimal("0.50")},
    "gpt-5.4-nano": {"input": Decimal("0.20"), "cached": Decimal("0.02"), "output": Decimal("1.25")},
    "gpt-5.4-mini": {"input": Decimal("0.75"), "cached": Decimal("0.075"), "output": Decimal("4.50")},
}
DEFAULT_MODEL = "gpt-6-luna"
REASONING_EFFORT = "none"
PROMPT_VERSION = "autostack-ai-v6"

QUESTION_MAX_CHARS = 300
REQUEST_TIMEOUT_SECONDS = 20
MAX_TOOLS_PER_QUESTION = 3


def _env_int(name, default, low, high):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _env_decimal(name, default, low, high):
    try:
        value = Decimal(str(os.environ.get(name, default)))
    except Exception:
        value = Decimal(str(default))
    if not value.is_finite():
        value = Decimal(str(default))
    return max(Decimal(str(low)), min(Decimal(str(high)), value))


def model():
    return (os.environ.get("AUTOSTACK_AI_MODEL") or DEFAULT_MODEL).strip()


def prices(model_name=None):
    return PRICES_USD_PER_MILLION.get(model_name or model())


def api_key():
    return os.environ.get("OPENAI_API_KEY") or ""


def platform_disabled():
    """Kill switch for the whole platform: AUTOSTACK_AI_DISABLED=1 stops every AI call."""
    return str(os.environ.get("AUTOSTACK_AI_DISABLED", "")).strip().lower() in ("1", "true", "yes")


def ai_available():
    """(available, reason). Calculated pages work either way."""
    if platform_disabled():
        return False, "AI explanations are switched off for AutoStack."
    if os.environ.get("AUTOSTACK_AI_PROVIDER_ENABLED", "").strip() != "1":
        return False, "Live AI explanations require explicit activation. Calculated answers are available."
    if not api_key():
        return False, "AI explanations are not configured."
    if prices() is None:
        return False, "The configured AI model has no verified price, so AI explanations are off."
    return True, ""


def usd_to_zar():
    return _env_decimal("AUTOSTACK_AI_USD_ZAR", "18.00", 5, 100)


def daily_question_limit():
    return _env_int("AUTOSTACK_AI_DAILY_QUESTIONS", 30, 0, 500)


def daily_explain_limit():
    return _env_int("AUTOSTACK_AI_DAILY_EXPLAINS", 10, 0, 100)


def platform_monthly_budget_zar():
    return _env_decimal("AUTOSTACK_AI_MONTHLY_BUDGET_ZAR", "50", 0, 5000)


def max_output_tokens():
    return _env_int("AUTOSTACK_AI_MAX_OUTPUT_TOKENS", 700, 200, 2000)


def plan_output_tokens():
    return 300


def max_input_tokens():
    return _env_int("AUTOSTACK_AI_MAX_INPUT_TOKENS", 6000, 1000, 20000)


def cost_micro_usd(model_name, input_tokens, cached_tokens, output_tokens):
    """Cost in millionths of a dollar (integer) from token counts and the verified price."""
    p = prices(model_name)
    if p is None:
        return 0
    uncached = max(0, int(input_tokens) - int(cached_tokens))
    usd_per_million = (Decimal(uncached) * p["input"] + Decimal(int(cached_tokens)) * p["cached"]
                       + Decimal(int(output_tokens)) * p["output"])
    # tokens x (USD per 1M tokens) / 1M = USD; x 1M = micro-USD, so the two cancel.
    return int(usd_per_million.to_integral_value(rounding="ROUND_CEILING"))


def micro_usd_to_zar_cents(micro):
    return int((Decimal(int(micro)) / Decimal(1_000_000) * usd_to_zar() * 100).to_integral_value(rounding="ROUND_CEILING"))


def estimate_tokens(text):
    """Conservative token estimate for budgeting (about 3.5 characters per token)."""
    return int(len(text) / 3.5) + 50
