
import csv
import errno
import hashlib
import json
import math
import os
import re
import stat
from datetime import datetime
from pathlib import Path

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
MAX_CENTS = 2 ** 63 - 1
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
        return datetime.strptime(str(raw or "").strip(), fmt).date()
    except ValueError:
        return None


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
        raise SourceNotConfigured("file: the import file does not exist") from None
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
    return {"transaction_id": txn_id[:200], "account_id": account, "item_id": item_id, "date": day.isoformat(),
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
    if not accounts:
        raise SourceError("file: the import file names no account")
    account = sorted(accounts)[0]
    bank = got.get("institution") or institution or "Imported statement"
    item_id = item_id_for(bank, account)
    for t in txns:
        t["item_id"] = item_id
    known = {r[0] for r in st.db.execute("SELECT transaction_id FROM transactions WHERE item_id=?",
                                         (item_id,))}
    added = [t for t in txns if t["transaction_id"] not in known]
    modified = [t for t in txns if t["transaction_id"] in known]
    fetched = store.now()
    st.upsert_item(item_id, ENV, "", None, bank, None, fetched, None)
    st.upsert_accounts(item_id, [_account(account, bank, currency, got.get("balance"))], fetched)
    counts = st.apply_sync(item_id, added, modified, [], None, replace=False)
    return counts, item_id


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


def parse_csv(text: str, mapping: dict, account: str, currency: str, institution: str | None) -> dict:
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
    txns, seen = [], {}
    for line, ordinal, row in _csv_rows(text, mapping):
        if ordinal > MAX_ROWS:
            raise SourceError(f"file: the CSV has more than {MAX_ROWS} rows")
        if mapping.get("pending") and _is_pending(row.get(mapping["pending"])):
            continue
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
            acct = str(row[mapping["account"]]).strip()[:80]
        txn_id = f"{acct}:{row.get(mapping['id'])}" if mapping.get("id") and row.get(mapping["id"]) else \
            hashlib.sha256(f"{acct}|{day}|{cents}|{name}".encode()).hexdigest()[:24]
        seen[txn_id] = seen.get(txn_id, 0) + 1
        if seen[txn_id] > 1:
            txn_id = f"{txn_id}:{seen[txn_id]}"
        txns.append(_row(acct, "", day, cents, name, currency, txn_id))
    return {"transactions": txns, "accounts": {t["account_id"] for t in txns}, "institution": institution}


def _fields(block: str) -> dict:
    return {k.upper(): v.strip() for k, v in _TAG.findall(block)}


def parse_ofx(text: str, account: str, currency: str, institution: str | None) -> dict:
    idx = text.upper().find("<STMTTRN>")
    header = text[:idx] if idx >= 0 else text
    ids = {m.group(1).strip() for m in re.finditer(r"<ACCTID>([^<\r\n]+)", header, re.I)}
    if len(ids) > 1 or len(re.findall(r"<BANKACCTFROM>", text, re.I)) > 1:
        raise SourceError("file: import one account per statement")
    account = ids.pop() if ids else account
    head = _fields(text[:idx] if idx >= 0 else text[:4000])
    currency = head.get("CURDEF") or currency
    institution = institution or head.get("ORG")
    block = re.search(r"<LEDGERBAL>(.*?)(?:</LEDGERBAL>|<AVAILBAL>|$)", text, re.S | re.I)
    balance = _fields(block.group(1)).get("BALAMT") if block else None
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
            hashlib.sha256(f"{account}|{day}|{cents}|{name}".encode()).hexdigest()[:24]
        seen[txn_id] = seen.get(txn_id, 0) + 1
        if seen[txn_id] > 1:
            txn_id = f"{txn_id}:{seen[txn_id]}"
        txns.append(_row(account, "", day, -cents, name, currency, txn_id))
    return {"transactions": txns, "accounts": {account}, "institution": institution, "balance": balance}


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
                "account": self._account or env.get(ACCOUNT_NAME) or "imported",
                "institution": self._institution or env.get(INSTITUTION_NAME) or None,
                "currency": self._currency or env.get(CURRENCY_NAME) or "USD"}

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
            counts, item_id = load(st, got, s["currency"], s["institution"])
            st.record_run(item_id, started, True, counts, None)
            return counts
        finally:
            st.close()
