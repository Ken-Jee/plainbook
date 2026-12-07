from __future__ import annotations

import json
import os
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path

from . import parse
from .parse import Item, Reading

PACK_DIR = Path(os.environ.get("MONEYHUB_RECEIPT_PACKS") or Path(__file__).with_name("packs"))
V1_TEMPLATES = ("walmart", "target", "costco")

MONEY_RE = re.compile(r"(?<![0-9.,/:])(?P<lead>[-(]\s?)?\$?\s?(?P<lead2>-\s?)?(?P<w>[0-9]{1,5}|[0-9]{1,3}(?:,[0-9]{3})+|(?<![^\s$*(-])(?=\.))[.,](?P<f>[0-9]{2})"
                      r"(?P<f4>[0-9]{2})?(?![0-9%])(?P<trail>\s?-(?![0-9])|\)|\s?CR\b)?")
INLINE_QTY_RE = re.compile(r"[A-Z]{3}.*?\s([0-9]{1,3}(?:[.,][0-9]{1,3})?)\s*(?:LB|LBS|KG)?\s*@\s*\$?\s*[0-9]{0,4}[.,][0-9]{2,4}")
WEIGHT_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*(?:LB|LBS|KG|OZ)\b\s*[@&]\s*\$?\s*([0-9]{1,4}[.,][0-9]{2})")
WEIGHT_LOOSE_RE = re.compile(r"[0-9]\s*(?:LB|LBS|KG)\b.*@|@\s*\$?[0-9]+[.,][0-9]{2}\s*/\s*(?:LB|KG)\b|"
                             r"\b[0-9]{1,3}[.,][0-9]{3}\s?(?:GAL|G)\b|PRICE\s?/\s?GAL")
QTY_RE = re.compile(r"^\s*(?:QTY\s*)?([0-9]{1,3})\s*(?:EA|PC)?\s*(?:@|X\s)\s*\$?\s*([0-9]{0,4}[.,][0-9]{2})")
QTY_SPLIT_RE = re.compile(r"^\s*[0-9]{1,3}\s*@\s*[0-9]{1,2}\s*/\s*\$?\s*[0-9]{0,4}[.,][0-9]{2}")
LEAD_MONEY_RE = re.compile(r"^\$?\s?([0-9]{0,5})[.,]([0-9]{2})\s+([A-Z][A-Z ]{2,})$")
MULTI_RE = re.compile(r"\b([0-9]{1,2})\s*(?:FOR|/)\s*\$?\s*([0-9]{1,4}[.,]?[0-9]{0,2})\b")
QTY_MULTI_RE = re.compile(r"^\s*([0-9]{1,3})\s*@\s*([0-9]{1,2})\s*FOR\s*\$?\s*([0-9]{1,4}[.,][0-9]{2})")
RATE_RE = re.compile(r"(?<![0-9.])([0-9]{1,2}(?:[.,][0-9]{1,5})?)\s*%")

SAVINGS_RE = re.compile(r"\b(YOU SAVED|YOU SAVE|SAVINGS|SAVED|BOGO|REG(?:ULAR)? PRICE|WAS \$?[0-9]|SALE PRICE|PRICE YOU PAY|"
                        r"MEMBER SAVINGS|TOTAL SAVINGS|SPECIAL PRICE)\b")
DISCOUNT_RE = re.compile(r"\b(PROMOTION|PROMO|COUPON|CPN|DISCOUNT|DISC|MARKDOWN|INSTANT SAV\w*|MFR|STORE CPN|PRICE CUT|"
                         r"MEMBER DEAL|OFF)\b|^DC\s|^SC\s")
SUBTOTAL_RE = re.compile(r"\b(SUB\s?-?\s?TOTAL|ORDER TOTAL|NET TOTAL|MERCHANDISE TOTAL|ITEM TOTAL|SUBTTL|GAS TOTAL|FUEL TOTAL)\b")
FUEL_RE = re.compile(r"\b(UNL\w*|UNLD|REGULAR|REG|PREMIUM|PREM|PLUS|MID ?GRADE|DIESEL|SUPER|E85)\b")
CODE_RE = re.compile(r"^[0-9]{8,14}$")
TAX_RE = re.compile(r"\b(SALES TAX|TAX(?:ES)?|VAT|HST|GST|PST|TIP|GRATUITY|SERVICE CHARGE)\b|\bTAX\s?[0-9]")
TOTAL_RE = re.compile(r"\b(GRAND TOTAL|TOTAL DUE|AMOUNT DUE|BALANCE DUE|TOTAL AMOUNT|TOTAL SALE|SALE TOTAL|TOTAL|BALANCE|"
                      r"FUEL SALE)\b")
TENDER_RE = re.compile(r"\b(VISA|MASTER\s?CARD|MASTER|MC|AMEX|AMERICAN EXPRESS|DISCOVER|DEBIT|CREDIT|CASH|CHANGE|TEND(?:ER(?:ED)?)?|"
                       r"PAYMENT|PYMT|PAID|EBT|GIFT ?CARD|APPROVED|AUTH\w*|CARD|CHARGE|US DEBIT|"
                       r"REFUND CREDIT|AMOUNT|AMT)\b")
HEADER_RE = re.compile(r"\b(TEL|PHONE|DATE|TIME|STORE\s?#|REG(?:ISTER)?\s?#?|CASHIER|SERVER|TABLE|GUEST|CHECK\s?#|ORDER\s?#|TRANS|"
                       r"MANAGER|INVOICE|TERMINAL|OPERATOR|STATION|ACCOUNT|ACCT|REFERENCE|REF\s?#|AUTH|TRACE|SEQ|"
                       r"BATCH|APPROVAL)\b")
COUNT_RE = re.compile(r"\b(ITEMS?\s*SOLD|ITEM\s*COUNT|ITEMS\s*PURCHASED|NUMBER OF ITEMS|TOTAL ITEMS|# ITEMS)\b\s*:?\s*=?\s*([0-9]{1,3})")
REFUND_RE = re.compile(r"^\W*(REFUND ITEMS|RETURN ITEMS|RETURNED ITEMS|RETURNS?|REFUNDS?)\W*$")
NOTE_WORDS = ("F/S TOTAL", "FS TOTAL", "F/S BALANCE", "FS BALANCE", "EBT BALANCE", "FOOD STAMP", "REFUND VALUE")
CARD_RE = re.compile(r"X{4,}|\*{2,}[0-9X]|\bUSD\$?")
SAVED_SUFFIX_RE = re.compile(r"^(.*[0-9 ][.,][0-9]{2}[A-Z*]{0,2})\s+(?:YOU\s)?SAVED\s+\$?[0-9]*[.,][0-9]{2}\s*$")
FLAG_AFTER_RE = re.compile(r"^\s*(\*?[A-Za-z]{0,2}(?:\s[A-Za-z]{1,2})?|[0-9A-Z]{1,2})\s*$")


def clean(line: str) -> str:
    s = unicodedata.normalize("NFKC", line).replace("，", ",").replace("。", ".")
    s = re.sub(r"[^\x20-\x7E]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


@lru_cache(maxsize=None)
def load_pack(name: str) -> dict:
    p = PACK_DIR / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else {"pack": "generic", "version": 1}


def packs() -> tuple[str, ...]:
    if not PACK_DIR.is_dir():
        return ()
    return tuple(sorted(p.stem for p in PACK_DIR.glob("*.json") if "fingerprints" in load_pack(p.stem)))


def detect_pack(lines: list[str]) -> str:
    up = [parse.norm(ln) for ln in lines]
    head = " ".join(up[:7])
    every = " ".join(up)
    for name in packs():
        fp = load_pack(name).get("fingerprints", {})
        if any(parse.fuzzy_has(head, w, 0.8) for w in fp.get("header", ())):
            return name
        if any(w in every for w in fp.get("header", ())):
            return name
        if sum(1 for w in fp.get("body", ()) if w in every) >= fp.get("min_body", 2):
            return name
    return "generic"


def template_of(lines: list[str]) -> str:
    t = parse.detect_template(lines)
    if t in V1_TEMPLATES:
        return t
    return detect_pack(lines)


class Line:
    __slots__ = ("raw", "c", "u", "amount", "a_start", "a_end", "neg", "head", "flag", "tail", "kind")

    def __init__(self, raw: str):
        self.raw = raw
        self.c = clean(raw)
        self.u = self.c.upper()
        self.amount, self.a_start, self.a_end, self.neg = None, -1, -1, False
        self.head, self.flag, self.tail, self.kind = self.u, None, "", "other"


def money(u: str):
    ms = list(MONEY_RE.finditer(u))
    for m in reversed(ms):
        tail = u[m.end():]
        if tail.strip() and not FLAG_AFTER_RE.match(tail) and not re.fullmatch(r"\s*[-=*]*\s*", tail):
            continue
        whole = m.group("w").replace(",", "") or "0"
        cents = int(whole) * 100 + int(m.group("f"))
        if m.group("f4"):
            cents += int(m.group("f4")) >= 50
        lead = (m.group("lead") or "") + (m.group("lead2") or "")
        neg = "-" in lead or "(" in lead or bool(m.group("trail"))
        return cents, m.start(), m.end(), neg
    return None, -1, -1, False


def features(raw: str, pack: dict) -> Line:
    ln = Line(raw)
    m = SAVED_SUFFIX_RE.match(ln.u)
    if m:
        ln.u, ln.c = m.group(1), ln.c[:len(m.group(1))]
    cents, st, en, neg = money(ln.u)
    if cents is None:
        m = LEAD_MONEY_RE.match(ln.u)
        if m:
            ln.amount, ln.a_start, ln.a_end = int(m.group(1) or 0) * 100 + int(m.group(2)), 0, m.end(2)
            ln.head = m.group(3).strip()
            ln.kind = "lead"
        return ln
    ln.amount, ln.a_start, ln.a_end, ln.neg = cents, st, en, neg
    ln.head = ln.u[:st].strip()
    tail_c = ln.c[en:].strip()
    fl = FLAG_AFTER_RE.match(tail_c) if tail_c else None
    flags = (pack.get("flags") or {})
    if fl:
        ln.flag = fl.group(1)
    else:
        before = flags.get("before_price") or ()
        hc = ln.c[:st].rstrip()
        mb = re.search(r"\s([A-Za-z]{1,2})$", hc)
        if before and mb and mb.group(1) in before and len(hc) > len(mb.group(0)) + 2:
            ln.flag = mb.group(1)
            ln.head = ln.u[:st].rstrip()[:-len(mb.group(1))].strip()
    if ln.flag is None and not pack.get("flags"):
        pass
    ln.head = re.sub(r"[\s$]+$", "", ln.head).strip()
    return ln


def _words(pack: dict, key: str) -> tuple:
    return tuple((pack.get("words") or {}).get(key) or ())


def has_word(u: str, words) -> bool:
    return any(u.startswith(w) or f" {w}" in f" {u}" for w in words)


def weight_shape(u: str) -> bool:
    return bool(WEIGHT_RE.search(u) or WEIGHT_LOOSE_RE.search(u) or QTY_RE.match(u) or QTY_MULTI_RE.match(u)
                or QTY_SPLIT_RE.match(u))


def footer_kind(ln: Line, pack: dict) -> str | None:
    h = ln.head if ln.amount is not None else ln.u
    if has_word(h, _words(pack, "note")) or has_word(h, NOTE_WORDS):
        return "note"
    if has_word(h, _words(pack, "subtotal")) or SUBTOTAL_RE.search(h):
        return "subtotal"
    if has_word(h, _words(pack, "tax")) or (TAX_RE.search(h) and not re.search(r"\bTAX(?:ABLE)?\s+(?:ITEMS|TOTAL)\b|\bPRE-?TAX\b|NON-?TAX", h)):
        return "tax"
    if COUNT_RE.search(h):
        return "count"
    if REFUND_RE.search(h) and TENDER_RE.search(h):
        return "payment"
    if has_word(h, _words(pack, "total")) or TOTAL_RE.search(h):
        return "total"
    if TENDER_RE.search(h):
        return "payment"
    return None


def classify(lines: list[str], pack: dict) -> list[Line]:
    out = [features(raw, pack) for raw in lines]
    state = "head"
    refund = False
    for k, ln in enumerate(out):
        u = ln.u
        if ln.kind == "codeprice":
            continue
        if not u or re.fullmatch(r"[-=_*. #]+", u):
            ln.kind = "other"
            continue
        if REFUND_RE.search(u) and ln.amount is None:
            refund = True
        fk = footer_kind(ln, pack)
        if ln.amount is None:
            nxt = out[k + 1] if k + 1 < len(out) else None
            if fk == "note" or (SAVINGS_RE.search(u) and not weight_shape(u)):
                ln.kind = "promo"
                continue
            if state in ("head", "items") and FUEL_RE.search(u) and re.search(r"/\s?G\b|[0-9]G\b|\$\s?[0-9]", u) \
                    and not footer_kind(ln, pack):
                ln.kind = "fuel"
                state = "items"
                continue
            if weight_shape(u):
                ln.kind = "weight"
                continue
            if state in ("head", "items") and nxt is not None and _name_like(ln) and weight_shape(nxt.u) \
                    and nxt.amount is not None:
                ln.kind = "name"
                state = "items"
                continue
            if state in ("head", "items") and nxt is not None and re.search(r"[A-Z]{3}", u) and not HEADER_RE.search(u) \
                    and nxt.amount is not None and CODE_RE.match(nxt.head) and not nxt.neg:
                ln.kind, nxt.kind = "name", "codeprice"
                state = "items"
                continue
            ln.kind = "other"
            continue
        if ln.kind == "lead":
            ln.kind = fk if fk in ("subtotal", "tax", "total", "payment") else ("promo" if state != "tail" else "other")
            continue
        if fk == "note":
            ln.kind = "promo"
            continue
        if not ln.head and ln.neg and state in ("items", "foot"):
            ln.kind = "discount"
            continue
        if state != "tail" and (weight_shape(u) or MULTI_RE.match(ln.head)) and fk is None:
            ln.kind = "item" if INLINE_QTY_RE.match(u) and not QTY_RE.match(u) and _name_like(ln) else "weight"
            if ln.kind == "item":
                state = "items" if state == "head" else state
            continue
        if SAVINGS_RE.search(ln.head) and not DISCOUNT_RE.search(ln.head) and fk not in ("subtotal", "tax", "total"):
            ln.kind = "promo"
            continue
        if fk in ("subtotal", "tax", "total", "count"):
            if fk == "total" and state == "tail" and not has_word(ln.head, _words(pack, "total")):
                ln.kind = "payment" if TENDER_RE.search(ln.head) else "other"
                continue
            ln.kind = fk
            state = "tail" if fk == "total" else "foot"
            continue
        if fk == "payment":
            ln.kind = "payment"
            if state in ("foot", "tail"):
                state = "tail"
            continue
        if state == "tail":
            ln.kind = "payment" if CARD_RE.search(ln.head) else "other"
            continue
        if DISCOUNT_RE.search(ln.head) or has_word(ln.head, _words(pack, "item_discount")) \
                or has_word(ln.head, _words(pack, "receipt_discount")) or (ln.neg and not refund):
            ln.kind = "discount"
            state = "items" if state == "head" else state
            continue
        if _name_like(ln) and state in ("head", "items", "foot"):
            if state == "head" and HEADER_RE.search(ln.head):
                ln.kind = "other"
                continue
            ln.kind = "item"
            state = "items" if state == "head" else state
            continue
        ln.kind = "other"
    return out


def _name_like(ln: Line) -> bool:
    h = ln.head if ln.amount is not None else ln.u
    if not re.search(r"[A-Z].*[A-Z]", h) or (ln.amount is None and HEADER_RE.search(h)):
        return False
    if re.search(r"\b[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}\b|\b[0-9]{1,2}:[0-9]{2}\b", h):
        return False
    if ln.amount is None:
        return bool(re.search(r"[A-Z]{3}", h)) and not re.search(r"[0-9]{5,}", h) and not footer_kind(ln, {})
    return True


def _weight(it: Item, u: str) -> None:
    m = WEIGHT_RE.search(u)
    if m:
        try:
            it.weight = (Decimal(m.group(1).replace(",", ".")), parse.last_price(m.group(2), False)[0])
        except InvalidOperation:
            pass
        return
    m = QTY_MULTI_RE.match(u)
    if m:
        return
    m = QTY_RE.match(u)
    if m:
        it.qty = (int(m.group(1)), parse.last_price(m.group(2), False)[0])


def _tax(r: Reading, ln: Line) -> None:
    h = ln.head
    rate = None
    m = RATE_RE.search(h)
    if m:
        rate = parse.parse_rate(m.group(1).replace(",", "."), 2)
        if rate is None and re.fullmatch(r"[0-9]{1,2}(?:\.[0-9])?", m.group(1)):
            rate = f"{Decimal(m.group(1)):.1f}" if "." in m.group(1) else f"{int(m.group(1))}.0"
    else:
        m2 = re.search(r"(?<![0-9.$])([0-9]{1,2}[.,][0-9]{3,5})(?![0-9])", h)
        if m2:
            rate = parse.parse_rate(m2.group(1), 3)
    base = None
    mb = re.search(r"\bON\s*\$?\s*([0-9]{1,5}[.,][0-9]{2})", h)
    if mb:
        base = parse.last_price(mb.group(1), False)[0]
    amount = -ln.amount if ln.neg else ln.amount
    r.taxes[len(r.taxes) + 1] = (rate, amount, base)


def _ident(r: Reading, ln: Line) -> None:
    s = ln.u
    m = re.search(r"STORE\s*#?\s*([0-9]{3,5})\b", s) or re.search(r"SHOPPING AT STORE\s*([0-9]{3,5})\b", s)
    if m:
        r.ident.setdefault("store_number", m.group(1))
    parse.parse_dt(r, s)
    m = re.search(r"\b([A-Z]{2})\s+([0-9]{5})(?:-[0-9]{4})?\b", s)
    if m and m.group(1) in US_STATES:
        r.ident.setdefault("state", m.group(1))
        r.ident.setdefault("zip", m.group(2))


US_STATES = frozenset("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
                      "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split())


def assemble(engine: str, lines: list[str], pack_name: str) -> Reading:
    pack = load_pack(pack_name) if pack_name != "generic" else {"pack": "generic", "version": 1}
    r = Reading(engine=engine, template=pack_name, lines=lines)
    r.grammar = "v2"
    r.pack_version = pack.get("version", 1)
    r.rdisc = 0
    r.notes_cents = 0
    r.summary = {}
    kinds = classify(lines, pack)
    types: list[str] = []
    pending_name: tuple[int, Line] | None = None
    last_item_k = -10
    rdisc_words = _words(pack, "receipt_discount")
    prev_tender = ""
    fuel: Item | None = None
    for k, ln in enumerate(kinds):
        _ident(r, ln)
        kind = ln.kind
        t = kind
        if kind == "name":
            pending_name = (k, ln)
            t = "item"
        elif kind == "codeprice":
            t = "other"
            if pending_name is not None and pending_name[0] == k - 1:
                nl = pending_name[1]
                fl = _flag(ln.flag, pack) if ln.flag else ""
                r.items.append(Item(desc=nl.u, raw=nl.u + "\n" + ln.u, price=ln.amount, flag=fl, code=ln.head))
                last_item_k = k
                pending_name = None
        elif kind == "fuel":
            t = "item"
            desc = re.split(r"\s*(?:@|\$|\b[0-9]+[.,][0-9]{3})", re.sub(r"^[0-9]{1,2}\s+", "", ln.u))[0].strip()
            r.items.append(Item(desc=desc or ln.u, raw=ln.u, price=None))
            fuel = r.items[-1]
            last_item_k = k
        elif kind == "weight":
            it = None
            if pending_name is not None and pending_name[0] == k - 1:
                nk, nl = pending_name
                desc, nflag = nl.u, None
                mb = re.search(r"\s([A-Za-z]{1,2})$", nl.c)
                if mb and mb.group(1) in ((pack.get("flags") or {}).get("before_price") or ()):
                    desc, nflag = nl.u[:mb.start()].strip(), mb.group(1)
                it = Item(desc=desc, raw=nl.u + "\n" + ln.u, price=None, flag=nflag or "",
                          fs=bool(nflag and "F" in nflag))
                r.items.append(it)
                last_item_k = k
                pending_name = None
            elif r.items and k - last_item_k <= 2:
                it = r.items[-1]
                it.raw += "\n" + ln.u
            if it is not None:
                _weight(it, ln.u)
                if ln.amount is not None and it.price is None:
                    it.price = -ln.amount if ln.neg else ln.amount
                if ln.flag and not it.flag:
                    it.flag = _flag(ln.flag, pack)
                    it.fs = "F" in it.flag.upper().replace(" ", "")
                last_item_k = k
        elif kind == "item":
            pending_name = None
            price = -ln.amount if ln.neg else ln.amount
            fl = _flag(ln.flag, pack) if ln.flag else ""
            desc = ln.head.strip(" -:")
            nxt = kinds[k + 1] if k + 1 < len(kinds) else None
            if re.match(r"^[0-9]{8,}\s", ln.head) and nxt is not None and nxt.kind == "other" and nxt.amount is None \
                    and _name_like(nxt) and not footer_kind(nxt, pack):
                desc, t = nxt.u, "other"
                nxt.kind = "desc"
            r.items.append(Item(desc=desc, raw=ln.u, price=price, flag=fl,
                                fs="F" in fl.upper().replace(" ", "") if pack.get("flags") else False))
            last_item_k = k
        elif kind == "discount":
            to_receipt = has_word(ln.head, rdisc_words) or not r.items or k - last_item_k > 2 \
                or (r.items and r.items[-1].price is not None and ln.amount > r.items[-1].price - r.items[-1].disc)
            if to_receipt:
                r.rdisc += ln.amount
            else:
                r.items[-1].disc += ln.amount
                r.items[-1].raw += "\n" + ln.u
                last_item_k = k
        elif kind == "promo":
            if ln.amount is not None:
                key = next((w for w in _summary_words(pack) if w in ln.u), None)
                if key:
                    r.summary[key] = ln.amount
                elif k - last_item_k <= 2 and r.items:
                    r.notes_cents += ln.amount
                    last_item_k = k
            elif k + 1 < len(kinds) and kinds[k + 1].amount is not None and not kinds[k + 1].head:
                key = next((w for w in _summary_words(pack) if w in ln.u), None)
                if key:
                    r.summary[key] = kinds[k + 1].amount
                kinds[k + 1].kind = "promo"
        elif kind == "desc":
            t = "item"
        elif kind == "subtotal":
            r.subtotal = -ln.amount if ln.neg else ln.amount
            if fuel is not None and fuel.price is None and re.search(r"\b(GAS|FUEL)\b", ln.u):
                fuel.price = r.subtotal
        elif kind == "tax":
            _tax(r, ln)
        elif kind == "total":
            r.total = -ln.amount if ln.neg else ln.amount
            if fuel is not None and fuel.price is None and len(r.items) == 1:
                fuel.price = r.total
        elif kind == "count":
            m = COUNT_RE.search(ln.head or ln.u)
            r.sold = int(m.group(2)) if m else None
            t = "other"
        elif kind == "payment":
            v = -ln.amount if ln.neg else ln.amount
            if re.search(r"\bCHANGE\b", ln.u) and "CHARGE" not in ln.u:
                r.change = v
            elif re.search(r"CASH\s?BACK", ln.u):
                r.cash_back = v
            elif not _detail(ln.u) and not (r.tenders and r.tenders[-1][1] == v and _generic_tender(prev_tender)):
                kind_w = next((w for w in parse.TENDER_WORDS if w in ln.u), "CASH" if "CASH" in ln.u else "CARD")
                r.tenders.append((kind_w, v))
                prev_tender = ln.u
        types.append("other" if t in ("note",) else t)
    r.types = types
    r.items = [it for it in r.items if it.price is not None]
    return r


def _generic_tender(u: str) -> bool:
    return bool(re.match(r"^(TENDER(?:ED)?|PAYMENT|PAID)\b", u))


def _detail(u: str) -> bool:
    return bool(re.match(r"^(AMOUNT|AMT|PURCHASE|TOTAL)\b", u) or re.search(r"\*[0-9X]{2,}", u))


def _flag(tok: str, pack: dict) -> str:
    t = re.sub(r"\s+", " ", tok.strip())
    letters = (pack.get("flags") or {}).get("letters")
    if letters:
        compact = t.replace(" ", "")
        if compact in letters or t in letters:
            return t
        return t
    return t if len(t.replace(" ", "")) <= 2 else ""


def _summary_words(pack: dict) -> list[str]:
    out = []
    for c in pack.get("checksums") or ():
        out += list(c.get("total") or ()) + list(c.get("parts") or ()) + list(c.get("printed") or ())
    return sorted(set(out), key=len, reverse=True)


def pack_checks(r: Reading, pack_name: str) -> list[str]:
    pack = load_pack(pack_name) if pack_name != "generic" else {}
    s = getattr(r, "summary", {}) or {}
    fails = []
    item_disc = sum(it.disc for it in r.items)
    for c in pack.get("checksums") or ():
        if "parts" in c:
            tot = next((s[w] for w in c["total"] if w in s), None)
            parts = [s[w] for w in c["parts"] if w in s]
            if tot is not None and parts and sum(parts) != tot:
                fails.append(c["name"])
            continue
        got = next((s[w] for w in c["printed"] if w in s), None)
        if got is None:
            continue
        want = {"receipt_discounts": getattr(r, "rdisc", 0),
                "item_discounts+notes": item_disc + getattr(r, "notes_cents", 0)}.get(c["equals"])
        if want is not None and want != got:
            fails.append(c["name"])
    return fails


def parse_v2(engine: str, lines: list[str], template: str | None = None) -> Reading:
    t = template or template_of(lines)
    if t in V1_TEMPLATES:
        r = parse.PARSERS[t](engine, lines)
        r.grammar = "v1"
        return r
    return assemble(engine, lines, t)
