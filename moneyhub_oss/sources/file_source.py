
import csv
import errno
import hashlib
import json
import math
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path

from ..source import MAX_CENTS
from . import presets
from . import store
from . import SourceNotConfigured

FILE_NAME = "MONEYHUB_IMPORT_FILE"
FORMAT_NAME = "MONEYHUB_IMPORT_FORMAT"
MAP_NAME = "MONEYHUB_IMPORT_MAP"
PRESET_NAME = "MONEYHUB_IMPORT_PRESET"
ACCOUNT_NAME = "MONEYHUB_IMPORT_ACCOUNT"
INSTITUTION_NAME = "MONEYHUB_IMPORT_NAME"
CURRENCY_NAME = "MONEYHUB_IMPORT_CURRENCY"
ENV = "file"
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 20000
FIELDS = ("date", "amount", "description")
DEFAULT_MAP = {"date": "date", "amount": "amount", "description": "description"}
_TAG = re.compile(r"<([A-Za-z0-9.]+)>([^<\r\n]*)")


class SourceError(Exception):
    pass


def item_id_for(institution: str, account: str) -> str:
    raw = f"{institution}\x00{account}".encode()
    return "imp_" + hashlib.sha256(raw).hexdigest()[:16]


def _grouped(body: str, decimal: str) -> bool:
    group = "." if decimal == "," else ","
    point = "," if decimal == "," else "."
    if group not in body:
        return True
    if point in body and body.index(point) < body.index(group):
        return False
    whole, _, _fraction = body.partition(point)
    parts = whole.split(group)
    if not parts[0].isdigit() or len(parts[0]) > 3:
        return False
    return all(len(part) == 3 and part.isdigit() for part in parts[1:])


def parse_amount(raw, decimal: str = ".") -> int | None:
    text = str(raw or "").strip().replace(" ", "")
    text = re.sub(r"[$£€¥]", "", text)
    negative = text.startswith("(") and text.endswith(")")
    body = text.strip("()")
    if not re.fullmatch(r"[-+]?[\d,.]+", body):
        return None
    unsigned = body[1:] if body[:1] in ("-", "+") else body
    if not _grouped(unsigned, decimal):
        return None
    if decimal == ",":
        body = body.replace(".", "").replace(",", ".")
    else:
        body = body.replace(",", "")
    try:
        value = float(body)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    cents = int(round((-value if negative else value) * 100))
    if abs(cents) > MAX_CENTS:
        return None
    return cents


def parse_day(raw, fmt: str):
    try:
        day = datetime.strptime(str(raw or "").strip(), fmt).date()
    except ValueError:
        return None
    # Two-digit years read with a four-digit format land in the first century.
    return day if day.year >= 1900 else None


def _declares_1252(data: bytes) -> bool:
    head = data[:4096]
    cut = head.upper().find(b"<OFX>")
    if cut >= 0:
        head = head[:cut]
    return bool(re.search(rb"CHARSET\s*:\s*1252", head, re.I))


def decode_text(data: bytes, fmt: str = "") -> str:
    if fmt in ("ofx", "qfx") and _declares_1252(data):
        return data.decode("cp1252", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def read_statement(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        raise SourceNotConfigured(f"file: the import file {path} does not exist") from None
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise SourceError("file: the import file is a symlink") from None
        raise SourceError(f"file: the import file cannot be read: {e.strerror}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SourceError("file: the import file is not a regular file")
        limit = MAX_BYTES + 1
        chunks, total = [], 0
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > MAX_BYTES:
        raise SourceError("file: the import file is larger than 8 MB")
    return data


def _row(account: str, item_id: str, day, cents: int, name: str | None, currency: str, txn_id: str) -> dict:
    return {"transaction_id": txn_id, "account_id": account, "item_id": item_id, "date": day.isoformat(),
            "authorized_date": None, "amount_cents": cents, "currency": currency, "name": name,
            "merchant_name": None, "pending": 0, "pending_transaction_id": None, "category_primary": None,
            "category_detailed": None, "payment_channel": None, "logo_url": None, "website": None}


def _account(account: str, name: str, currency: str, balance=None) -> dict:
    return {"account_id": account, "name": name[:200], "official_name": None, "type": None, "subtype": None,
            "mask": None, "balances": {"current": balance, "available": None, "limit": None,
                                       "iso_currency_code": currency}}


def load(st, got: dict, currency: str, institution: str | None) -> tuple[dict, str]:
    txns = got["transactions"]
    if not txns:
        raise SourceError("file: the import file has no transactions")
    accounts = {a for a in got["accounts"] if a}
    if len(accounts) > 1:
        raise SourceError("file: import one account per statement")
    if not accounts or any(not str(t.get("account_id") or "").strip() for t in txns):
        raise SourceError("file: give this account a name and use it for every statement from this account")
    account = sorted(accounts)[0]
    bank = got.get("institution") or institution or "Imported statement"
    if any(t["account_id"] != account for t in txns):
        raise SourceError("file: import one account per statement")
    if "\0" in bank or "\0" in account:
        raise SourceError("file: invalid bank or account")
    with st.transaction():
        return _save_statement(st, bank, account, got, currency)


CONFLICT = "file: account records conflict. Save a backup now. Restore a copy from before the mix-up and import the original statements one account at a time."


def _stored_nickname(st, bank, account):
    # The original spelling is part of both the account and transaction keys.
    def folded(value):
        return " ".join(value.split()).lower()

    matches = []
    for item, key, name in st.db.execute(
            "SELECT item_id, account_id, name FROM accounts JOIN items USING(item_id) "
            "WHERE env='file' AND institution_name=?", (bank,)):
        original = key if item_id_for(bank, key) == item else name
        if original and folded(original) == folded(account) and item_id_for(bank, original) == item:
            matches.append(original)
    if account in matches:
        return account
    if len(matches) > 1:
        raise SourceError("file: this nickname matches more than one account. Type one of these exactly: "
                          + ", ".join(f"“{name}”" for name in sorted(matches)) + ".")
    return matches[0] if matches else account


def _save_statement(st, bank, account, got, currency):
    supplied = account
    if got.get("nickname"):
        account = _stored_nickname(st, bank, account)
    item = item_id_for(bank, account)
    scope = "file_" + hashlib.sha256(f"{bank}\0{account}".encode()).hexdigest()
    existing = st.db.execute(
        "SELECT env, institution_name, account_id FROM items LEFT JOIN accounts USING(item_id) WHERE item_id=?",
        (item,)).fetchall()
    # Use the old keys in place so classifications, notes and receipt links stay valid.
    legacy = existing == [(ENV, bank, account)]
    if existing and not legacy and existing != [(ENV, bank, scope)]:
        raise SourceError(CONFLICT)
    dest = account if legacy else scope
    if st.db.execute("SELECT 1 FROM accounts WHERE account_id=? AND item_id<>?", (dest, item)).fetchone():
        raise SourceError(CONFLICT)
    if st.db.execute("SELECT 1 FROM transactions WHERE (account_id=? AND item_id<>?) OR "
                     "(item_id=? AND account_id<>?)", (dest, item, item, dest)).fetchone():
        raise SourceError(CONFLICT)

    if (any(t.get("currency") != currency for t in got["transactions"]) or st.db.execute(
            "SELECT 1 FROM balances WHERE account_id=? AND currency IS NOT ? "
            "UNION ALL SELECT 1 FROM transactions WHERE account_id=? AND currency IS NOT ? LIMIT 1",
            (dest, currency, dest, currency)).fetchone()):
        if st.db.execute(
                "SELECT count(*) > 1 FROM (SELECT currency FROM balances WHERE account_id=? "
                "UNION SELECT currency FROM transactions WHERE account_id=?)", (dest, dest)).fetchone()[0]:
            raise SourceError("file: this account has mixed currencies. Save a backup now. Restore a copy from before the mix-up, "
                              "then import statements in one currency per account.")
        raise SourceError("file: the currency does not match this account. Check the statement and account.")

    added, modified, seen = [], [], set()
    for txn in got["transactions"]:
        reference = txn["transaction_id"]
        occurrence = txn.get("occurrence", 1)
        if supplied != account:
            if reference.startswith(supplied + ":"):
                reference = account + reference[len(supplied):]
            else:
                cents = txn["amount_cents"] if got["nickname"] == "csv" else -txn["amount_cents"]
                reference = _row_hash(account, txn["date"], cents, txn["name"])
                if occurrence > 1:
                    reference += f":{occurrence}"
        key = "file_" + hashlib.sha256(f"{scope}\0{occurrence}\0{reference}".encode()).hexdigest()
        if legacy and st.db.execute("SELECT 1 FROM transactions WHERE item_id=? AND transaction_id=?",
                                    (item, reference[:200])).fetchone():
            if len(reference) >= 200 or re.search(r":[0-9]+$", reference[len(account) + 1:]):
                raise SourceError("file: a bank reference could match more than one old charge. "
                                  "Use a bank export with unique references and only charges you have not imported yet.")
            key = reference
        if key in seen:
            raise SourceError(CONFLICT)
        seen.add(key)
        owner = st.db.execute("SELECT item_id,account_id FROM transactions WHERE transaction_id=?", (key,)).fetchone()
        if owner and owner != (item, dest):
            raise SourceError(CONFLICT)
        (modified if owner else added).append(dict(txn, transaction_id=key, item_id=item, account_id=dest))

    fetched = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    st.upsert_item(item, ENV, "", None, bank, None, fetched, None)
    label = account if got.get("nickname") or bank == "Imported statement" else bank
    details = _account(dest, label, currency, got.get("balance"))
    details["balances"]["observed_at"] = got.get("observed_at")
    # Without a nickname the file itself names the account, mostly by its number: only the end of that is kept.
    last4 = None if got.get("nickname") else re.search(r"([0-9]{4})\W*$", account)
    details["mask"] = last4[1] if last4 else None
    st.upsert_accounts(item, [details], fetched)
    counts = st.apply_sync(item, added, modified, [], None, replace=False)
    if not existing:
        counts["new_account"] = details["name"]
    return counts, item


def csv_headers(text: str) -> list[str]:
    first = text.splitlines()[0] if text.splitlines() else ""
    try:
        return next(csv.reader([first]))
    except (csv.Error, StopIteration):
        return []


def _amount_or_zero(raw, decimal: str) -> int | None:
    if raw is None or not str(raw).strip():
        return 0
    return parse_amount(raw, decimal)


def _is_pending(raw) -> bool:
    return str(raw or "").strip().lower().startswith("pending")


def _csv_rows(text: str, mapping: dict):
    positional = mapping.get("positional")
    lines = text.splitlines()
    if positional:
        for ordinal, row in enumerate(csv.reader(lines), start=1):
            if not any(str(cell or "").strip() for cell in row):
                continue
            yield ordinal, ordinal, {field: (row[i] if i < len(row) else "")
                                     for i, field in enumerate(positional) if field}
        return
    for ordinal, row in enumerate(csv.DictReader(lines), start=1):
        if not any(str(value or "").strip() for value in row.values() if value is not None):
            continue
        yield ordinal + 1, ordinal, row


def _currency(value: str, expected: str | None = None) -> str:
    code = value.strip().upper()
    if not re.fullmatch("[A-Z]{3}", code):
        raise SourceError("file: give a three-letter currency code for this statement")
    if expected and expected.strip().upper() != code:
        raise SourceError("file: the currency does not match the statement. Check the currency and try again.")
    return code


def _row_hash(account, day, cents, name):
    return hashlib.sha256(f"{account}|{day}|{cents}|{name}".encode()).hexdigest()[:24]


def parse_csv(text: str, mapping: dict, account: str, currency: str | None, institution: str | None) -> dict:
    positional = mapping.get("positional")
    split = bool(mapping.get("debit") or mapping.get("credit"))
    day_fmt = mapping.get("date_format") or "%Y-%m-%d"
    flip = 1 if mapping.get("outflow") == "positive" else -1
    decimal = "," if mapping.get("decimal") == "," else "."
    if not positional:
        headers = csv_headers(text)
        needed = ("date", "description", "debit", "credit") if split else FIELDS
        for field in needed:
            if mapping.get(field) not in headers:
                raise SourceError(f"file: the CSV has no {field} column named {mapping.get(field)!r}")
    currency_column = next((h for h in (positional or headers) if h and h.strip().lower() == "currency"), None)
    if not currency_column:
        currency = _currency(currency or "USD")
    txns, seen = [], {}
    for line, ordinal, row in _csv_rows(text, mapping):
        if ordinal > MAX_ROWS:
            raise SourceError(f"file: the CSV has more than {MAX_ROWS} rows")
        if mapping.get("pending") and _is_pending(row.get(mapping["pending"])):
            continue
        if currency_column:
            currency = _currency(row.get(currency_column) or "", currency)
        if currency == "USD" and any(re.search("[£€¥]", row.get(mapping.get(k)) or "")
                                     for k in ("amount", "debit", "credit") if mapping.get(k)):
            raise SourceError("file: the amount is not in USD. Check the currency and try again.")
        day = parse_day(row.get(mapping["date"]), day_fmt)
        if split:
            debit = _amount_or_zero(row.get(mapping.get("debit")), decimal) if mapping.get("debit") else 0
            credit = _amount_or_zero(row.get(mapping.get("credit")), decimal) if mapping.get("credit") else 0
            cents = None if debit is None or credit is None else abs(debit) - abs(credit)
        else:
            cents = parse_amount(row.get(mapping["amount"]), decimal)
            cents = None if cents is None else flip * cents
        if day is None or cents is None:
            raise SourceError(f"file: the CSV row {line} has no usable date or amount")
        name = str(row.get(mapping["description"]) or "").strip()[:200] or None
        acct = account
        if mapping.get("account") and row.get(mapping["account"]):
            acct = str(row[mapping["account"]]).strip()
        txn_id = f"{acct}:{row.get(mapping['id'])}" if mapping.get("id") and row.get(mapping["id"]) else \
            _row_hash(acct, day, cents, name)
        seen[txn_id] = seen.get(txn_id, 0) + 1
        occurrence = seen[txn_id]
        if occurrence > 1:
            txn_id = f"{txn_id}:{occurrence}"
        txn = _row(acct, "", day, cents, name, currency, txn_id)
        if occurrence > 1:
            txn["occurrence"] = occurrence
        txns.append(txn)
    return {"transactions": txns, "accounts": {t["account_id"] for t in txns}, "institution": institution,
            "currency": currency, "nickname": None if mapping.get("account") else "csv"}


def _fields(block: str) -> dict:
    return {k.upper(): v.strip() for k, v in _TAG.findall(block)}


def parse_ofx(text: str, account: str, currency: str | None, institution: str | None) -> dict:
    idx = text.upper().find("<STMTTRN>")
    header = text[:idx] if idx >= 0 else text
    ids = {m.group(1).strip() for m in re.finditer(r"<ACCTID>([^<\r\n]+)", header, re.I)}
    # A transfer destination inside STMTTRN is not another statement source.
    statements = list(re.finditer(r"<(?:CC|INV)?STMTRS\b[^>]*>", text, re.I))
    sources = list(re.finditer(r"<(?:BANK|CC|INV)ACCTFROM\b[^>]*>", text, re.I))
    if (len(ids) > 1 or len(statements) > 1 or len(sources) > 1
            or any(m.start() >= len(header) for m in statements + sources)):
        raise SourceError("file: import one account per statement")
    nickname = None if ids else "ofx"
    account = ids.pop() if ids else account
    head = _fields(text[:idx] if idx >= 0 else text[:4000])
    for code in re.findall(r"<CURDEF>([^<\r\n]*)", text, re.I):
        currency = _currency(code, currency)
    currency = _currency(currency or "")
    if re.search(r"<CURRENCY>", text, re.I):
        raise SourceError("file: use a statement with one currency for all transactions")
    institution = institution or head.get("ORG")
    block = re.search(r"<LEDGERBAL>(.*?)(?:</LEDGERBAL>|<AVAILBAL>|$)", text, re.S | re.I)
    ledger = _fields(block.group(1)) if block else {}
    balance = ledger.get("BALAMT")
    observed = parse_day(ledger.get("DTASOF", "")[:8], "%Y%m%d")
    if parse_amount(balance) is None:
        balance = None
    txns, seen = [], {}
    parts = re.split(r"<STMTTRN>", text, flags=re.I)[1:]
    for n, part in enumerate(parts, start=1):
        if n > MAX_ROWS:
            raise SourceError(f"file: the statement has more than {MAX_ROWS} transactions")
        f = _fields(part.split("</STMTTRN>")[0])
        stamp = re.match(r"(\d{8})", f.get("DTPOSTED", ""))
        cents = parse_amount(f.get("TRNAMT"))
        day = parse_day(stamp.group(1), "%Y%m%d") if stamp else None
        if not stamp or cents is None or day is None:
            raise SourceError(f"file: the statement transaction {n} has no usable date or amount")
        name = (f.get("NAME") or f.get("MEMO") or f.get("TRNTYPE") or "").strip()[:200] or None
        txn_id = f"{account}:{f.get('FITID')}" if f.get("FITID") else \
            _row_hash(account, day, cents, name)
        seen[txn_id] = seen.get(txn_id, 0) + 1
        occurrence = seen[txn_id]
        if occurrence > 1:
            txn_id = f"{txn_id}:{occurrence}"
        txn = _row(account, "", day, -cents, name, currency, txn_id)
        if occurrence > 1:
            txn["occurrence"] = occurrence
        txns.append(txn)
    return {"transactions": txns, "accounts": {account}, "institution": institution, "currency": currency,
            "balance": balance, "observed_at": observed.isoformat() if observed else None, "nickname": nickname}


class FileSource:
    name = "file"

    def __init__(self, path=None, fmt=None, mapping=None, account=None, institution=None, currency=None,
                 preset=None, store_cls=None):
        self._path, self._fmt, self._mapping = path, fmt, mapping
        self._account, self._institution, self._currency = account, institution, currency
        self._preset = preset
        self._store_cls = store_cls or store.Store

    def settings(self) -> dict:
        env = os.environ
        path = self._path or env.get(FILE_NAME)
        if not path:
            raise SourceNotConfigured(f"file: set {FILE_NAME} to a CSV, OFX or QFX statement")
        path = Path(path).expanduser()
        fmt = (self._fmt or env.get(FORMAT_NAME) or path.suffix.lstrip(".") or "").lower()
        if fmt not in ("csv", "ofx", "qfx"):
            raise SourceNotConfigured(f"file: {str(path)[-40:]!r} has no csv, ofx or qfx format")
        mapping = self._mapping
        if mapping is None and env.get(MAP_NAME):
            try:
                mapping = json.loads(env[MAP_NAME])
            except ValueError:
                raise SourceNotConfigured(f"file: {MAP_NAME} is not JSON") from None
        if mapping is not None and not isinstance(mapping, dict):
            raise SourceNotConfigured(f"file: {MAP_NAME} must be a JSON object")
        preset_name = self._preset or env.get(PRESET_NAME)
        used = None
        if preset_name:
            if mapping is not None:
                raise SourceNotConfigured("file: give a CSV preset or a map, not both")
            try:
                preset = presets.get(preset_name)
            except KeyError as e:
                raise SourceNotConfigured(f"file: {e}") from None
            if fmt != "csv":
                raise SourceNotConfigured("file: a CSV preset needs a CSV statement")
            used = preset.name
        return {"path": path, "fmt": fmt, "mapping": mapping, "preset": used,
                "account": self._account or env.get(ACCOUNT_NAME) or "",
                "institution": self._institution or env.get(INSTITUTION_NAME) or None,
                "currency": self._currency or env.get(CURRENCY_NAME)}

    def open_store(self, cfg):
        path = Path(cfg.bank_db)
        return self._store_cls(path.parent, name=path.name)

    def sync(self, cfg) -> dict:
        s = self.settings()
        path = s["path"]
        text = decode_text(read_statement(path), s["fmt"])
        mapping = s["mapping"]
        if s["preset"]:
            mapping = presets.mapping_for(presets.get(s["preset"]), csv_headers(text))
        if mapping is None:
            mapping = dict(DEFAULT_MAP)
        if s["fmt"] == "csv":
            got = parse_csv(text, mapping, s["account"], s["currency"], s["institution"])
        else:
            got = parse_ofx(text, s["account"], s["currency"], s["institution"])
        st = self.open_store(cfg)
        started = store.now()
        try:
            counts, item_id = load(st, got, got["currency"], s["institution"])
            counts.pop("new_account", None)
            st.record_run(item_id, started, True, counts, None)
            return counts
        finally:
            st.close()
