from __future__ import annotations

import re
from pathlib import Path

from ..receipts import grammar as receipt_grammar, parse as receipt_parse
from ..sources import file_source
from . import ocr
from .parsers import ParseResult, ParserError

NAME = "receipt_text"
VERSION = "1"
TEXT_SUFFIXES = frozenset({".txt"})
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".heic"})
MAX_TEXT = 2 * 1024 * 1024


def _read_text(path: Path) -> str:
    with open(path, "rb") as handle:
        raw = handle.read(MAX_TEXT + 1)
    return file_source.decode_text(raw[:MAX_TEXT], "txt")


def looks_like_receipt(text: str) -> bool:
    lines = [receipt_parse.norm(line) for line in text.splitlines()]
    joined = "\n".join(lines)
    if not re.search(r"\b(?:TOTAL|AMOUNT DUE|BALANCE DUE)\b", joined):
        return False
    if "SUBTOTAL" in joined:
        return True
    priced = 0
    for line in lines:
        if re.search(r"[A-Z]{3}", line) and receipt_parse.last_price(line, False)[0] is not None:
            priced += 1
    return priced >= 2


class ReceiptTextParser:
    name = NAME
    version = VERSION

    def __init__(self, ocr_backend: ocr.OcrBackend | None = None, max_pages: int | None = None, grammar: str | None = None):
        self.ocr = ocr_backend or ocr.NullBackend()
        self.grammar = "v2" if grammar == "v2" else "v1"
        self.max_pages = max_pages
        self._texts: dict[tuple[str, int, int], str] = {}

    def _key(self, path: Path) -> tuple[str, int, int]:
        try:
            info = Path(path).stat()
        except OSError:
            return (str(path), -1, -1)
        return (str(path), info.st_mtime_ns, info.st_size)

    def _cached(self, path: Path) -> str | None:
        return self._texts.get(self._key(path))

    def _remember(self, path: Path, text: str) -> str:
        if len(self._texts) > 32:
            self._texts.clear()
        self._texts[self._key(path)] = text
        return text

    def _text(self, path: Path) -> str:
        path = Path(path)
        cached = self._cached(path)
        if cached is not None:
            return cached
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            return self._remember(path, _read_text(path))
        if suffix == ".pdf":
            lines = ocr.read_pdf_text(path, self.max_pages)
            text = "\n".join(lines)
            if text.strip():
                return self._remember(path, text)
            if not self.ocr.available():
                raise ParserError("receipt_text: the PDF has no text and OCR is off")
            return self._remember(path, self.ocr.text(path))
        if suffix in IMAGE_SUFFIXES:
            if not self.ocr.available():
                raise ParserError("receipt_text: OCR is off")
            return self._remember(path, self.ocr.text(path))
        raise ParserError(f"receipt_text: {suffix or 'no extension'} is not a receipt file")

    def detect(self, path: Path) -> float:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            try:
                return 0.7 if looks_like_receipt(self._text(path)) else 0.0
            except (OSError, ocr.OcrError):
                return 0.0
        if suffix == ".pdf":
            try:
                lines = ocr.read_pdf_text(path, self.max_pages)
            except (OSError, ocr.OcrError):
                return 0.0
            text = "\n".join(lines)
            if text.strip():
                return 0.7 if looks_like_receipt(text) else 0.0
            return 0.55 if self.ocr.available() else 0.0
        if suffix in IMAGE_SUFFIXES:
            return 0.55 if self.ocr.available() else 0.0
        return 0.0

    def parse_text(self, text: str) -> dict:
        lines = text.splitlines()
        reading = receipt_grammar.parse_v2("ocr", lines) if self.grammar == "v2" else receipt_parse.parse("ocr", lines)
        if reading.total is None:
            raise ParserError("receipt_text: no receipt total was found")
        store = (reading.ident.get("name") or "").strip()
        if not store:
            for raw in text.splitlines():
                candidate = receipt_parse.normalize_desc(raw)
                if candidate and len(candidate) >= 3 and not re.search(r"\d", candidate):
                    store = candidate[:80]
                    break
        stamp = reading.ident.get("dt")
        taxes = [amount for _, amount, _ in reading.taxes.values() if amount is not None]
        items = []
        for item in reading.items:
            items.append({"description": receipt_parse.normalize_desc(item.desc)[:120],
                          "amount_cents": item.price,
                          "discount_cents": item.disc or 0,
                          "quantity": item.qty[0] if item.qty else 1})
        document = {"store": store or None, "date": stamp[:10] if stamp else None,
                    "total_cents": reading.total, "tax_cents": sum(taxes) if taxes else 0,
                    "items": items, "untrusted_text": text}
        if reading.grammar == "v2":
            document.update({"grammar": "v2", "pack": reading.template, "receipt_discount_cents": reading.rdisc,
                             "pack_checks_failed": receipt_grammar.pack_checks(reading, reading.template)})
        return document

    def parse(self, path: Path):
        document = self.parse_text(self._text(Path(path)))
        return ParseResult(rows=[document], schema_version=1, kind="receipt")
