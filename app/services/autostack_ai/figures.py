"""Check every figure in the AI's text against the calculated results it was given.

A matching number alone does not prove a statement ("revenue was R 100" when 100 is a stock count), so a figure
is accepted only when one calculated value agrees on all of:
- value and unit (rand, percent, days or a count; whole-rand and whole-percent rounding is allowed);
- meaning: the words around it describe that measure (sales, stock, debt, margin ...);
- product: a product's figure must be written about that product;
- period and direction: not "this week" for a 30-day figure, not "up" for a fall.
Anything else (invented, calculated by the model, or mislabelled) fails, and the caller removes the statement.
Day and step numbers in a plan ("Day 1", "the next 7 days") are not business figures and are allowed.
"""
import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .grounding import TYRE_SIZE

_SOLD = r"sold|sales?\b|sell|selling|units|moved"
_SALES = r"sales?\b|revenue|turnover|takings"
_OWED = r"\bow(?:e|es|ed|ing)\b|outstanding|debt|balance"
_COST = r"cost|order|spend|worth|\bbuy|purchas"
# measure -> words of which at least one must describe it. Keys are the field names used by tools.py.
MEANING = {
    "sales": _SALES, "sales_change_pct": _SALES, "sales_difference": _SALES,
    "invoices": r"invoice|sales?\b|transaction", "average_sale": r"average", "average_sale_change_pct": r"average",
    "tyre_and_product_revenue": r"tyre|product", "service_revenue": r"service|fitment|alignment",
    "service_share_pct": r"service|fitment|alignment", "units_sold": _SOLD,
    "credit_sales": r"credit|unpaid|not (?:yet )?paid", "credit_sales_not_yet_paid": r"credit|unpaid|not (?:yet )?paid", "credit_minus_collected": r"credit",
    "paid_at_sale": r"at (?:the )?(?:sale|till|counter)|paid (?:immediately|upfront|on the spot)", "invoice_discounts": r"discount",
    "units": _SOLD + r"|recorded|services?\b|jobs?\b|times", "revenue": _SALES + r"|\bsold\b[^,;]* for|earn|brought|made|generat|worth|contribut",
    "share_of_revenue_pct": r"revenue|sales|share|income",
    "out_of_stock": r"out of stock", "below_reorder_level": r"reorder|minimum|low", "at_reorder_level": r"reorder|minimum",
    "shortage": r"below|short", "in_stock": r"stock|\b(?:offer(?:ing)?|clear|move|promot\w+)\b|\bt(?:ie[sd]?|ying) up|never sold|not sold|no sale|none|on hand|\bleft\b|remain|\bhave\b|\bhold|units",
    "reorder_level": r"reorder|minimum", "sold_last_30_days": _SOLD, "sold_last_90_days": _SOLD,
    "days_of_stock_left": r"stock|cover|\bleft\b|\blast|remain|run out",
    "order_quantity": r"order|\bbuy|purchas|restock|replenish|suggest", "daily_demand": r"a day|per day|daily",
    "lead_time_days": r"lead|deliver|supplier|arriv", "estimated_cost": _COST, "estimated_total_cost": _COST,
    "products_to_order": r"order|\bbuy|purchas|restock", "total_units": r"order|\bbuy|purchas|restock",
    "cover_days": r"cover", "safety_stock_days": r"safety|buffer", "value_at_cost": r"stock|\bt(?:ie[sd]?|ying)\b|cost|value|worth", "products": r"slow|not sold|no (?:\w+ )?sales?\b|not sell",
    "days_since_last_sale": r"since|\bnone\b.*\bsold\b|never sold|\bno (?:\w+ )?sales?\b|last sale|last sold|not sold|no sale|without a sale|ago",
    "value_at_last_cost": r"stock|\bt(?:ie[sd]?|ying)\b|cost|value|worth", "retail_value": r"retail|selling price",
    "outstanding": _OWED, "debtors": r"debt|\bow(?:e|es|ed|ing)\b|account|customer", "owed_over_60_days": _OWED,
    "debtors_over_60_days": r"debt|\bow(?:e|es|ed|ing)\b", "oldest_debt_days": r"oldest|debt", "balance": _OWED,
    "age_days": r"\bold|debt|\bow(?:e|es|ed|ing)\b|age", "collected_this_month": r"collect|repaid|payments?\b|\bpaid\b",
    "new_credit_this_month": r"credit", "average_days_to_pay": r"average|to pay",
    "money_received": r"receiv|cash|money|came in|collected|took in", "money_received_change_pct": r"receiv|cash|money",
    "cash": r"cash", "card": r"card", "eft": r"\beft", "debtor_payments": r"collect|repaid|payments?\b|\bpaid\b",
    "estimated_gross_profit_on_products": r"profit|margin", "estimated_margin_pct": r"margin|profit",
    "margin_pct": r"margin|profit|below cost|loss|loses|losing", "revenue_coverage_pct": r"cover|of (?:product )?(?:revenue|sales)",
    "selling_price": r"sell|pric", "last_cost": r"cost", "latest_cost": r"cost|pric|paid|pay",
    "cheapest_cost": r"cost|pric|cheap", "dearest_cost": r"cost|pric|dear|expensive", "change_pct": r"cost|pric",
    "products_in_stock": r"products?\b", "units_in_stock": r"units|tyres|stock", "cost_coverage_pct": r"cover",
    "products_without_cost": r"cost", "units_without_cost": r"cost",
    "question": r"budget|spend|afford|target|goal|limit|available",
}
# Similar measures are told apart by words that must, or must not, stand in the figure's own clause.
REQUIRE = {
    "revenue_coverage_pct": r"cover|cost",
    "tyre_and_product_revenue": r"revenue|sales?\b|\bsold\b|turnover|takings|income|brought|earn|made|generat|contribut",
    "sales_difference": r"\bup\b|\bdown\b|more|less|higher|lower|increas|decreas|differ|drop|rose|fell|grew",
    "credit_minus_collected": r"more|than|exceed|gap|differ|minus|net", "owed_over_60_days": r"60|\bold|aged|overdue",
    "debtors_over_60_days": r"60|\bold|aged", "oldest_debt_days": r"oldest", "average_days_to_pay": r"average|to pay",
    "average_sale": r"average", "average_sale_change_pct": r"average",
    "products_without_cost": r"no cost|without|missing|no recorded cost", "units_without_cost": r"no cost|without|missing",
    "estimated_total_cost": r"total|\ball\b|altogether|together|suggested|products", "total_units": r"total|\ball\b|altogether|suggested|products",
}
_OTHER_SALES = r"service|fitment|alignment|average|credit sales?|(?:on|in) credit|discount|tyre and product|product revenue|tyres and products"
FORBID = {
    "sales": _OTHER_SALES + r"|debt|\bow(?:e|es|ed|ing)\b|receiv", "sales_difference": _OTHER_SALES, "sales_change_pct": _OTHER_SALES,
    "invoices": r"units|tyres", "units_sold": r"invoice", "tyre_and_product_revenue": r"\bservices?\b|average|profit|margin",
    "revenue": r"\bcredit\b", "owed_over_60_days": r"largest|biggest|debtor \d|\bwhose\b",
    "service_revenue": r"average|tyre and product", "outstanding": r"\b60\b|\b90\b|\bold(?:er|est)?\b|aged|largest|biggest|debtor \d|\bwhose\b",
    "debtors": r"\b60\b|\b90\b|\bold(?:er|est)?\b|aged", "money_received": r"debtor|\bcard\b|\beft\b|credit",
    "cash": r"receiv|cash flow", "debtor_payments": r"at (?:the )?(?:sale|till)|unpaid|not (?:yet )?paid|credit|\bold\b|aged|\bow(?:e|es|ed|ing)\b",
    "collected_this_month": r"at (?:the )?(?:sale|till)|unpaid|not (?:yet )?paid|credit|\bold\b|aged|\bow(?:e|es|ed|ing)\b", "paid_at_sale": r"debtor|not yet paid|credit", "credit_sales": r"collected|debtor payment",
    "products_in_stock": r"no cost|without|missing", "units_in_stock": r"no cost|without|missing",
    "in_stock": r"reorder|(?<!never )(?<!not )\bsold\b|\border\b", "order_quantity": r"in stock|\bsold\b", "retail_value": r"\bcost\b",
    "value_at_last_cost": r"selling price|retail", "last_cost": r"\bsell|\bpriced\b", "selling_price": r"\bcost\b(?! less)",
}
# An amount called a cost, or money held in stock, can only be one of these; and an order's cost is not the value of
# the stock that is there.
STOCK_VALUES = {"value_at_cost", "value_at_last_cost"}
ORDER_COSTS = {"estimated_cost", "estimated_total_cost"}
COSTS = STOCK_VALUES | ORDER_COSTS | {"last_cost", "latest_cost", "cheapest_cost", "dearest_cost", "question"}
COST_WORDS = re.compile(r"\bt(?:ie[sd]?|ying)\b(?: \w+)? ?up\b|\bat (?:\w+ )?cost\b|\bcosts?\b(?! price)|\bpriced\b", re.I)
COST_LABEL = re.compile(r"\bcosts?(?: value)?(?: (?:of|is|an?|estimated|about))*\s*$", re.I)
OTHER_MONEY = re.compile(r"revenue|sales?\b|turnover|profit|margin|receiv|\bow(?:e|es|ed|ing)\b|debt|\bcash\b|collected|discount", re.I)
HELD_WORDS = re.compile(r"\bt(?:ie[sd]?|ying)\b|\bslow\b|unsold|never sold|\bno (?:\w+ )?sales?\b", re.I)
ORDER_WORDS = re.compile(r"(?<!re)(?<!re-)\border(?:s|ed|ing)?\b|estimated (?:\w+ )?cost|suggest", re.I)
# Whole-shop amounts: beside a product's name they need words that say they cover more than that product.
SHOP_AMOUNTS = STOCK_VALUES | {"estimated_total_cost", "tyre_and_product_revenue", "retail_value"}
SHOP_WORDS = re.compile(r"\bproducts\b|\bslow(?:[- ]moving)? stock\b|\bstock (?:value|investment)\b|\btotal|\ball\b(?!-)|altogether|together|combined|overall", re.I)
OF_THE = re.compile(r"^\s*of (?:the|your)\s*$", re.I)
SEVERAL = re.compile(r"\b(?:\d+|the|these|those|slow|your)(?: [\w-]+)? products\b", re.I)
THIS_TYRE = re.compile(r"\b(?:this|that|the|these|those) tyres?\b", re.I)
TOTALS = {"estimated_total_cost", "total_units", "products_to_order", "value_at_cost", "products", "sales", "units_sold",
          "invoices", "outstanding"}
TOTAL_WORDS = re.compile(r"\btotal|\ball\b(?!-)|altogether|together|combined|overall", re.I)
ESTIMATES = {"order_quantity", "daily_demand", "days_of_stock_left", "products_to_order", "total_units",
             "estimated_cost", "estimated_total_cost", "estimated_gross_profit_on_products", "estimated_margin_pct",
             "margin_pct"}
# Words that clearly name another measure: beside a figure they override the rest of the sentence.
STRONG = re.compile(r"\bsales\b|revenue|turnover|\bow(?:e|es|ed|ing)\b|outstanding|receiv|profit|margin|in stock|"
                    r"reorder|discount|suggested purchases?|\border\b|\bcredit\b|\bservices?\b|average|\bdebt|tyre and product|\bsold\b|invoice", re.I)
DAY_FIELDS = {"safety_stock_days", "days_of_stock_left", "lead_time_days", "cover_days", "days_since_last_sale", "oldest_debt_days",
              "age_days", "average_days_to_pay"}
CHANGES = {"sales_change_pct", "sales_difference", "average_sale_change_pct", "money_received_change_pct", "change_pct"}
SKIP = {"rank", "physical_products", "services_excluded", "paid_debts_counted", "products_with_purchase_history"}

# Why a figure was refused, from the first test to the last (see _described).
RULES = ("count_wording", "measure_wording", "other_measure", "total_not_product", "product", "debtor", "debt_age",
         "earlier_period", "direction", "sales_window", "period")

UP = re.compile(r"\b(?:up|rose|risen|grew|grown|growth|increas\w*|higher|above|more)\b", re.I)
DOWN = re.compile(r"\b(?:down|fell|fallen|drop\w*|decreas\w*|declin\w*|lower|below|less|fewer)\b", re.I)
EARLIER_BEFORE = re.compile(r"(?:compared (?:with|to)|versus|\bvs\.?|against|\bfrom|\bthan)(?:\s+(?:only|just|about|the|previous\w*))*\s*$|\bbase of(?:\s+(?:only|just|about))*\s*$"
                            r"|(?:previous|earlier|prior|same days|comparison (?:period|month|days?))[^,;]*$|\b(?:january|february|march|april|may|june|july|august|september|october|november|"
                            r"december)['’]s(?:\s+(?:only|just))?\s*$", re.I)
# "R 15,000 from 9 invoices": the invoices the amount came from, not an earlier period.
SOURCE_BEFORE = re.compile(r"\bfrom(?:\s+(?:only|just|about))*\s*$", re.I)
SOURCE_AFTER = re.compile(r"\s*(?:\w+\s+)?(?:invoices?|sales?|transactions?)\b", re.I)
IN_STOCK_AFTER = re.compile(r"\s*(?:(?:units?|tyres?)\s+)?(?:in stock|on hand)\b", re.I)
AGAINST = re.compile(r"\bagainst(?:\s+(?:only|just|about|a|its|the))*\s*$", re.I)
EARLIER_AFTER = re.compile(r"previous|\bprior\b|\bbefore\b|earlier|same days|\blast (?:week|month)\b|comparison", re.I)
PERIOD_WORDS = {"today": r"\btoday\b(?!['’]s)", "week": r"\bthis week\b", "month": r"\bthis month\b",
                "last_30": r"\b(?:last|past) (?:30|thirty) days\b|\b30-day\b",
                "last_90": r"\b(?:last|past) (?:90|ninety) days\b|\b90-day\b"}
_NUM = r"\d{1,3}(?:[, ]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
FIGURE = re.compile(rf"(?P<rand>(?<![A-Za-z])R\s?(?P<rv>{_NUM}))(?P<scale>\s?(?:k|m|million|thousand)\b)?"
                    rf"|(?P<pct>(?P<pv>{_NUM})\s?%)"
                    rf"|(?P<plain>(?<![\w/])(?:\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.\d+)?(?![\w/]|-(?!day)))(?P<days>[\s-]days?\b)?", re.I)
# Plan and window wording that holds a number but states no business figure.
PLAN_WORDS = [re.compile(p, re.I) for p in (
    r"^\s*\d{1,2}[.)]\s+",
    r"\b(?:day|days|week|weeks|step|priority)\s+\d{1,2}(?:\s*(?:-|–|to|and|&)\s*\d{1,2})?\b",
    r"\b(?:next|coming|within)\s+\d{1,3}(?:\s|-)(?:day|week|month)s?\b",
    r"\b\d{1,2}-day\s+(?:action\s+|business\s+)?plan\b",
)]
WINDOW = re.compile(r"\b(?:over|than|past)\s+(?:30|60|90)\s+days(?:\s+old)?\b|\b(?:30|60|90)[\s-]days?\b(?!\s+(?:of\s+(?:stock|cover)|left|remaining|old|worth))", re.I)
REFERENCE = re.compile(r"\b(the|these|those|the other)\s+(?:two|three|2|3)\b(?=\s+(?:(?:tyres|products) (?:flagged|listed|marked)\b|suggested products\b|[“\"'‘]?order (?:now|soon)\b|(?:[\w-]+\s+)?(?:products?|models?|brands?)\b|"
                       r"(?:fast|slow|best|strong|unsold)\b|(?:fast|slow|best)-\w+|is\b|are\b|would\b))", re.I)
POINTS = re.compile(r"\b(?:about |by )*(\d{1,2}) (?:percentage )?points\b", re.I)      # quoted from a data note
AGE_BAND = re.compile(r"\b(?:0|31|61)\s?(?:-|–|to)\s?(?:30|60|90)\s+days\b", re.I)
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_MONTH = r"(?P<{}>(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)"
ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
DATE = re.compile(r"\b(?:(?P<d1>\d{1,2})(?:\s?(?:-|–|to)\s?|\s+to\s+))?(?P<d2>\d{1,2})\s+" + _MONTH.format("m") + r"(?:\s+(?P<y>\d{4}))?\b", re.I)
NET = re.compile(r"(?<!not )(?<!not your )(?<!not a )\bnet (?:profit|margin|income)", re.I)
# "Your net profit is not recorded" is true and may stand beside a gross profit figure.
NET_DENIED = re.compile(r"net (?:profit|margin|income)[^.;\d]{0,60}?\b(?:not|cannot|can['’]t|unknown|unavailable)\b|"
                        r"\b(?:not|no|cannot|can['’]t|without|rather than)\b[^.;\d]{0,40}net (?:profit|margin|income)", re.I)
CLAUSE = re.compile(r"[,;:()]|\s[-–—]\s|\b(?:and|but|while|against|versus|vs|with|compared)\b", re.I)
NAME_STOP = {"and", "the", "for", "tyre", "tyres", "service", "services", "size", "brand", "recorded", "not", "item"}


# Counts are all small whole numbers, so the word nearest to a count decides which measure it states, and the noun
# after it ("8 units", "8 products") must fit.
CUES = {
    "order": r"(?<!re)(?<!re-)\border(?:s|ed|ing)?\b|\bbuy(?:ing)?\b|\bpurchas\w+|\brestock\w*|\breplenish\w*|\bsuggest\w*",
    "slow": r"\bnone (?:has |have |was |were )?(?:been )?sold|\b(?:never|not|hasn't|haven't)(?: been)? (?:sold|selling)|\bno (?:\w+ )?sales?\b|\bslow\b|without a sale",
    "sold": r"(?<!never )(?<!not )(?<!not been )(?<!none has )(?<!none have )(?<!none )(?<!no )\b(?:sold|sell|sells|selling|sales?|moved|invoices?|transactions?|jobs?|services|alignments|repairs|fitments|recorded)\b",
    "out": r"\bout of stock\b", "short": r"\b(?:below|short)\b", "reorder": r"\b(?:reorder|minimum)\b",
    "stock": r"\b(?:offer(?:ing)?|clear|move|promot\w+)\b|(?<!out of )(?<!slow )\b(?:in stock|stock of|on hand|left|remain\w*|hold\w*|stock)\b(?! level)",
    # Says that something is held, not whether it sells: of a number of products, the rest of the sentence decides.
    "held": r"(?<!out of )(?<!slow )\bt(?:ie[sd]?|ying) up\b|\bha(?:ve|s)\b(?! (?:not|never|been|sold|had|no)\b)",
    "cost": r"\b(?:no|without|missing)(?: a| any)?(?: recorded| purchase)? cost", "debt": r"\bow(?:e|es|ed|ing)\b|\bdebt\w*",
    "rate": r"\ba day\b|\bper day\b|\bdaily\b",
}
CUES = {k: re.compile(v, re.I) for k, v in CUES.items()}
COUNT_CUE = {"order_quantity": {"order"}, "total_units": {"order"}, "products_to_order": {"order"},
             "units_sold": {"sold"}, "units": {"sold"}, "sold_last_30_days": {"sold"}, "sold_last_90_days": {"sold"},
             "invoices": {"sold"}, "in_stock": {"stock", "slow", "held"}, "units_in_stock": {"stock", "held"}, "products_in_stock": {"stock", "held"},
             "reorder_level": {"reorder"}, "below_reorder_level": {"short", "reorder"}, "at_reorder_level": {"reorder"},
             "shortage": {"short"}, "out_of_stock": {"out"}, "products_without_cost": {"cost"}, "units_without_cost": {"cost"},
             "debtors": {"debt"}, "debtors_over_60_days": {"debt"}, "products": {"slow"}, "daily_demand": {"rate"}}
PRODUCT_COUNTS = {"products_to_order", "products_in_stock", "below_reorder_level", "at_reorder_level", "out_of_stock",
                  "products_without_cost", "products"}
NOUN = re.compile(r"\b(?:(?P<product>(?:tyre )?products?(?!\s+(?:units?|tyres?)\b)|product lines?|lines?|models?)|(?P<unit>units?|tyres?)|"
                  r"(?P<invoice>invoices?|sales?|transactions?)|(?P<debtor>debtors?|customers?|accounts?|people|debts?))\b", re.I)
_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
_WORD = rf"(?:(?:{'|'.join(_TENS)})(?:[\s-](?:{'|'.join(_ONES[1:10])}))?|{'|'.join(_ONES[2:] + _ONES[:1])}|(?:a |one )?hundred|(?:half )?a dozen|dozens?)"
# Quantities written in words are figures too. Only the structure of an answer ("three problems", "two best
# sellers") is left as words; "one" counts only where it states a quantity ("one unit", "only one left").
WORD_COUNT = re.compile(
    rf"\b({_WORD})\b(?!\s+(?:\w+\s+)?(?:strengths?|weaknesses|problems?|things|steps|priorities|actions|areas|ways|points|reasons|"
    r"issues|risks|parts|moves|jobs to do|best|biggest|main|top|strongest|weakest|fastest|slowest|key|urgent|sellers)\b)"
    r"|\b(one)(?=\s+(?:units?|tyres?|products?|invoices?|sales?|debtors?|customers?|days?|in stock|left|sold)\b)"
    r"|(?:(?<=\bhave )|(?<=\bhold )|(?<=\bonly )|(?<=\border )|(?<=\bbuy )|(?<=\bsold )|(?<=level of )|(?<=: ))(one)\b(?! of\b)", re.I)


def _digits(m):
    word = next(g for g in m.groups() if g).lower()
    if "hundred" in word:
        return "100"
    if "dozen" in word:
        return "6" if "half" in word else "12"
    parts = re.split(r"[\s-]", word)
    return str(sum(_TENS.get(p, _ONES.index(p) if p in _ONES else 0) for p in parts))


@dataclass(frozen=True)
class Fact:
    field: str
    kind: str              # rand, pct, days, count
    value: Decimal
    owner: str = ""        # the product, size, brand or service the figure belongs to
    period: str = ""
    previous: bool = False
    members: tuple = ()    # for a total: every product it covers, when the data lists them all
    code: str = ""         # tells products with the same name apart
    needs: str = ""        # extra wording that ties the figure to its row (a debt's age band or debtor number)


def _decimal(text):
    try:
        return Decimal(re.sub(r"[, ]", "", str(text)))
    except InvalidOperation:
        return None


def _fact(field, value, owner, period):
    if field in SKIP or value is None or isinstance(value, bool):
        return None
    previous = field.startswith("previous_")
    name = field[len("previous_"):] if previous else field
    name = "last_cost" if previous and name == "cost" else name
    if name not in MEANING:
        return None
    if isinstance(value, str):
        m = re.fullmatch(r"(-?)R (\d[\d,]*\.\d{2})", value)
        if not m:
            return None
        number = _decimal(m.group(2))
        return Fact(name, "rand", -number if m.group(1) else number, owner, period, previous)
    if name.startswith("sold_last_"):          # these have their own window, whatever period the tool was asked for
        period = "last_30" if "30" in name else "last_90"
    kind = "pct" if name.endswith("_pct") else "days" if name in DAY_FIELDS else "count"
    return Fact(name, kind, Decimal(str(value)), owner, period, previous)


def _words(name):
    text = TYRE_SIZE.sub(" ", name)
    words = {w.lower() for w in re.findall(r"[A-Za-z][\w-]{2,}", text)} - NAME_STOP
    return words | {re.sub(r"\s+", "", s).lower() for s in TYRE_SIZE.findall(name)}


def product_words(name):
    """_words() without number words: "zero in stock" does not name the P Zero."""
    return _words(name) - set(_ONES)


@dataclass(frozen=True)
class Place:
    """Where a figure stands: its clause, the words touching it, and the rest of the sentence."""
    clause: str
    before: str
    after: str
    earlier: str
    later: str
    text: str
    context: str
    since: str             # everything after the previous figure, across clauses
    prior: object = None   # the fact the previous figure was matched to

    def nearest(self, find, context_first=False):
        """The first non-empty find() going from the clause back through the sentence, then forward, then context
        (or context, then forward: "it", "the suggested three" continue the product named just before)."""
        back = [c for c in CLAUSE.split(self.earlier) if c][::-1]
        for part in [self.clause] + back + ([self.context, self.later] if context_first else [self.later, self.context]):
            hit = find(part)
            if hit:
                return hit
        return None


class FigureCheck:
    def __init__(self, results, identifiers=(), question=""):
        self.facts, self.owners, self.failure = [], {}, {}
        self.services = {str(x.get("item")) for r in results if (r.get("arguments") or {}).get("by") == "service"
                         for x in r["data"].get("items") or []}
        self.dates = set(ISO.findall(str([r["data"] for r in results])))
        self.points = set(re.findall(r"(\d{1,2}) points", str([r.get("notes") for r in results])))
        names = set(identifiers)
        for r in results:
            period = (r.get("arguments") or {}).get("period", "")
            rows = [x for x in r["data"].get("items") or [] if x.get("product")]
            listed = r["data"].get("products", r["data"].get("products_to_order"))
            members = tuple(x["product"] for x in rows) if rows and listed == len(rows) else ()
            for field, value in r["data"].items():
                if not isinstance(value, list):
                    fact = _fact(field, value, "", "month" if field.endswith("_this_month") else period)
                    self._add(replace(fact, members=members) if fact and field in TOTALS else fact)
                    continue
                for row in value:
                    if not isinstance(row, dict):
                        continue
                    owner = str(row.get("product") or row.get("item") or "")
                    if owner:
                        self.owners[owner] = _words(owner) | {str(row.get("code") or "").lower()} - {""}
                        if owner.startswith("("):          # "(size not recorded)"
                            self.owners[owner] = {"unrecorded"}
                    needs = ""
                    if row.get("debtor"):
                        needs = row["debtor"]
                    elif field == "age_buckets":
                        low = re.search(r"\d+", str(row.get("age")))
                        needs = r"\bover 90\b" if "Over" in str(row.get("age")) else rf"\b{low.group(0) if low else '-'}\s?(?:-|–|to)"
                    for f, v in row.items():
                        fact = _fact(f, v, owner, period)
                        fact = replace(fact, code=str(row.get("code") or "")) if fact else None
                        self._add(replace(fact, needs=needs) if fact and needs else fact)
                    if row.get("reorder_level") and isinstance(row.get("in_stock"), (int, float)):
                        short = row["reorder_level"] - row["in_stock"]
                        if short > 0:
                            self._add(Fact("shortage", "count", Decimal(str(short)), owner, code=str(row.get("code") or "")))
        for m in FIGURE.finditer(str(question)):
            if m.group("rand") and not m.group("scale"):
                self._add(Fact("question", "rand", _decimal(m.group("rv"))))
        # A model may shorten a name ("PremiumContact 6", "Turanza T005"); those digits are not figures either.
        for name in list(names):
            bare = TYRE_SIZE.sub(" ", name)
            names.update(re.findall(r"\b[A-Za-z]{3,}\s\d{1,2}\b", bare))
            names.update(re.findall(rf"\b\w+\s(?:{'|'.join(_ONES)})\b", bare, re.I))          # "P Zero"
            names.update(w for w in re.findall(r"[\w-]+", bare) if re.search(r"[A-Za-z]", w) and re.search(r"\d", w))
        # With a single debtor, "the debt" can only be that one, however it is described.
        self.one_debtor = any(f.field == "debtors" and f.value == 1 for f in self.facts)
        self.names = sorted(names, key=len, reverse=True)

    def _add(self, fact):
        if fact is not None:
            self.facts.append(fact)

    @staticmethod
    def found_words(text):
        """The name words and tyre sizes in a text, in the form _words() gives them."""
        return (set(re.findall(r"[a-z][\w-]{2,}", text.lower()))
                | {re.sub(r"\s+", "", x).lower() for x in TYRE_SIZE.findall(text)})

    def _mentions(self, owner, text):
        """Whether text uses a word that only this product's name has."""
        others = set().union(*(w for o, w in self.owners.items() if o != owner))
        return bool((self.owners.get(owner, set()) - others) & self.found_words(text))

    def _known_date(self, m):
        """Blank out a date only when it is a start or end date in the data."""
        text = m.group(0)
        if ISO.fullmatch(text):
            known = text in self.dates
        else:
            month = MONTHS[m.group("m")[:3].lower()]
            days = [int(d) for d in (m.group("d1"), m.group("d2")) if d]
            known = all(any(int(x[8:]) == d and int(x[5:7]) == month and (not m.group("y") or x[:4] == m.group("y"))
                            for x in self.dates) for d in days)
        return " " * len(text) if known else text

    def _named(self, text):
        """The products a piece of text is about: those sharing the most name words with it."""
        found = self.found_words(re.sub("not recorded", "unrecorded", text, flags=re.I))
        scores = {owner: len(words & found) for owner, words in self.owners.items()}
        best = max(scores.values(), default=0)
        return {o for o, s in scores.items() if s == best} if best else set()

    def check(self, text, context=""):
        """(ok, estimate): whether every figure in one sentence is proven, and whether any is an estimate.

        `context` is the text just before it (heading or previous sentence), used only to know which product or
        measure a short sentence continues.
        """
        self.failure = {}
        text = re.sub(r"(\d)\s?per\s?cent\b", r"\1%", text, flags=re.I)
        text = re.sub(r"(\d) estimated days\b", r"\1 days", text, flags=re.I)
        text = re.sub(r"\bsets? of (?:four|4)\b", "set", text, flags=re.I)
        text = re.sub(r"\b4x4\b", "off-road", text, flags=re.I)
        text = re.sub(r"\b(\d+)-(unit|tyre|product)\b", r"\1 \2", text, flags=re.I)
        text = POINTS.sub(lambda m: "points" if m.group(1) in self.points else m.group(0), text)
        # "these two products" points back at products already named; it states no quantity of any one product.
        text = REFERENCE.sub(lambda m: m.group(1) if not self._named(text[m.end():m.end() + 40].split(",")[0]) else m.group(0), text)
        spans = [m.span() for name in self.names for m in re.finditer(re.escape(name), text, re.I)]     # "P Zero"
        text = WORD_COUNT.sub(lambda m: m.group(0) if any(a <= m.start() < b for a, b in spans) else _digits(m), text)
        blank = lambda m: " " * len(m.group(0))
        masked = text
        for name in self.names:
            masked = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", blank, masked, flags=re.I)
        for pattern in PLAN_WORDS + [AGE_BAND, WINDOW]:
            masked = pattern.sub(blank, masked)
        masked = DATE.sub(self._known_date, ISO.sub(self._known_date, masked))
        estimate, rest = False, masked
        cuts = [0] + [p for m in CLAUSE.finditer(masked) if not re.fullmatch(r",", m.group(0))
                      or not masked[m.end():m.end() + 1].isdigit() for p in (m.start(),)] + [len(masked)]
        found = list(FIGURE.finditer(masked))
        if found and NET.search(text) and not NET_DENIED.search(text):
            self.failure = {"rule": "net_profit", "measure": ""}
            return False, False        # AutoStack holds no expenses, so no net profit figure can be right
        prior, rows = None, {}
        for i, m in enumerate(found):
            start = max(c for c in cuts if c <= m.start())
            end = min((c for c in cuts if c >= m.end()), default=len(masked))
            if m.group("plain") and re.fullmatch(r"\s*(?:\w+\s+)?products?\s*", text[m.end():end], re.I) and text[end:end + 5].lower() == "with ":
                end = min((c for c in cuts if c > end), default=len(masked))       # "18 products with no sale": one phrase
            if NET.search(text[start:end]):
                self.failure = {"rule": "net_profit", "measure": ""}
                return False, False
            before = text[max(start, found[i - 1].end() if i else 0):m.start()]
            after = text[m.end():min(end, found[i + 1].start() if i + 1 < len(found) else len(text))]
            facts = self._match(m, Place(text[start:end], before, after, text[:start], text[end:], text, context,
                                         text[found[i - 1].end() if i else 0:m.start()], prior))
            if not facts:
                return False, False
            fact = prior = facts[0]
            # Two products may share a name: the figures of one sentence must fit the same one of them.
            codes = {f.code for f in facts if f.owner == fact.owner}
            if fact.owner and "" not in codes:
                rows[fact.owner] = rows.get(fact.owner, codes) & codes
                if not rows[fact.owner]:
                    self.failure = {"rule": "same_name_products", "measure": fact.field}
                    return False, False
            estimate = estimate or fact.field in ESTIMATES
            rest = rest[:m.start()] + blank(m) + rest[m.end():]
        if re.search(r"[£$€%\d]|\b(?:rand|rands|zar|cents|dollars|percent)\b", rest, re.I):
            self.failure = {"rule": "unread_number", "measure": ""}
            return False, False
        return True, estimate

    def _match(self, m, place):
        """Every calculated value that proves this figure; when none does, self.failure says why."""
        if m.group("scale"):
            self.failure = {"rule": "rounded_amount", "measure": "rand"}
            return []
        if m.group("rand"):
            kind, value = "rand", _decimal(m.group("rv"))
        elif m.group("pct"):
            kind, value = "pct", _decimal(m.group("pv"))
        else:
            kind, value = ("days" if m.group("days") else "count"), _decimal(m.group("plain"))
        failed, proven = [], []
        for fact in self.facts:
            target = abs(fact.value)
            if fact.kind != kind or value is None:
                continue
            if value != target and not (kind in ("rand", "pct") and value == value.to_integral_value()
                                        and value == target.quantize(Decimal(1), ROUND_HALF_UP)):
                continue
            rule = self._described(fact, place)
            if not rule:
                proven.append(fact)
                continue
            failed.append((RULES.index(rule), rule, fact.field))
        if proven:
            return proven
        # The fact that came closest explains the rejection best.
        self.failure = {"rule": max(failed)[1], "measure": max(failed)[2]} if failed else {"rule": "value_not_found", "measure": kind}
        return []

    def _counts(self, fact, place):
        """Whether a count's nearest cue word and its noun both belong to this measure."""
        noun = NOUN.search(place.after)
        if noun:
            unit = fact.field not in PRODUCT_COUNTS and fact.field not in ("invoices", "debtors", "debtors_over_60_days")
            if ((noun.group("product") and fact.field not in PRODUCT_COUNTS) or (noun.group("unit") and not unit)
                    or (noun.group("debtor") and not fact.field.startswith("debtors"))
                    or (noun.group("invoice") and place.after[:noun.start()].strip() == "" and fact.field != "invoices")):
                return False
        # "5 products to order" must say products: 5 is not how many of one product to order.
        if fact.field in PRODUCT_COUNTS and not re.search(r"\bproducts?\b|\blines?\b", place.clause + " " + place.earlier, re.I):
            return False
        if self._against_level(place):
            return fact.field == "reorder_level"       # "below its reorder level with 2 in stock against 5"
        cues = CUES
        if fact.field in PRODUCT_COUNTS and any(p.search(place.text) for c, p in CUES.items() if c != "held"):
            cues = {c: p for c, p in CUES.items() if c != "held"}
        near = [(len(place.before) - m.end(), c) for c, p in cues.items() for m in p.finditer(place.before)]
        counted = re.match(r"\s*(?:units?|tyres?)?\s*", place.after).end()         # "38 units sold": sold is adjacent
        near += [(max(0, m.start() - counted), c) for c, p in cues.items() for m in p.finditer(place.after)]
        if not near:
            # A bare count ("Sold: 38") takes the last cue of the nearest clause that has one.
            near = place.nearest(lambda part: [(-m.end(), c) for c, p in cues.items() for m in p.finditer(part)]) or []
        return bool(near) and min(near)[1] in COUNT_CUE.get(fact.field, ())

    @staticmethod
    def _against_level(place):
        return bool(AGAINST.search(place.since) and not re.search(r"\w", place.after) and CUES["reorder"].search(place.text))

    def _described(self, fact, place):
        """The rule a fact fails at this place, or "" when its wording proves it. Rules are named in RULES order."""
        clause, text = place.clause, place.text
        near = place.before + " " + place.after        # nothing beyond the neighbouring figures
        if fact.kind == "count" and not self._counts(fact, place):
            return "count_wording"
        words = re.compile(MEANING[fact.field], re.I)
        # The label is the figure's own clause, or for a bare figure ("Sales: R 100") the nearest one naming a measure.
        label = place.nearest(lambda part: part if STRONG.search(part) or words.search(part) else None) or ""
        if fact.field == "reorder_level" and self._against_level(place):
            label = place.text
        if not words.search(label):
            return "measure_wording"
        if fact.field in REQUIRE and not (self.one_debtor and fact.field == "oldest_debt_days") and not re.search(REQUIRE[fact.field], label + " " + clause, re.I):
            return "measure_wording"
        if fact.field in ("owed_over_60_days", "debtors_over_60_days") and re.search(r"\b(?:30|90)\b", clause):
            return "debt_age"
        if fact.field == "in_stock" and IN_STOCK_AFTER.match(place.after):
            near, label = place.before, clause          # "5 in stock, at its reorder level": the 5 says what it is
        if fact.field in FORBID and re.search(FORBID[fact.field], near if label == clause else near + " " + label, re.I):
            return "other_measure"
        if fact.kind == "rand":
            costs = COST_WORDS.search(near)
            if costs and fact.field not in COSTS and not (fact.field in ("selling_price", "retail_value") and "priced" in near.lower()) and not OTHER_MONEY.search(
                    place.before if COST_LABEL.search(place.before) else near):
                return "other_measure"
            if (fact.field in ORDER_COSTS and HELD_WORDS.search(near)) or (fact.field in STOCK_VALUES and ORDER_WORDS.search(near)):
                return "other_measure"
            if OF_THE.search(place.after) and fact.field == "sales" or OF_THE.search(place.since) and fact.field.startswith("credit_sales"):
                return "other_measure"             # "R 1,500 of the R 10,900 sales was credit": the part, then the whole
        if fact.field == "owed_over_60_days" and TOTAL_WORDS.search(place.before):
            return "debt_age"
        if fact.owner and TOTAL_WORDS.search(label):
            return "total_not_product"
        if fact.owner and fact.field == "value_at_cost":
            joined = re.match(r"(?:\([^)]*\)\s*)?and\s+([^,;.:(]*)", place.later, re.I)       # "R 100 is tied up in the A and the B"
            joined = joined and self._named(place.after) and not re.search(r"\b(?:has|have|had|is|are|was|ties?|sold)\b", joined.group(1)) \
                and self._named(joined.group(1)) - {fact.owner}
            if joined or SEVERAL.search(clause):
                return "total_not_product"
        if not fact.owner and fact.field in SHOP_AMOUNTS and not SHOP_WORDS.search(clause) and self._named(text) and not (
                fact.members and all(self._mentions(o, text) for o in fact.members) and not self._named(place.before)):
            return "total_not_product"
        if fact.owner in self.services or fact.field == "service_revenue":
            said = [m.end() for m in THIS_TYRE.finditer(place.earlier + place.before)]
            if said and not re.search(r"service|fitment|alignment", (place.earlier + place.before)[said[-1]:], re.I) and not (
                    fact.owner and self._mentions(fact.owner, (place.earlier + place.before)[said[-1]:])):
                return "product"
        if fact.owner and fact.field == "days_since_last_sale" and re.search(r"\bthe other\b", text, re.I) and not self._named(text):
            pass                                   # "one has never sold and the other had no sale for 120 days"
        elif fact.owner:
            if fact.owner not in (place.nearest(self._named, context_first=True) or ()):
                return "product"
        elif fact.members and all(self._mentions(o, text) for o in fact.members):
            pass                                   # "R 20,300 is tied up in the BFGoodrich and the Pirelli": all of them
        elif fact.field in TOTALS and self._named(clause) and not TOTAL_WORDS.search(clause):
            return "product"
        elif fact.field in ("units_sold", "total_units") and self._named(place.earlier) and not TOTAL_WORDS.search(clause):
            return "product"
        if fact.needs.startswith("Debtor "):
            if re.search(r"\bdebtors\b", text, re.I) and not re.search(r"\b(?:largest|biggest|highest)\b(?! (?:\w+ )?debtors)|\bdebtor \d", text, re.I):
                return "debtor"                    # several debtors: one debtor's balance is not their total
            said = place.nearest(lambda part: re.findall(r"\bdebtor (\d+)\b", part, re.I))
            number = fact.needs[7:]
            if said:
                if said[-1] != number:
                    return "debtor"
            elif not (number == "1" and re.search(r"largest|biggest|highest", text + place.context, re.I)):
                return "debtor"
        elif fact.needs and not re.search(fact.needs, clause, re.I):
            return "debt_age"
        earlier = bool(EARLIER_BEFORE.search(place.since) or EARLIER_AFTER.search(
            re.sub(r"\blast month\b", "", place.after, flags=re.I) if fact.period == "last_month" else place.after))
        if fact.kind == "count" and place.prior and place.prior.kind == "rand" and SOURCE_BEFORE.search(place.since) and SOURCE_AFTER.match(place.after):
            earlier = place.prior.previous          # the count is of the same period as the amount it explains
        if fact.field not in CHANGES and fact.previous != earlier:
            if fact.previous or any(f.previous and f.field == fact.field for f in self.facts):
                return "earlier_period"
        if fact.field in CHANGES:
            up, down = UP.search(clause) or UP.search(text), DOWN.search(clause) or DOWN.search(text)
            if (fact.value < 0 and up and not down) or (fact.value > 0 and down and not up):
                return "direction"
        if fact.field == "sold_last_30_days" and re.search(r"\b90[\s-]day", text) and not re.search(r"\b30[\s-]day|month", text):
            return "sales_window"
        if fact.field == "sold_last_90_days" and not re.search(r"\b90[\s-]day|three months", text + " " + place.context):
            return "sales_window"
        if fact.period and not fact.previous:
            said = {k for k, p in PERIOD_WORDS.items() if re.search(p, text, re.I)}
            if said and fact.period not in said:
                return "period"
        return ""
