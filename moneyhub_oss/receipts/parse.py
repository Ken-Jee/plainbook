from __future__ import annotations

import itertools
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher

TEMPLATES = ("walmart", "target", "costco", "generic")

CONF = str.maketrans({"O": "0", "o": "0", "D": "0", "Q": "0", "I": "1", "l": "1", "|": "1", "i": "1", "!": "1",
                      "S": "5", "s": "5", "B": "8", "Z": "2", "z": "2", "G": "6", "b": "6", "g": "9", "q": "9"})
DIGITISH = "0-9OoDQIl|i!SsBZzGbgq"
UPC_ALTS = {"B": "83", "G": "60", "Z": "27", "S": "58"}
UPC_RES = [re.compile(r"(?<![0-9])([0-9]{12})(?![0-9])"),
           re.compile(rf"(?<![0-9A-Z])([{DIGITISH}]{{11,13}})(?![0-9])"),
           re.compile(r"(?<![0-9])([0-9][0-9 ]{11,14}[0-9])(?![0-9])")]
PRICE_RE = re.compile(rf"(?<![0-9.,])([{DIGITISH}]{{1,7}})\s?[.,·:]\s?([{DIGITISH}]{{2}})(?![0-9])")
PRICE_LOOSE_RE = re.compile(rf"(?<![0-9.,])([{DIGITISH}]{{1,7}})\s?[.,·:]\s?([{DIGITISH}]{{2}})[0-9](?![0-9])")
PRICE_NODOT_RE = re.compile(r"(?<![0-9.,])([0-9]{3,6})(?![0-9.,])")
RATE_RE = re.compile(rf"([{DIGITISH}]{{1,2}}\s?[.,]\s?[{DIGITISH}]{{2,5}})\s*%?")
WEIGHT_RE = re.compile(rf"([{DIGITISH}]{{1,2}}[.,][{DIGITISH}]{{2,3}})\s*[L1I|]?[B8]S?\s*[@&]\s*\$?([{DIGITISH}]{{1,3}}[.,][{DIGITISH}]{{2}})")
QTY_RE = re.compile(rf"^\s*([1-9])\s*[@&]\s*\$?([{DIGITISH}]{{1,4}}[.,][{DIGITISH}]{{2}})(?:\s*EA)?\s*$")
TENDER_WORDS = ("DEBIT", "VISA", "CASH", "GIFT CARD", "MCARD", "MASTERCARD", "AMEX", "DISCOVER", "EBT", "CREDIT")


@dataclass
class Item:
    desc: str = ""
    raw: str = ""
    upc: str | None = None
    upc_alt: str | None = None
    code: str | None = None
    price: int | None = None
    flag: str | None = None
    fs: bool = False
    disc: int = 0
    weight: tuple[Decimal, int | None] | None = None
    qty: tuple[int, int | None] | None = None
    upc_votes: int = 0
    flag_votes: int = 0
    flag_seen: int = 0


@dataclass
class Reading:
    engine: str
    template: str = "generic"
    items: list[Item] = field(default_factory=list)
    subtotal: int | None = None
    taxes: dict[int, tuple[str | None, int | None, int | None]] = field(default_factory=dict)
    total: int | None = None
    total_explicit: bool = False
    tenders: list[tuple[str, int]] = field(default_factory=list)
    change: int | None = None
    cash_back: int | None = None
    sold: int | None = None
    ident: dict = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    grammar: str = "v1"
    rdisc: int = 0
    notes_cents: int = 0
    summary: dict = field(default_factory=dict)
    types: list[str] | None = None
    pack_version: int | None = None


def norm(line: str) -> str:
    s = unicodedata.normalize("NFKC", line).upper().replace("，", ",").replace("。", ".")
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_desc(desc: str) -> str:
    s = re.sub(r"[^A-Z0-9&% ]", " ", norm(desc))
    return re.sub(r"\s+", " ", s).strip()


def digits(tok: str) -> str:
    return tok.translate(CONF).replace(" ", "")


def to_cents(whole: str, frac: str) -> int | None:
    w, f = digits(whole), digits(frac)
    if not (w.isdigit() and f.isdigit()):
        return None
    return int(w) * 100 + int(f)


def _thousands(s: str) -> str | None:
    for m in re.finditer(r"(?<=\d),(?=\d)", s):
        at = m.start()
        tail = s[at + 1:at + 4]
        if len(tail) != 3 or not tail.isdigit() or (at + 4 < len(s) and s[at + 4].isdigit()):
            return None
    return re.sub(r",(?=\d{3}(?!\d))", "", s)


def last_price(s: str, allow_nodot: bool = True) -> tuple[int | None, int, int]:
    s = _thousands(s)
    if s is None:
        return None, -1, -1
    ms = list(PRICE_RE.finditer(s)) or list(PRICE_LOOSE_RE.finditer(s))
    if ms:
        m = ms[-1]
        return to_cents(m.group(1), m.group(2)), m.start(), m.end()
    if allow_nodot:
        ms = list(PRICE_NODOT_RE.finditer(s))
        if ms:
            m = ms[-1]
            v = m.group(1)
            return int(v[:-2]) * 100 + int(v[-2:]), m.start(), m.end()
    return None, -1, -1


def fuzzy_has(s: str, word: str, cutoff: float = 0.8) -> bool:
    t = s.replace(" ", "").replace("0", "O").replace("1", "I").replace("5", "S").replace("8", "B")
    w = word.replace(" ", "").replace("0", "O").replace("1", "I").replace("5", "S").replace("8", "B")
    if w in t:
        return True
    n = len(w)
    return any(SequenceMatcher(None, t[i:i + n], w).ratio() >= cutoff for i in range(0, max(1, len(t) - n + 1)))


def upc_ok(u: str | None) -> bool:
    if not u or len(u) != 12 or not u.isdigit():
        return False
    d = list(map(int, u))
    return (sum(d[0:11:2]) * 3 + sum(d[1:11:2]) + d[11]) % 10 == 0


def resolve_upc(token: str) -> str | None:
    tok = token.replace(" ", "")
    plain = digits(tok)
    if len(plain) != 12:
        return None
    amb = [i for i, c in enumerate(tok) if c in UPC_ALTS]
    if not amb:
        return plain if upc_ok(plain) else None
    if len(amb) > 3:
        return None
    passing = set()
    for pick in itertools.product(*[UPC_ALTS[tok[i]] for i in amb]):
        cand = list(plain)
        for i, d in zip(amb, pick):
            cand[i] = d
        cand = "".join(cand)
        if upc_ok(cand):
            passing.add(cand)
    return passing.pop() if len(passing) == 1 else None


class _Span:
    def __init__(self, text: str, start: int, end: int):
        self._t, self._s, self._e = text, start, end

    def group(self, _=0):
        return self._t

    def start(self):
        return self._s

    def end(self):
        return self._e


def find_upc(s: str):
    m = UPC_RES[0].search(s)
    if m:
        return m
    for m in re.finditer(r"(?<![0-9])([0-9]{13,15})(?![0-9])", s):
        return _Span(m.group(1), m.start(), m.end())
    for rx in UPC_RES[1:]:
        for m in rx.finditer(s):
            d = digits(m.group(1))
            if sum(c.isdigit() for c in m.group(1)) >= 8 and len(d) in (11, 12, 13):
                return m
    return None


def parse_rate(s: str, decimals: int = 3) -> str | None:
    d = digits(s.replace(",", ".").replace(" ", "").replace("%", ""))
    m = re.match(r"^(\d{1,2})\.(\d{2,5})$", d)
    if m:
        return f"{int(m.group(1))}.{m.group(2)}"
    if d.isdigit() and decimals < len(d) <= decimals + 2:
        return f"{int(d[:-decimals])}.{d[-decimals:]}"
    return None


def _year(y: str) -> int:
    v = int(y)
    return v + 2000 if v < 100 else v


def _dt(mo: str, d: str, y: str, hh: str, mm: str, ampm: str | None = None) -> str | None:
    try:
        mo_i, d_i, y_i, h_i, m_i = int(mo), int(d), _year(y), int(hh), int(mm)
    except ValueError:
        return None
    if ampm:
        h_i = h_i % 12 + (12 if ampm.startswith("P") else 0)
    if not (1 <= mo_i <= 12 and 1 <= d_i <= 31 and 0 <= h_i <= 23 and 0 <= m_i <= 59 and 2000 <= y_i <= 2099):
        return None
    return f"{y_i:04d}-{mo_i:02d}-{d_i:02d}T{h_i:02d}:{m_i:02d}"


DT_RE = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{2}(?:[0-9]{2})?)\s*([0-9]{1,2})[:.]([0-9]{2})(?:[:.][0-9]{2})?\s*([AP]M)?")
DATE_NUM_RE = re.compile(r"(?<![0-9])([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{2}(?:[0-9]{2})?)(?![0-9])")
ISO_DATE_RE = re.compile(r"(?<![0-9])([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])")
DOT_AMOUNT_RE = re.compile(r"(?<![0-9.,])[0-9]{1,7}\.[0-9]{2}(?![0-9.,])")
COMMA_AMOUNT_RE = re.compile(r"(?<![0-9.,])([0-9]{1,7}),([0-9]{2})(?![0-9.,])")
DATE_WORD_RE = re.compile(r"(?<![A-Z])([A-Z]{3,9})\.?\s+([0-9]{1,2}),?\s+([0-9]{4})(?![0-9])")
MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
          "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}


def _date(y: str, mo: str, d: str) -> str | None:
    try:
        y_i, mo_i, d_i = _year(y), int(mo), int(d)
    except ValueError:
        return None
    if not (1 <= mo_i <= 12 and 1 <= d_i <= 31 and 2000 <= y_i <= 2099):
        return None
    return f"{y_i:04d}-{mo_i:02d}-{d_i:02d}"


def parse_dt(r: Reading, s: str) -> None:
    if "dt" in r.ident:
        return
    m = DT_RE.search(s)
    if m:
        dt = _dt(*m.groups())
        if dt:
            r.ident["dt"] = dt
            return
    m = DATE_WORD_RE.search(s)
    if m:
        month = MONTHS.get(m.group(1)[:3].upper())
        if month:
            day = _date(m.group(3), str(month), m.group(2))
            if day:
                r.ident["dt"] = f"{day}T00:00"
                return
    m = ISO_DATE_RE.search(s)
    if m:
        day = _date(m.group(1), m.group(2), m.group(3))
        if day:
            r.ident["dt"] = f"{day}T00:00"
            return
    m = DATE_NUM_RE.search(s)
    if m:
        first, sep, second, year = m.groups()
        day_first = sep == "."
        day = _date(year, second if day_first else first, first if day_first else second)
        if day:
            r.ident["dt"] = f"{day}T00:00"


def detect_template(lines: list[str]) -> str:
    head = " ".join(norm(ln) for ln in lines[:7])
    if fuzzy_has(head, "WALMART", 0.75) or fuzzy_has(head, "SAVE MONEY", 0.75):
        return "walmart"
    if fuzzy_has(head, "TARGET", 0.84) or fuzzy_has(head, "EXPECT MORE", 0.8):
        return "target"
    if fuzzy_has(head, "COSTCO", 0.8) or fuzzy_has(head, "WHOLESALE", 0.8):
        return "costco"
    return "generic"


def _tax_line(r: Reading, s: str, decimals: int) -> None:
    n = None
    m = re.search(rf"TAX\s*([{DIGITISH}])\s+(?=[{DIGITISH}]{{1,2}}\s?[.,])", s)
    if m and digits(m.group(1)).isdigit() and r.template == "walmart":
        n = int(digits(m.group(1)))
    rest = s[m.end():] if m else s
    base = None
    mb = re.search(r"\bON\s*\$?\s*([0-9OIlSB]{1,5}[.,][0-9OIlSB]{2})", rest)
    if mb:
        base = last_price(mb.group(1), False)[0]
        rest = rest[:mb.start()] + " " + rest[mb.end():]
    rate = None
    for mr in RATE_RE.finditer(rest):
        tail = rest[mr.end() - 1:mr.end() + 2]
        token = mr.group(1)
        frac = re.split(r"[.,]", token.replace(" ", ""))[-1]
        if "%" in tail or len(frac) >= 3 or ("%" in rest and rest.index("%") >= mr.end() - 1):
            rate = parse_rate(token, decimals)
            if rate:
                rest = rest[:mr.start()] + " " + rest[mr.end():]
                break
    amount = last_price(rest)[0]
    if n is None:
        n = len(r.taxes) + 1
    r.taxes[n] = (rate, amount, base)


def _is_tax_line(s: str) -> bool:
    return bool(re.search(r"\bTAX\b|TAX\s*[0-9]", s)) and not fuzzy_has(s, "TOTAL", 0.9)


SUBTOTAL_WORDS: dict[str, tuple[str, ...]] = {}
TOTAL_LABEL_RE = re.compile(r"^(?:T[O0]TAL|AMOUNT\s+(?:DUE|PAID|OWED)|BALANCE\s+(?:DUE|PAID|OWED))\b")
COUNT_RES = [re.compile(r"ITEMS?\s*S[O0]LD\s*=?\s*([0-9OIl]{1,3})"), re.compile(r"ITEM\s*C[O0]UNT\s*:?\s*([0-9OIl]{1,3})"),
             re.compile(r"ITEMS\s*PURCHASED\s*:?\s*([0-9OIl]{1,3})")]


def _has_dot_amount(lines: list[str]) -> bool:
    return any(DOT_AMOUNT_RE.search(norm(ln)) for ln in lines)


def comma_total(s: str) -> int | None:
    m = COMMA_AMOUNT_RE.search(s)
    return int(m.group(1)) * 100 + int(m.group(2)) if m else None


def parse_totals_line(r: Reading, s: str) -> bool:
    if fuzzy_has(s, "SUBTOTAL", 0.8) or fuzzy_has(s, "SUB TOTAL", 0.8) or any(w in s for w in SUBTOTAL_WORDS.get(r.template, ())):
        r.subtotal = last_price(s)[0]
        return True
    for rx in COUNT_RES:
        m = rx.search(s)
        if m:
            v = digits(m.group(1))
            r.sold = int(v) if v.isdigit() else None
            return True
    if _is_tax_line(s) and (re.search(r"[0-9OIl]\s?[.,]\s?[0-9OIl]{2,5}\s*%|%|\bON\b|TAX\s*[0-9]", s) or r.template == "generic"):
        _tax_line(r, s, {"walmart": 3, "target": 5, "costco": 3}.get(r.template, 2))
        return True
    if fuzzy_has(s, "CHANGE", 0.8) and "CHARGE" not in s:
        r.change = last_price(s)[0]
        return True
    if fuzzy_has(s, "CASH BACK", 0.8) or fuzzy_has(s, "CASHBACK", 0.8):
        r.cash_back = last_price(s)[0]
        return True
    if fuzzy_has(s, "TEND", 0.75) or fuzzy_has(s, "PAYMENT", 0.8) or fuzzy_has(s, "CHARGE", 0.85) \
            or any(s.startswith(w) or f" {w} " in f" {s} " for w in TENDER_WORDS):
        v = last_price(s)[0]
        if v is not None and not fuzzy_has(s, "TOTAL", 0.85):
            kind = next((w for w in TENDER_WORDS if w in s), "CASH" if "CASH" in s else "CARD")
            r.tenders.append((kind, v))
            return True
    explicit = bool(re.search(r"T[O0]TAL", s) or fuzzy_has(s, "TOTAL", 0.8))
    if explicit or TOTAL_LABEL_RE.match(s) \
            or re.search(r"\b(?:AMOUNT|BALANCE)\s+(?:DUE|PAID|OWED)\b", s):
        if r.total_explicit and not explicit:
            return True
        v = last_price(s)[0]
        if v is None and not _has_dot_amount(r.lines):
            v = comma_total(s)
        if v is not None:
            r.total = v
            r.total_explicit = r.total_explicit or explicit
        return True
    return False


def _discount_on_last(r: Reading, s: str) -> bool:
    v, ps, _ = last_price(s, False)
    if v is not None and r.items and re.search(r"[A-Z]{3}", s[:ps] if ps > 0 else ""):
        r.items[-1].disc += v
        r.items[-1].raw += "\n" + s
        return True
    return False


def _weight_or_qty(r: Reading, s: str) -> bool:
    if not r.items:
        return False
    m = WEIGHT_RE.search(s)
    if m:
        w = digits(m.group(1)).replace(",", ".")
        try:
            r.items[-1].weight = (Decimal(w), last_price(m.group(2), False)[0])
        except InvalidOperation:
            pass
        r.items[-1].raw += "\n" + s
        return True
    m = QTY_RE.match(s)
    if m:
        r.items[-1].qty = (int(m.group(1)), last_price(m.group(2), False)[0])
        r.items[-1].raw += "\n" + s
        return True
    return False


def _flag_after(tail: str) -> str | None:
    after = re.sub(r"^[^A-Z0-9]+", "", tail)
    if not after:
        return None
    return after[0] if after[0].isalpha() else {"0": "O", "8": "B", "5": "S", "1": "I"}.get(after[0])


HEADER_WORDS = re.compile(r"\b(TEL|PHONE|DATE|TIME|TRANS|STORE|REG|MANAGER)\b")


def _starts_items(s: str) -> bool:
    v, ps, _ = last_price(s, False)
    return v is not None and ps > 0 and bool(re.search(r"[A-Z]{3}", s[:ps])) and not HEADER_WORDS.search(s)


def parse_walmart(engine: str, lines: list[str]) -> Reading:
    r = Reading(engine=engine, template="walmart", lines=lines)
    in_items = True
    for raw in lines:
        s = norm(raw)
        if not s:
            continue
        m = re.search(r"ST\s*#?\s*([0-9OIl]{4})", s)
        if m and "ST#" in s.replace(" ", ""):
            r.ident.setdefault("store_number", digits(m.group(1)))
        m = re.search(r"TC\s*#\s*([0-9OIl ]{20,30})", s)
        if m:
            tc = digits(m.group(1))
            if len(tc) == 20:
                r.ident.setdefault("txn", tc)
        parse_dt(r, s)
        if in_items and (fuzzy_has(s, "SUBTOTAL", 0.8) or fuzzy_has(s, "SUB TOTAL", 0.8)):
            in_items = False
        if not in_items:
            parse_totals_line(r, s)
            continue
        if "ST#" in s.replace(" ", "") or "TC#" in s.replace(" ", ""):
            continue
        m = find_upc(s)
        if m:
            tok = m.group(1)
            d = digits(tok)
            upc, alt = None, None
            if len(d) > 12:
                alt = d[-12:]
            else:
                upc = resolve_upc(tok) or (d if len(d) == 12 else None)
            tail = s[m.end():]
            price, ps, pe = last_price(tail)
            flag = _flag_after(tail[pe:]) if pe >= 0 else None
            fs = bool(re.match(r"^\s*F\b", tail[:ps] if ps >= 0 else tail))
            r.items.append(Item(desc=s[:m.start()].strip(), raw=s, upc=upc, price=price, flag=flag, fs=fs, upc_alt=alt))
            continue
        if _weight_or_qty(r, s):
            continue
        _discount_on_last(r, s)
    return r


def parse_target(engine: str, lines: list[str]) -> Reading:
    r = Reading(engine=engine, template="target", lines=lines)
    in_items = False
    for raw in lines:
        s = norm(raw)
        if not s:
            continue
        m = re.search(r"STORE\s*T?-?\s*([0-9OIl]{4})", s)
        if m:
            r.ident.setdefault("store_number", digits(m.group(1)))
        m = re.search(r"REC\s*#\s*([0-9OIl\- ]{20,40})", s)
        if m:
            rec = digits(m.group(1).replace("-", ""))
            if rec.isdigit() and len(rec) >= 18:
                r.ident.setdefault("txn", rec)
        parse_dt(r, s)
        if fuzzy_has(s, "SUBTOTAL", 0.8) or fuzzy_has(s, "SUB TOTAL", 0.8):
            in_items = False
            r.subtotal = last_price(s)[0]
            continue
        code = re.match(rf"^([{DIGITISH}]{{9}})\s+(.*)$", s)
        if code and sum(c.isdigit() for c in code.group(1)) >= 7:
            in_items = True
            body = code.group(2)
            price, ps, pe = last_price(body)
            head = body[:ps].strip() if ps >= 0 else body
            fm = re.search(r"\s([A-Z]{1,2})\s*\$?$", head)
            flag = fm.group(1) if fm else None
            desc = head[:fm.start()].strip() if fm else head
            r.items.append(Item(desc=desc, raw=s, code=digits(code.group(1)), price=price, flag=flag))
            continue
        if in_items:
            if _weight_or_qty(r, s):
                continue
            if _discount_on_last(r, s):
                continue
            if re.fullmatch(r"[A-Z &]{3,}", s):
                continue
        parse_totals_line(r, s)
    return r


def parse_costco(engine: str, lines: list[str]) -> Reading:
    r = Reading(engine=engine, template="costco", lines=lines)
    in_items = True
    for raw in lines:
        s = norm(raw)
        if not s:
            continue
        m = re.search(r"WHSE\s*:?\s*([0-9OIl]{3,4})", s)
        if m:
            r.ident.setdefault("store_number", digits(m.group(1)).zfill(4))
            mt = re.search(r"TRM\s*:?\s*([0-9OIl]{1,3})\s*TRN\s*:?\s*([0-9OIl]{1,6})", s)
            if mt:
                r.ident.setdefault("txn", f"{digits(mt.group(1))}-{digits(mt.group(2))}")
        parse_dt(r, s)
        if in_items and (fuzzy_has(s, "SUBTOTAL", 0.8) or fuzzy_has(s, "SUB TOTAL", 0.8)):
            in_items = False
        if not in_items:
            parse_totals_line(r, s)
            continue
        if re.search(r"/\s*[0-9OIl]{4,7}", s) and r.items:
            v = last_price(s, False)[0]
            if v is not None:
                r.items[-1].disc += v
                r.items[-1].raw += "\n" + s
            continue
        m = re.match(rf"^(?:E\s+)?([{DIGITISH}]{{4,7}})\s+(.*)$", s)
        if m and sum(c.isdigit() for c in m.group(1)) >= 4:
            body = m.group(2)
            price, ps, pe = last_price(body)
            if price is not None:
                r.items.append(Item(desc=body[:ps].strip(), raw=s, code=digits(m.group(1)), price=price,
                                    flag=_flag_after(body[pe:]), fs=s.startswith("E ")))
                continue
        _weight_or_qty(r, s)
    return r


def parse_generic(engine: str, lines: list[str]) -> Reading:
    r = Reading(engine=engine, template="generic", lines=lines)
    state = "head"
    for raw in lines:
        s = norm(raw)
        if not s:
            continue
        m = re.search(r"TRANS\s*#?\s*([0-9OIl]{4,8})", s)
        if m:
            r.ident.setdefault("txn", digits(m.group(1)))
        if "dt" not in r.ident:
            m = re.search(r"DATE\s*([0-9]{2})/([0-9]{2})/([0-9]{2,4})\s*TIME\s*([0-9]{1,2})[:.]([0-9]{2})", s)
            if m:
                dt = _dt(*m.groups())
                if dt:
                    r.ident.setdefault("dt", dt)
        parse_dt(r, s)
        if state == "head":
            if re.search(r"-{8,}|={8,}|_{8,}", s) or fuzzy_has(s, "TRANS", 0.8):
                state = "items"
                continue
            if not _starts_items(s):
                if "name" not in r.ident and re.search(r"[A-Z]{3}", s):
                    r.ident["name"] = normalize_desc(s)[:40]
                continue
            state = "items"
        if state == "items" and (fuzzy_has(s, "SUBTOTAL", 0.8) or fuzzy_has(s, "SUB TOTAL", 0.8)):
            state = "foot"
        elif state == "items" and TOTAL_LABEL_RE.match(s):
            state = "foot"
        if state == "foot":
            parse_totals_line(r, s)
            continue
        if re.fullmatch(r"[-=_ .]+", s):
            continue
        if _weight_or_qty(r, s):
            continue
        v, ps, pe = last_price(s, False)
        if v is None:
            continue
        if "COUPON" in s or fuzzy_has(s, "COUPON", 0.75) or "-" in s[max(0, ps - 2):ps]:
            if r.items:
                r.items[-1].disc += v
                r.items[-1].raw += "\n" + s
            continue
        after = s[pe:].strip()
        r.items.append(Item(desc=s[:ps].strip(), raw=s, price=v, flag="T" if after[:1] in ("T", "I", "7") else ""))
    return r


PARSERS = {"walmart": parse_walmart, "target": parse_target, "costco": parse_costco,
           "generic": parse_generic}


def parse(engine: str, lines: list[str], template: str | None = None) -> Reading:
    return PARSERS[template or detect_template(lines)](engine, lines)
