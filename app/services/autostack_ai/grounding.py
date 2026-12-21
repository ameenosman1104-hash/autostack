"""Keep the AI's product, brand, tyre size and supplier names tied to the shop's own catalogue.

The number check cannot catch a wrong name ("Roadstone Eurostone" for the Roadstone Eurovis), so each statement
is also compared with the names the shop actually holds (products, brands, patterns, sizes, codes, suppliers):
- a misspelt catalogue word ("Bridgestine", "Pirrelli") is corrected to the catalogue's spelling;
- a tyre size the shop does not stock or sell is treated as invented and the statement is removed;
- a known brand followed by a model name the shop does not hold ("Roadstone Eurostone") is removed.
Anything else is left alone, so ordinary advice is never filtered for using words outside the catalogue.
Product links and chips under an answer use the verified catalogue names from the product codes, never
model-written names.
"""
import difflib
import re

TYRE_SIZE = re.compile(r"\b\d{3}/\d{2}\s?Z?R\s?\d{2}(?:\.\d)?\b|\b\d{2}x\d{1,2}(?:\.\d{1,2})?R\d{2}\b", re.IGNORECASE)
WORD = re.compile(r"[A-Za-z][A-Za-z0-9'-]*")
# Words that may follow a brand without being a model name ("Continental tyres", "Pirelli stock").
FOLLOWERS = {"tyre", "tyres", "tire", "tires", "stock", "products", "product", "range", "sizes", "size", "items",
             "brand", "sales", "units", "orders", "order", "line", "lines", "pricing", "prices", "price"}


def size_key(text):
    return re.sub(r"\s+", "", str(text)).upper()


class Catalogue:
    def __init__(self, names=(), brands=(), sizes=(), extra=()):
        self.display = {}
        self.brands = set()
        self.sizes = {size_key(s) for s in sizes if s}
        for text in list(names) + list(brands) + list(extra):
            self._add_words(text)
            for size in TYRE_SIZE.findall(str(text or "")):
                self.sizes.add(size_key(size))
        for brand in brands:
            brand = str(brand or "").strip()
            if len(brand) >= 3:
                self.brands.add(brand)
        self.long_words = [w for w in self.display if len(w) >= 5 and w.isalpha()]

    def _add_words(self, text):
        for word in WORD.findall(str(text or "")):
            self.display.setdefault(word.lower(), word)

    @classmethod
    def load(cls, conn, extra=()):
        names, brands, sizes = [], [], []
        try:
            rows = conn.execute("SELECT code, name, brand, tyre_size, pattern FROM products "
                                "WHERE deleted=0 OR deleted IS NULL").fetchall()
        except Exception:
            rows = []
        for code, name, brand, size, pattern in rows:
            names.extend([code or "", name or "", pattern or ""])
            brands.append(brand or "")
            sizes.append(size or "")
        try:
            names.extend(r[0] or "" for r in conn.execute("SELECT name FROM suppliers").fetchall())
        except Exception:
            pass
        return cls(names, brands, sizes, extra)

    def __bool__(self):
        return bool(self.display)

    def _correct(self, match):
        word = match.group(0)
        lower = word.lower()
        if not word[0].isupper() or len(word) < 5 or lower in self.display or not word.isalpha():
            return word
        close = difflib.get_close_matches(lower, self.long_words, n=2, cutoff=0.85)
        if not close or (len(close) > 1 and difflib.SequenceMatcher(None, lower, close[1]).ratio() >=
                         difflib.SequenceMatcher(None, lower, close[0]).ratio()):
            return word
        target = close[0]
        if target.startswith(lower) or lower.startswith(target):
            return word     # a plural or other form of an ordinary word, not a misspelling
        return self.display[target]

    def check(self, text):
        """(ok, text): text with catalogue spellings fixed, or ok=False when it names something invented."""
        if not self or not text:
            return True, text
        for size in TYRE_SIZE.findall(text):
            if size_key(size) not in self.sizes:
                return False, text
        text = WORD.sub(self._correct, text)
        for brand in self.brands:
            for m in re.finditer(r"(?<!\w)" + re.escape(brand) + r"\s+([A-Z][A-Za-z0-9-]*)", text):
                follower = m.group(1).lower()
                if follower not in self.display and follower not in FOLLOWERS:
                    return False, text
        return True, text
