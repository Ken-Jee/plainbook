"""What the Activity search box finds. `rust/crates/views/src/search.rs` is the twin: both run `tests/data/search-cases.json`.

Every word must match somewhere in the charge, in any order: its text, its month or year, or its amount.
"""
from __future__ import annotations

import functools
import re
import unicodedata

MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december")
MONTH_WORDS = {w: f"{i:02d}" for i, m in enumerate(MONTHS, 1) for w in (m, m[:3])} | {"sept": "09"}
_MONEY = re.compile(r"[-+]?\$?([0-9][0-9,]*)?(?:\.([0-9]{1,2}))?\$?")
_YEAR = re.compile(r"(?:19|20)[0-9]{2}")


def money_range(word: str) -> tuple[int, int] | None:
    """The cents a typed amount covers: "127" is $127.00 to $127.99, "127.28" is that amount only."""
    m = _MONEY.fullmatch(word)
    if not m or (m[1] is None and m[2] is None):
        return None
    whole, part = (m[1] or "0").replace(",", ""), m[2] or ""
    if len(whole) > 13:
        return None
    low = int(whole) * 100 + int(part.ljust(2, "0"))
    return low, low + 10 ** (2 - len(part)) - 1


_MARKED = re.compile(r"[^\x00-\x7f›]")
_LETTERS = {"ø": "o", "ł": "l", "đ": "d", "ı": "i", "ß": "ss", "æ": "ae", "œ": "oe"}


@functools.lru_cache(4096)
def _letter(c: str) -> str:
    parts = unicodedata.normalize("NFD", c)
    left = "".join(p for p in parts if not "\u0300" <= p <= "\u036f")
    return _LETTERS.get(c, c if left == parts else left)


def plain(text: str) -> str:
    """Lower case, no accents ("cafe" finds "Café") and one apostrophe: an iPhone types ’ where the bank writes '."""
    low = text.lower().replace("’", "'").replace("‘", "'")
    return _MARKED.sub(lambda m: _letter(m[0]), low)


class Search:
    def __init__(self, text: str):
        self.phrase = plain(text.strip())
        try:  # the whole search as one number
            self.cents = int(round(float(self.phrase.replace("$", "").replace(",", "")) * 100))
        except (ValueError, OverflowError):
            self.cents = None
        self.words = []
        # dict.fromkeys: one word typed thousands of times is looked for once.
        for w in dict.fromkeys(w.rstrip(".,;:") for w in self.phrase.replace("$ ", "$").split()):
            if any(c.isalnum() for c in w):
                self.words.append((w, money_range(w), MONTH_WORDS.get(w), w if _YEAR.fullmatch(w) else None))

    def hit(self, date: str, amount_cents: int, hay: str) -> bool:
        """`hay` is the charge's text, `plain`."""
        cents = abs(amount_cents)
        if cents == self.cents or self.phrase in hay:
            return True
        return bool(self.words) and all(
            (money and money[0] <= cents <= money[1]) or (month and date[5:7] == month) or (year and date[:4] == year) or word in hay
            for word, money, month, year in self.words)
