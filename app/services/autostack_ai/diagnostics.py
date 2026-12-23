"""Why statements were left out of an AI answer, so that a wrongly refused one can be traced.

What is kept for each removed statement: the part of the answer, the check and rule that refused it, the measure
and the sentence's shape. The shape holds only words from the fixed list below; every other word (product,
customer and supplier names, anything unknown) becomes [..] and every number becomes #. So no amount, name,
contact detail or credential can be stored.

The records live in the shop's own database, in the AI cache table, and are never sent to the browser or the AI
provider. They expire after 30 days and only the newest 50 answers are kept (store.record_removed).
"""
import re

MAX_STATEMENTS = 12
MAX_WORDS = 40
VOCABULARY = frozenset("""
a about above account accounts across after against ago all alone also although altogether an and any are as at average balance base be because
been before below best between both brought but buy buying by came can cannot card cash clear collect collected comes compared comparison
confirm consider cost costs could cover covers credit customer customers daily day days debt debtor debtors debts decrease decreased demand
did discount do does down drop dropped due each earlier earned earning eft enough estimate estimated every exceed exceeded fell few fewer first
five for four from gap generated grew gross growth had half has have held high higher highest hold holding however in including income
increase increased insufficient into invoice invoices is it its item items just largest last lead least left less level like loss low lower
lowest made margin margins may means minimum minus money month monthly months more most moving much net never new next no none normal not
nothing now of offer old older oldest on one only or order ordered ordering orders other out outstanding over overdue owe owed owes owing own
paid past pay payment payments per percent performance period point points previous price priced prices prior problem product products profit purchase
purchased rate received recent recorded remain remaining reorder repaid replenish restock revenue rose run safety sale sales same second
sell seller sellers selling sells service services share short should since six slow small so sold some soon still stock strong suggested
supplier suppliers ten than that the their them then there these they third this those three tied ties time times to today together top
total turnover two tying tyre tyres under unit units unpaid up urgent value versus very wait was week weeks well were when which while with
within without worth year you your
""".split())
_TOKEN = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?|\d[\d,.]*\d|\d|[%.,;:()+-]")


def shape(sentence):
    """The sentence with every figure as # and every word outside the vocabulary as [..]."""
    text = re.sub(r"\S*(?:@|://|www\.)\S*|\b(?=\w*[A-Za-z])(?=\w*\d)\w+(?:[-_/]\w+)*", " ZZZ ", str(sentence or "").replace("R ", " "))
    out = []
    for token in _TOKEN.findall(text)[:MAX_WORDS]:
        part = "#" if token[0].isdigit() else token.lower() if token.lower() in VOCABULARY else token if not token[0].isalpha() else "[..]"
        if part != "[..]" or out[-1:] != ["[..]"]:
            out.append(part)
    return " ".join(out)


def entry(part, check, sentence, failure=None):
    failure = failure or {}
    return {"part": part, "check": check, "rule": failure.get("rule", check), "measure": failure.get("measure", ""),
            "shape": shape(sentence)}
