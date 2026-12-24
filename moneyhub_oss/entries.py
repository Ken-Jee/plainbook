from __future__ import annotations

import re
from datetime import date, timedelta

ENTRY_ACCOUNT = "entry"
ENTRY_PREFIX = "entry:"
MAX_CENTS = 1_000_000
MAX_BACK_DAYS = 120
MAX_KEEP_DAYS = 3000
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
IN_WORDS = re.compile(r"\b(got|received|receive|income|paid me|refund|refunded|earned|deposit|deposited|sold)\b", re.I)
VERBS = re.compile(r"^(?:money|m|spent|spend|paid|pay|bought|buy|cash|got|received)\b", re.I)
_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,6}(?:[.,]\d{1,2})?"
_AMOUNT = re.compile(rf"(?<![\w/.])([-+])?\$\s?({_NUM})(?!\.?\d|,\d|\w|[/:]\d)|(?<![\w/.$])(?<!\d[,:])([-+])?({_NUM})(?!\.?\d|,\d|[\w/%:])")
# "50 cents", "50¢" and "50c" are cents.
_CENT_SIGN = re.compile(r"(?<=\d)\s?[¢￠]")
_JOINED_CENTS = re.compile(r"(?<=\d)c(?:ents?)?\b", re.I)
_CENTS = re.compile(r"[\s-]?(?:cents?|pennies)\b", re.I)
# The number alone is not the amount: "$2 grand", "$1 200", "$1 and 50 cents", "one dollar 50 cents", "50 ct", "3 quarters".
_TIMES = re.compile(r"[\s-]?(?:k(?!-)|hundred|thousand|grand|mil|million|bn|billion|lakhs?|crores?)\b", re.I)
_SPLIT_DOLLARS = re.compile(r"[-+]?\$\s?(?:(?:[1-9]['’ ]\d{3}|10['’ ]000)(?![\w%/:])|[\d,]+(?:\s?(?:dollars?|bucks))?,?\s(?:(?:and|&)\s)?\d{1,2}\s?(?:c|cents)\b)", re.I)
_DOLLARS_BEFORE = re.compile(r"\b(?:dollars?|bucks?)[\s,]*(?:(?:and|&)\s)?$", re.I)
_COINS = re.compile(r"[\s-]?(?:c(?![#+-]|\s?(?:batter|cell))|cts?(?!\s?scan)|dimes|nickels|quarters)\b", re.I)
# Money in another currency: a sign or code beside the number, or a currency word after it.
_SIGN = "[¢-¥֏؋৲৳฿៛₠-⃀﷼￠￡￥￦]"
_CODE = "(?:eur|gbp|jpy|cad|aud|nzd|chf|cny|rmb|hkd|sgd|inr|krw|mxn|brl|sek|nok|dkk|pln|czk|huf|ils|zar|thb|idr|myr|twd|vnd|aed|kr)"
_OTHER_DOLLARS = r"(?:canadian|australian|new zealand|hong kong|singapore)\s(?:dollars?|bucks)"
_COIN = (r"(?:euros?|pounds?|quid|pence|yen|yuan|won(?!\s?ton)|rupees?|pesos?|francs?|kron[aeo]r?|zloty|forint|rou?bles?|lira|shekels?|baht|"
         r"ringgit|rupiah|dirhams?|riyals?|rand|reais|centavos?|centimes?|円|元|원)")
_FOREIGN = re.compile(rf"{_SIGN}\s?\d|\d\s?{_SIGN}|\b{_CODE}\s?\d|\d\s?(?:{_CODE}|{_COIN}|{_OTHER_DOLLARS})\b"
                      r"|(?<!\w)(?:ca?|cad|au?|aud|nz|hk|s|r|mx|nt)\$\s?\d", re.I)
# After $: "$40 CAD" and "$40 CAD for lunch" are Canadian dollars, "$40 CAD drawing course" is a course.
_FOREIGN_AFTER = re.compile(rf"\s?(?:{_CODE}\b(?!\s+(?!(?:for|on|at|in|to|from|and|today|yesterday)\b)\w)|{_OTHER_DOLLARS}\b)", re.I)
_LETTER = r"A-Za-zÀ-ÖØ-öø-\u1fff\u2c00-\u2dff\u3040-\ud7ff\uf900-\ufdff"
_WORD = re.compile(rf"[{_LETTER}][{_LETTER}'’&.-]*")
_MD = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b")
_FILLER = {"money", "m", "spent", "spend", "paid", "pay", "bought", "buy", "on", "for", "at", "the", "a", "an", "to", "of", "in", "and",
           "today", "yesterday", "dollars", "dollar", "bucks", "usd", "got", "received", "from", "was", "i", "my", "me", "just", "last"}
KEYWORDS = {
    "lunch": "dining", "dinner": "dining", "breakfast": "dining", "food": "dining", "restaurant": "dining.restaurants",
    "coffee": "dining.coffee", "pizza": "dining.fast_food", "burger": "dining.fast_food",
    "tacos": "dining.fast_food", "taco": "dining.fast_food",
    "groceries": "groceries", "grocery": "groceries",
    "gas": "transport.gas", "fuel": "transport.gas", "uber": "transport.rideshare", "lyft": "transport.rideshare",
    "parking": "transport.car", "toll": "transport.car", "tolls": "transport.car", "carwash": "transport.car",
    "haircut": "personal.hair", "barber": "personal.hair", "gift": "personal.gifts", "gifts": "personal.gifts",
    "medicine": "health.pharmacy", "pharmacy": "health.pharmacy", "doctor": "health.care", "dentist": "health.care",
    "rent": "rent", "laundry": "household", "diapers": "household", "baby": "household", "movie": "fun.events", "movies": "fun.events",
    "game": "fun.games", "games": "fun.games", "clothes": "shopping.clothing", "shoes": "shopping.clothing", "amazon": "shopping.online",
}


class NotAnEntry(ValueError):
    pass


def parse(text: str, today: date) -> dict:
    raw = " ".join((text or "").split())
    if not raw or len(raw) > 300:
        raise NotAnEntry("empty or too long")
    body = VERBS.sub("", raw, count=1).strip() if VERBS.match(raw) else raw
    day = today
    md = _MD.search(body)
    if md:
        m, dd, y = int(md.group(1)), int(md.group(2)), md.group(3)
        year = (2000 + int(y) if len(y) == 2 else int(y)) if y else today.year
        try:
            day = date(year, m, dd)
        except ValueError:
            raise NotAnEntry("bad date") from None
        if day > today and not y:
            day = date(year - 1, m, dd)
        body = (body[:md.start()] + " " + body[md.end():]).strip()
    low = body.lower()
    if re.search(r"\byesterday\b", low):
        day = today - timedelta(days=1)
    else:
        for i, w in enumerate(WEEKDAYS):
            if m := re.search(rf"\b(last )?(?:on )?{w}\b", low):
                back = (today.weekday() - i) % 7
                if back == 0 and m.group(1):
                    back = 7
                day = today - timedelta(days=back)
                break
    if day > today or (today - day).days > MAX_BACK_DAYS:
        raise NotAnEntry("date out of range")
    body = _CENT_SIGN.sub(" cents ", body)
    if not _AMOUNT.search(body):
        body = _JOINED_CENTS.sub(" cents", body)
    hits = list(_AMOUNT.finditer(body))
    dollars = [h for h in hits if h.group(2)]
    if _FOREIGN_AFTER.match(body, dollars[0].end()) if dollars else _FOREIGN.search(body):
        raise NotAnEntry("only US dollars can be added, like $12.50")
    pick = dollars[0] if dollars else (hits[0] if len(hits) == 1 else None)
    if pick is None:
        raise NotAnEntry("no single amount")
    unit = _CENTS.match(body, pick.end())
    if not dollars and not VERBS.match(raw) and not pick.group(3) and not unit:
        raise NotAnEntry("a bare number needs $, a sign or a money word")
    sign, num = (pick.group(1), pick.group(2)) if pick.group(2) else (pick.group(3), pick.group(4))
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", num):
        num = num.replace(",", "")
    value = float(num.replace(",", "."))
    whole_cents = unit and value >= 1  # "0.50 cents" is half a dollar
    if (_TIMES.match(body, pick.end()) or (_SPLIT_DOLLARS.match(body, pick.start()) if dollars else _COINS.match(body, pick.end()))
            or unit and _DOLLARS_BEFORE.search(body[:pick.start()]) or whole_cents and (dollars or value % 1)):
        raise NotAnEntry("write the amount in digits, like $0.50 or $1200")
    cents = int(value) if whole_cents else int(round(value * 100))
    if not 1 <= cents <= MAX_CENTS:
        raise NotAnEntry("amount out of range")
    incoming = sign == "+" or (sign != "-" and bool(IN_WORDS.search(raw)))
    rest = (body[:pick.start()] + " " + body[(unit or pick).end():])
    words = [w for w in _WORD.findall(rest) if w.lower() not in _FILLER and w.lower() not in WEEKDAYS]
    note = " ".join(words)[:80] or ("Money in" if incoming else "Cash")
    return {"amount_cents": cents if incoming else -cents, "date": day.isoformat(), "note": note}


def guess_category(note: str, amount_cents: int, tax, merchants: dict[str, dict]) -> str:
    if amount_cents > 0:
        return "income.other" if "income.other" in tax.nodes else tax.normalise("income")
    toks = {w for w in re.findall(r"[a-z0-9]+", note.lower()) if len(w) >= 3}
    for key, m in merchants.items():
        if m.get("category") and m["category"] in tax.nodes and toks & set(re.findall(r"[a-z0-9]+", f"{key} {m.get('label') or ''}".lower())) - {"the", "inc", "llc"}:
            if tax.role(m["category"]) not in ("income", "transfer"):
                return tax.normalise(m["category"])
    for w in toks:
        cat = KEYWORDS.get(w)
        if cat and cat in tax.nodes:
            return tax.normalise(cat)
    for nid in tax.walk():
        if tax.role(nid) in ("income", "transfer"):
            continue
        if toks & {w for w in re.findall(r"[a-z]+", tax.label(nid).lower()) if len(w) >= 4}:
            return tax.normalise(nid)
    return "other" if "other" in tax.nodes else tax.normalise("other")


NOT_A_TWIN = ("TRANSFER_IN", "TRANSFER_OUT", "LOAN_PAYMENTS", "INCOME", "LOAN_DISBURSEMENTS")


def match_bank(entries: list[dict], bank: list[dict]) -> dict[int, str]:
    out: dict[int, str] = {}
    taken: set[str] = set()
    for e in sorted(entries, key=lambda e: (e["date"], e["id"])):
        if e.get("state") == "dismissed":
            continue
        try:
            d = date.fromisoformat(e["date"][:10])
        except ValueError:
            continue
        cands = [t for t in bank if t["amount_cents"] == e["amount_cents"] and t["transaction_id"] not in taken
                 and (t.get("category_primary") or "") not in NOT_A_TWIN
                 and -2 <= (date.fromisoformat(t["date"][:10]) - d).days <= 5]
        if len(cands) > 1:
            toks = {w for w in re.findall(r"[a-z0-9]+", (e.get("note") or "").lower()) if len(w) >= 3}
            cands = [t for t in cands if toks & set(re.findall(r"[a-z0-9]+", f"{t.get('name') or ''} {t.get('merchant_name') or ''}".lower()))]
        if len(cands) == 1:
            out[e["id"]] = cands[0]["transaction_id"]
            taken.add(cands[0]["transaction_id"])
    return out


def _usable_day(value, today: date | None) -> bool:
    try:
        d = date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return False
    return today is None or (d <= today and (today - d).days <= MAX_KEEP_DAYS)


def raw_rows(entries: list[dict], matched: dict[int, str], today: date | None = None) -> list[dict]:
    out = []
    for e in entries:
        if e.get("state") == "dismissed" or e["id"] in matched or not _usable_day(e.get("date"), today):
            continue
        out.append({"transaction_id": f"{ENTRY_PREFIX}{e['id']}", "account_id": ENTRY_ACCOUNT, "date": e["date"][:10], "authorized_date": None,
                    "amount_cents": e["amount_cents"], "currency": "USD", "name": e.get("note") or "Entry", "merchant_name": None,
                    "pending": 0, "pending_transaction_id": None, "category_primary": None, "category_detailed": None,
                    "payment_channel": "entry", "updated_at": e.get("updated_at"), "entry_id": e["id"],
                    "entry_category": e.get("category"), "entry_confirmed": e.get("cat_state") == "user"})
    return out


def add(conn, text: str, today: date, tax, merchants: dict[str, dict], source: str, ref: str | None, stamp: str) -> dict:
    if ref:
        row = conn.execute("SELECT * FROM entries WHERE source_ref=?", (ref,)).fetchone()
        if row:
            return {**dict(row), "duplicate": True}
    e = parse(text, today)
    cat = guess_category(e["note"], e["amount_cents"], tax, merchants)
    cur = conn.execute("INSERT INTO entries(created_at, updated_at, date, amount_cents, note, category, cat_state, source, source_ref, state) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)", (stamp, stamp, e["date"], e["amount_cents"], e["note"], cat, "suggested", source, ref, "open"))
    row = conn.execute("SELECT * FROM entries WHERE id=?", (cur.lastrowid,)).fetchone()
    return {**dict(row), "duplicate": False}
