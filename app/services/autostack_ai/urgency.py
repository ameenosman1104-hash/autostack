"""Keep the AI's purchasing advice in line with the calculated urgency (metrics.purchase_urgency).

The model explains; it does not decide. A sentence is removed when it
- recommends buying, or calls urgent, a product that can wait or has too little sales evidence;
- tells the owner to wait with, or not buy, a product calculated as Order now or Order soon;
- calls an "Order soon" product urgent, or an "Order now" product merely "soon";
- says the owner can or cannot afford something: AutoStack does not know the bank balance.
A lead time that is AutoStack's default and not the supplier's own is labelled as an estimate.
"""
import re

from .metrics import CAN_WAIT, ORDER_NOW, ORDER_SOON

_VERB = r"(?:re-?order|order|buy|restock|replenish|purchase|stock up on|top up)"
_ING = r"(?:re-?ordering|ordering|buying|restocking|replenishing|purchasing)"
# Who buys from the shop is not a purchasing decision, and "in order to" is not an order.
_NOT_ADVICE = re.compile(r"\b(?:customers?|buyers?|people|drivers|anyone|those)\s+(?:\w+\s+){0,3}(?:buy|buying|order|ordering|purchas\w+)\b"
                         r"|\bin order\b|\bpurchase (?:cost|price)s?\b|\bwhen (?:they|customers) (?:buy|order)\b", re.I)
_NEGATIVE = re.compile(
    rf"\b(?:do not|don['’]t|not|never|no need to|avoid|stop|pause|hold off(?: on)?|delay|postpone|skip|without|instead of|rather than|against)\s+"
    rf"(?:\w+\s+){{0,3}}?(?:{_VERB}|{_ING}|orders?)\b(?! until)", re.I)
_HOLD = re.compile(r"\b(?:hold off|not yet|do not order yet)\b", re.I)
_CAN_WAIT = re.compile(r"\bcan (?:safely )?wait\b|\bno (?:rush|hurry)\b|\bcould wait\b", re.I)
_NOT_URGENT = re.compile(r"\b(?:not|isn['’]t|nor|no|than|never)\s+(?:an?\s+|yet\s+|currently\s+|as\s+)*(?:urgent\w*|immediate\w*|critical)\b", re.I)
_URGENT = re.compile(rf"\burgent(?:ly)?\b|\bcritical\b|\bimmediate(?:ly)?\b|\bstraight away\b|\bright away\b|\bas soon as possible\b|"
                     rf"\b{_VERB}\b[^.;]*\b(?:now|today)\b", re.I)
_SOON = re.compile(rf"\border soon\b|\b{_VERB}\b[^.;]*\bsoon\b(?! as)", re.I)
_BUY = re.compile(rf"(?:^|[:,;–—-]\s*|\b(?:should|must|then|and|first|to|can|now|also|next|please|would|I['’]d|only)\s+){_VERB}\b(?!\s+(?:cost|price|level|quantity|is|can|was))"
                  rf"|\b(?:recommend|suggest|consider|prioriti[sz]e|start|worth|keep)\s+{_ING}\b|\bprioriti[sz]e\b|\bsuggested\s+(?:order|purchase|\d+)|\bneeds? (?:re-?ordering|restocking|replenishing)", re.I)
_CARRIED = re.compile(r"\b(?:(now)|soon)\W*$", re.I)       # "Order the A now, and the B soon."
_PURCHASING = re.compile(rf"\b(?:{_VERB}s?|{_ING}|stock|stockout|replenishment|purchases?)\b", re.I)
_PART = re.compile(r"[;:]\s|,\s+(?=(?:but|while|whereas|although|though|and|so|then)\b)|(?<=\bnow)\s+(?=(?:and|then)\b)|(?<=\bsoon)\s+(?=(?:and|then)\b)|\s[–—-]\s|\b(?:but|while|whereas|although|though)\b", re.I)

_AFFORD = re.compile(
    r"\b(?:you|the shop|your shop|your business|your cash|cash flow)\b[^.;]{0,30}\bafford|\baffordable\b|"
    r"\b(?:enough|sufficient|plenty of|insufficient|not enough)\s+(?:available\s+)?(?:cash|money|funds)\b|"
    r"\b(?:cash|money|funds)\b[^.;]{0,25}\b(?:is|are) (?:available|sufficient|enough)\b|\byour (?:bank|cash) balance (?:is|stands|of)\b", re.I)
_UNKNOWN = re.compile(r"\b(?:if|whether|how much|unless|once|until|confirm\w*|check\w*|make sure|ensure|before|when|depends?|"
                      r"unknown|not (?:recorded|known|show|prove|proof|mean|say|tell|confirm|available in)|"
                      r"(?:cannot|can['’]t|can not|could not|unable to|does not|doesn['’]t|do not|don['’]t|did not)\s+(?:\w+\s+)?"
                      r"(?:tell|say|confirm|know|determine|show|see|assess|prove|answer|judge|establish|assume))\b", re.I)
_LEAD = re.compile(r"\blead[- ]times?\b|\bdelivery (?:time|takes)\b", re.I)
_LABELLED = re.compile(r"estimat\w* (?:default )?(?:supplier |delivery )?lead|default|assum\w+|lead[- ]time estimate|estimated \d+[- ]day", re.I)


def says_affordable(sentence):
    """Whether a sentence states what the owner can or cannot pay for."""
    m = _AFFORD.search(sentence)
    return bool(m) and not _UNKNOWN.search(sentence)


class UrgencyCheck:
    """`status`: product name -> calculated urgency. `listed`: the products the model was given.
    `default_lead`: those whose lead time is AutoStack's default."""

    def __init__(self, status, listed=(), default_lead=(), named=None):
        self.status, self.listed, self.default_lead = dict(status or {}), set(listed), set(default_lead)
        self.words = {name: named(name) for name in self.status} if named else {}

    def _products(self, text, find):
        """Products a piece of text names: every listed product with a word of its own, else the best matches."""
        found = find(text)
        if not found:
            return set()
        listed = {n: self.words[n] for n in self.listed if n in self.words}
        hits = set()
        for name, words in listed.items():
            others = set().union(*(w for n, w in listed.items() if n != name)) if len(listed) > 1 else set()
            if (words - others) & found:
                hits.add(name)
        if hits:
            return hits
        for pool in (listed, self.words):
            scores = {n: len(w & found) for n, w in pool.items()}
            best = max(scores.values(), default=0)
            if best >= (1 if pool is listed else 2):
                return {n for n, s in scores.items() if s == best}
        return set()

    @staticmethod
    def claims(part):
        """What a piece of text says about purchasing: a set of buy, urgent, soon, wait, avoid."""
        text = _NOT_ADVICE.sub(" ", part)
        said = set()
        if _CAN_WAIT.search(text):
            said.add("wait")
        if _NEGATIVE.search(text) or _HOLD.search(text):
            said.add("avoid")
        if _NOT_URGENT.search(text):
            said.add("not urgent")
        rest = _NOT_URGENT.sub(" ", _NEGATIVE.sub(" ", text))
        if "avoid" not in said and _PURCHASING.search(rest) and _URGENT.search(rest) or re.search(r"\b(?:is|are) (?:most |very )?urgent\b", rest, re.I):
            said.add("urgent")
        if _SOON.search(rest):
            said.add("soon")
        if _BUY.search(rest) and "avoid" not in said:
            said.add("buy")
        return said

    @staticmethod
    def _conflict(status, said):
        if status == ORDER_NOW:
            return bool(said & {"wait", "avoid", "not urgent"}) or ("soon" in said and "urgent" not in said)
        if status == ORDER_SOON:
            return bool(said & {"wait", "avoid", "urgent"})
        if status == CAN_WAIT:
            return bool(said & {"buy", "urgent", "soon"})
        return bool(said & {"buy", "urgent", "soon", "wait"})

    def check(self, sentence, context, find):
        """False when a sentence contradicts the calculated urgency or claims to know what the owner can afford."""
        if says_affordable(sentence):
            return False
        if not self.status:
            return True
        cuts = [m.span() for m in _PART.finditer(sentence)]
        bounds = list(zip([0] + [end for _s, end in cuts], [start for start, _e in cuts] + [len(sentence)]))
        parts = [sentence[a:b] for a, b in bounds]
        leads = [sentence[b:b + 1] == ":" for _a, b in bounds]
        named = [self._products(p, find) for p in parts]
        about = self._products(context, find) if context else set()
        ordering = False
        for i, part in enumerate(parts):
            said = self.claims(part)
            carried = _CARRIED.search(part) if ordering and not said else None
            if carried:
                said = {"urgent" if carried.group(1) else "soon"}
            ordering = ordering or bool(said & {"buy", "urgent", "soon"})
            if not said:
                about = named[i] or about
                continue
            # "Order now: Continental" speaks of the product after the colon, "it can wait" of the one just before.
            products = named[i] or (leads[i] and named[i + 1]) or about
            about = named[i] or about
            if products:
                clash = [self._conflict(self.status[p], said) for p in products]
                if any(clash) if products & self.listed else all(clash):
                    return False
            elif said & {"urgent", "buy", "soon"}:
                wanted = {ORDER_NOW} if "urgent" in said else {ORDER_NOW, ORDER_SOON}
                if not wanted & set(self.status.values()):
                    return False           # nothing in the shop needs that
        return True

    def heading_for(self, heading, text, find):
        """None when a point may stand under its heading, else the heading it belongs under: an "Order now" product
        listed under "Stop buying" would read as the opposite of its own sentence."""
        said = self.claims(heading)
        products = self._products(text, find) & self.listed
        if not said or not products or not self.claims(text):
            return None
        statuses = {self.status[p] for p in products}
        if len(statuses) > 1 or not self._conflict(next(iter(statuses)), said):
            return None
        return {ORDER_NOW: "Order now", ORDER_SOON: "Order soon", CAN_WAIT: "Can wait"}.get(next(iter(statuses)), "Do not buy more for now")

    def label(self, sentence, context, find):
        """Mark a lead time that is only AutoStack's default."""
        if not self.default_lead or not _LEAD.search(sentence) or _LABELLED.search(sentence):
            return sentence
        products = self._products(sentence, find) or self._products(context, find)
        if products and not products & self.default_lead:
            return sentence
        if not products and self.listed - self.default_lead:
            return sentence
        end = sentence[-1] if sentence[-1:] in ".!?" else ""
        return (sentence[:-1] if end else sentence) + " (this lead time is an estimated default)" + (end or "")

