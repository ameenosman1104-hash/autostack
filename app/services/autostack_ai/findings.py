"""Complete a section the owner asked for ("three problems") when the AI's own points could not all be verified.

The additions are fixed sentences around values the tools already calculated for this question; no AI is involved.
- Each one must pass the same checks as the AI's text (`check`), otherwise it is not used.
- A subject already covered under strengths or problems is not added again, so nothing is repeated or contradicted.
- When there are too few findings the section says so. Nothing is made up to reach the number asked for.
- No sale recorded is not proof of a poor seller, and a debt is described by its age, never as overdue: AutoStack
  holds no agreed due dates.
"""
import re

from .metrics import ORDER_NOW, ORDER_SOON
from .urgency import UrgencyCheck

LABEL = "calculated"          # shown on the page as "Calculated by AutoStack"
MIN_HISTORY_DAYS = 90
_NUMBERS = {w: i for i, w in enumerate("one two three four five six seven".split(), 1)}
_N = rf"\b(?P<n>[1-7]|{'|'.join(_NUMBERS)})\s+"
_FILL = rf"(?:(?!and\b|or\b|[1-7]\b|(?:{'|'.join(_NUMBERS)})\b)[\w'’-]+\s+)"
ASKED = {
    "strength": re.compile(rf"{_N}(?:{_FILL}{{0,3}}(?:strengths?|positives?)\b|{_FILL}{{0,2}}things?\s+{_FILL}{{0,5}}(?:well|right|good)\b)", re.I),
    "problem": re.compile(rf"{_N}(?:{_FILL}{{0,3}}(?:problems?|weaknesses|weakness|concerns?|issues?)\b|{_FILL}{{0,2}}things?\s+{_FILL}{{0,5}}(?:wrong|badly|poorly)\b)", re.I),
}
HEADING = {"problem": re.compile(r"problem|weakness|concern|issue|\bwrong\b|not (?:going|doing|working)|badly|poorly", re.I),
           "strength": re.compile(r"strength|positive|\bwell\b|\bgood\b|\bright\b", re.I)}
NAMES = {"strength": ("strength", "strengths"), "problem": ("problem", "problems")}
ANNOUNCES = re.compile(r"^(?:here (?:are|is)|below (?:are|is)|these are)\b[^.!?]*[.!?:]?\s*", re.I)
WHEN = {"today": "today", "week": "this week", "month": "this month", "last_month": "last month",
        "last_30": "in the last 30 days", "last_90": "in the last 90 days"}


# ── advice about slow stock when the sales history is incomplete ───────────────

IF_CONFIRMED = "If you confirm that actual demand and past sales are low: "
CONFIRM_FIRST = " Confirm actual demand and past sales before acting on this."
SHORT_HISTORY = "AutoStack has less than 90 days of sales history, so a product without recorded sales may still be in demand."
NEW_PRODUCTS = "Some products were added less than 90 days ago, so having no recorded sale does not prove poor demand."
_SLOW = re.compile(r"\bslow|unsold|never sold|not (?:sold|selling|moving)|no (?:\w+ )?sales?\b|\bt(?:ie[sd]?|ying)\b[^.;]* up\b|dead stock|excess|overstock", re.I)
_STOP = re.compile(r"\b(?:do not|don['’]t|avoid|stop|pause|no longer|never|without|hold off|hold back)\b[^.;]{0,40}\b(?:buy\w*|order\w*|re-?order\w*|restock\w*|"
                   r"replenish\w*|purchas\w*|add(?:ing)?|stocking|stock up|invest\w*|spend\w*)\b|\bbuy(?:ing)? (?:less|fewer)\b|\bdiscontinu\w*|\bdelist\w*", re.I)
_REDUCE = re.compile(r"\b(?:reduc\w+|cut(?:ting)?|lower(?:ing)?|run(?:ning)? down|sell(?:ing)? (?:down|off)|shrink\w*|clear(?:ing|ance)?)\b[^.;]*\b(?:stock|inventory|range|units|tyres)\b", re.I)
_PROMOTE = re.compile(r"\b(?:promot\w*|discount\w*|clear(?:ing|ance)?|specials?|bundl\w*|packages?|offer(?:ing)?|move|mark(?:ing)? down|markdown|return|swap|"
                      r"sell(?:ing)? (?:down|off)|turn\w* [^.;]* into cash)\b", re.I)
_CONFIRMED = re.compile(r"\b(?:confirm|check|verif|establish|if|unless|once)\w*\b[^.]*\b(?:demand|past sales|earlier sales|historical sales|sales history)\b", re.I)
_STARTS = re.compile(r"^((?:days? [\d–\- to]+|step \d+)\s*:\s*)?((?:do not|don['’]t|avoid|stop|pause|offer|promote|clear|discount|bundle|sell|reduce|cut|consider|"
                     r"move|run|return|swap|mark|hold|try|start|buy|lower|use|create|put)\b.*)$", re.I | re.S)


def conditional(sections, answer, slow, named, short_history, new_products):
    """Make advice to stop buying, reduce or promote slow stock depend on confirming demand and past sales, when the
    history is too short to prove it: for the whole shop (`short_history`) or for products just added.
    `slow`: the products without recent sales. Returns (answer, sections, the limitation to show or "")."""
    if not short_history and not new_products:
        return answer, sections, ""
    changed = False

    def applies(sentence, heading):
        if _CONFIRMED.search(sentence):
            return False
        products = named(sentence)
        about_slow = bool(_SLOW.search(sentence) or products & slow or (not products and _SLOW.search(heading)))
        stop = bool(_STOP.search(sentence) or (_STOP.search(heading) and products))
        if stop and not about_slow and "wait" in UrgencyCheck.claims(sentence):
            return False                           # calculated purchasing urgency, based on recorded sales
        promote = about_slow and (_PROMOTE.search(sentence) or (products and _PROMOTE.search(heading)))
        if not (stop or promote or _REDUCE.search(sentence) or (_REDUCE.search(heading) and products)):
            return False
        return short_history or bool(products & new_products) or not products

    def text_of(text, heading=""):
        nonlocal changed
        sentences = re.split(r"(?<=[.!?])\s+", text)
        for i, sentence in enumerate(sentences):
            following = sentences[i + 1] if i + 1 < len(sentences) else ""
            if not sentence or not applies(sentence, heading) or _CONFIRMED.search(following):
                continue
            changed = True
            m = _STARTS.match(sentence)
            if m:
                advice = m.group(2)
                sentences[i] = (m.group(1) or "") + IF_CONFIRMED + advice[0].lower() + advice[1:]
            else:
                sentences[i] = sentence + ("" if sentence[-1] in ".!?" else ".") + CONFIRM_FIRST
        return " ".join(sentences)
    answer = text_of(answer)
    sections = [dict(s, points=[p if p.get("source") else dict(p, text=text_of(p["text"], s["heading"])) for p in s["points"]])
                for s in sections]
    return answer, sections, (SHORT_HISTORY if short_history else NEW_PRODUCTS) if changed else ""


# ── completing the sections the owner asked for ────────────────────────────────

def requested(question):
    """{"strength": 3, "problem": 3} for the sections the question asks a number of points for."""
    found = {}
    for kind, pattern in ASKED.items():
        m = pattern.search(str(question or ""))
        if m:
            n = m.group("n").lower()
            found[kind] = _NUMBERS.get(n) or int(n)
    return found


def _cents(text):
    m = re.fullmatch(r"(-?)R ([\d,]+)\.(\d\d)", str(text or ""))
    return (-1 if m.group(1) else 1) * int(m.group(2).replace(",", "") + m.group(3)) if m else None


def _money(text):
    return text[:-3] if text.endswith(".00") else text


def _qty(value):
    return f"{value:g}"


def _data(results, tool, **args):
    return next(((r["data"], WHEN.get(r["arguments"].get("period"), "in this period")) for r in results if r["tool"] == tool
                 and all(r["arguments"].get(k) == v for k, v in args.items())), ({}, ""))


def candidates(kind, results, history_days):
    """[(subject pattern, product or None, point kind, text)], most important first."""
    return (_problems if kind == "problem" else _strengths)(results, history_days)


def _problems(results, history_days):
    out = []
    alerts, _ = _data(results, "stock_alerts")
    for it in alerts.get("items") or []:
        if it["state"] == "out of stock" and it["sold_last_30_days"] > 0:
            out.append((r"out of stock|no stock|sold out|run out|none (?:left|in stock)|\bzero\b|\b0 (?:in stock|left)", it["product"], "fact",
                        f"{it['product']} is out of stock and sold {_qty(it['sold_last_30_days'])} in the last 30 days."))
    margins, _ = _data(results, "margin_estimate")
    for it in margins.get("priced_below_last_cost") or []:
        out.append((r"below (?:\w+ ){0,3}cost|sell", it["product"], "fact",
                    f"{it['product']} has a selling price of {_money(it['selling_price'])}, below its last cost of {_money(it['last_cost'])}."))
    debt, _ = _data(results, "debtor_summary")
    if (_cents(debt.get("owed_over_60_days")) or 0) > 0:
        out.append((r"\bdebt|\bow(?:e|es|ed|ing)\b|outstanding", None, "fact",
                    f"{_money(debt['owed_over_60_days'])} has been owed for more than 60 days since the purchase date."))
    for it in alerts.get("items") or []:
        if it["state"] != "out of stock" and it["purchase_urgency"] in (ORDER_NOW, ORDER_SOON) and it["sold_last_30_days"] > 0:
            out.append((r"stock|order", it["product"], "estimate",
                        f"{it['product']} has {_qty(it['in_stock'])} in stock after {_qty(it['sold_last_30_days'])} sold in the last 30 days: "
                        f"order it {'now' if it['purchase_urgency'] == ORDER_NOW else 'soon'}."))
    sales, when = _data(results, "sales_summary")
    if (sales.get("sales_change_pct") or 0) <= -10 and not sales.get("comparison_warning") and when != "today":
        out.append((_SALES_CHANGE, None, "fact", f"Sales were {_money(sales['sales'])} {when}, down from {_money(sales['previous_sales'])} "
                                                 f"{_compared(sales)}."))
    cash, when = _data(results, "cash_flow")
    if (_cents(cash.get("credit_sales_not_yet_paid")) or 0) >= 100000 and (_cents(cash.get("credit_minus_collected")) or 0) > 0:
        out.append((r"\bcredit\b", None, "fact", f"New credit sales were {_money(cash['credit_sales_not_yet_paid'])} {when}, while debtor "
                                                 f"payments were {_money(cash['debtor_payments'])}."))
    slow, _ = _data(results, "slow_stock")
    count, value = slow.get("products") or 0, _cents(slow.get("value_at_cost")) or 0
    if count:
        products = f"{count} product{'s' if count != 1 else ''}"
        text = (f"{_money(slow['value_at_cost'])} at cost is tied up in {products} with no recorded sale in the last 90 days."
                if value > 0 else f"{products} in stock: no recorded sale in the last 90 days.")
        if history_days < MIN_HISTORY_DAYS:
            text += " AutoStack has less than 90 days of sales history, so this does not prove poor demand."
        elif any(it["never_sold"] for it in slow["items"]):
            text += " Some have no sale recorded since they were added, which alone does not prove poor demand."
        out.append((r"\bslow|tied up|t(?:ies|ying) up|never sold|not sold|no (?:\w+ )?sales? (?:in|for)", None, "fact", text))
    return out


_SALES_CHANGE = r"\bsales\b.*(?:\bup\b|\bdown\b|rose|fell|grew|growth|drop|increas|decreas|compar|same days|previous)"


def _compared(sales):
    """The comparison period in words: "in the same days of November"."""
    label = re.sub(r"\s*\(\d{4}-.*\)$", "", sales["compared_with"])
    label = re.sub(r" \d{4}$", "", label)                  # "October 2026"
    return "in the days just before" if label[:1].isdigit() else f"in {label}"


def _strengths(results, history_days):
    out = []
    sales, when = _data(results, "sales_summary")
    if (sales.get("sales_change_pct") or 0) >= 10 and not sales.get("comparison_warning") and when != "today":
        out.append((_SALES_CHANGE, None, "fact", f"Sales were {_money(sales['sales'])} {when}, up from {_money(sales['previous_sales'])} "
                                                 f"{_compared(sales)}."))
    for by in ("product", "service"):
        top, when = _data(results, "top_sellers", by=by)
        if top.get("items") and (_cents(top["items"][0]["revenue"]) or 0) > 0:
            it = top["items"][0]
            name = it["item"][:1].upper() + it["item"][1:]
            out.append((r"", it["item"], "fact",
                        f"{name} brought in {_money(it['revenue'])} {when}, the most of any {by}."))
    margins, when = _data(results, "margin_estimate")
    if (_cents(margins.get("estimated_gross_profit_on_products")) or 0) > 0 and (margins.get("revenue_coverage_pct") or 0) >= 80:
        out.append((r"profit|margin", None, "estimate", f"Estimated gross profit on products is {_money(margins['estimated_gross_profit_on_products'])} "
                                                        f"{when}; this is not net profit."))
    debt, _ = _data(results, "debtor_summary")
    if (_cents(debt.get("outstanding")) or 0) > 0 and _cents(debt.get("owed_over_60_days")) == 0:
        out.append((r"\bdebt|\bow(?:e|es|ed|ing)\b|outstanding|\bcredit\b", None, "fact",
                    f"Debtors owe {_money(debt['outstanding'])} in total, and nothing has been owed for more than 60 days."))
    return out


def opening(results):
    """The key figure of the period, when the AI's opening paragraph is gone."""
    sales, when = _data(results, "sales_summary")
    if not sales or not sales.get("invoices"):
        return ""
    n = sales["invoices"]
    return f"Sales were {_money(sales['sales'])} {when} from {n} invoice{'s' if n != 1 else ''}."


def complete(question, answer, sections, results, history_days, check, named, opening_removed=False):
    """Fill the numbered sections the owner asked for. `check(text, heading)` is the full statement check and
    `named(text)` the products a text is about. Returns (answer, answer is calculated, sections, points added)."""
    wanted = requested(question)
    if not wanted:
        return answer, False, sections, 0
    sections = [dict(s, points=list(s["points"])) for s in sections]
    where = {}
    for s in sections:
        kind = next((k for k in ("problem", "strength") if HEADING[k].search(s["heading"])), None)
        if kind in wanted:
            where.setdefault(kind, s)
    added, short = 0, False
    for kind in ("strength", "problem"):
        if kind not in wanted:
            continue
        section = where.get(kind)
        have = len(section["points"]) if section else 0
        if have >= wanted[kind]:
            continue
        if section is None:
            section = where[kind] = {"heading": NAMES[kind][1].capitalize(), "points": []}
            sections.insert(sections.index(where["strength"]) + 1 if kind == "problem" and "strength" in where else 0, section)
        for subject, product, point_kind, text in candidates(kind, results, history_days):
            if len(section["points"]) >= wanted[kind]:
                break
            said = [p["text"] for s in where.values() for p in s["points"]]
            if any(re.search(subject, t, re.I) and (product is None or product in named(t)) for t in said):
                continue
            if not check(text, section["heading"]):
                continue
            section["points"].append({"kind": point_kind, "text": text, "source": LABEL})
            added += 1
        have = len(section["points"])
        if have < wanted[kind]:
            short = True
            one, many = NAMES[kind]
            section["note"] = (f"Only {have} {one if have == 1 else many} could be confirmed from your records, so AutoStack has not added more."
                               if have else f"No {many} could be confirmed from your records for this question.")
    calculated = False
    if short or opening_removed:              # "Here are three problems" is no longer true, or says nothing by itself
        rest = ANNOUNCES.sub("", answer).strip()
        if rest != answer.strip():
            answer = rest
        if not answer:
            line = opening(results)
            if line and check(line, ""):
                answer, calculated = line, True
    return answer, calculated, sections, added
