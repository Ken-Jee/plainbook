from __future__ import annotations

import os
import re
import shutil
import subprocess
import zlib
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..sizes import size_text

MAX_OUTPUT = 200 * 1024
MAX_INPUT = 25 * 1024 * 1024
MAX_STREAM = 2 * 1024 * 1024
MAX_INFLATED = 10 * 1024 * 1024
MAX_STREAMS = 2000
MAX_TEXT_OPS = 200_000
PDF_PAGES = 500
PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
TEXT_RE = re.compile(r"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]+>|T\*|Td|TD|Tj|TJ|\[|\]", re.S)
TJ_RE = re.compile(r"(?<![A-Za-z])T[jJ](?![A-Za-z])")
MAX_LOOKBACK = 4096
ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "(": "(", ")": ")", "\\": "\\"}


class OcrError(Exception):
    pass


class OcrTimeout(OcrError):
    pass


class OcrLimit(OcrError):
    pass


@runtime_checkable
class OcrBackend(Protocol):
    def available(self) -> bool:
        ...

    def text(self, path: Path) -> str:
        ...


class NullBackend:
    def available(self) -> bool:
        return False

    def text(self, path: Path) -> str:
        raise OcrError("OCR is off")


class TesseractBackend:
    def __init__(self, binary: str = "tesseract", timeout: float = 30, max_output: int = MAX_OUTPUT, env=None):
        self.binary = binary
        self.timeout = timeout
        self.max_output = max_output
        self.env = env

    def _environ(self):
        return self.env if self.env is not None else os.environ

    def available(self) -> bool:
        return self._environ().get("MONEYHUB_OCR") == "1" and shutil.which(self.binary) is not None

    def text(self, path: Path) -> str:
        if not self.available():
            raise OcrError("OCR is off")
        source = Path(path)
        if source.is_symlink() or not source.is_file():
            raise OcrError("OCR: the input is not a regular file")
        command = [shutil.which(self.binary) or self.binary, str(source.resolve()), "stdout"]
        try:
            done = subprocess.run(command, shell=False, timeout=self.timeout, capture_output=True, check=False)
        except subprocess.TimeoutExpired:
            raise OcrTimeout(f"OCR: tesseract timed out after {self.timeout:g} seconds") from None
        except OSError as e:
            raise OcrError(f"OCR: tesseract failed: {e.strerror}") from None
        if done.returncode != 0:
            detail = done.stderr.decode("utf-8", "replace").strip()[:240]
            raise OcrError(f"OCR: tesseract exited {done.returncode}: {detail}")
        return done.stdout[:self.max_output].decode("utf-8", "replace")


def backend_from_env(env=None) -> OcrBackend:
    backend = TesseractBackend(env=env)
    return backend if backend.available() else NullBackend()


def _unescape(value: str) -> str:
    out = []
    i = 0
    while i < len(value):
        char = value[i]
        if char != "\\":
            out.append(char)
            i += 1
            continue
        i += 1
        if i >= len(value):
            break
        char = value[i]
        if char in "01234567":
            start = i
            while i < len(value) and i < start + 3 and value[i] in "01234567":
                i += 1
            out.append(chr(int(value[start:i], 8)))
            continue
        if char == "\n":
            i += 1
            continue
        out.append(ESCAPES.get(char, char))
        i += 1
    return "".join(out)


def _string(token: str) -> str:
    if token.startswith("("):
        return _unescape(token[1:-1])
    digits = re.sub(r"\s+", "", token[1:-1])
    if len(digits) % 2:
        digits += "0"
    try:
        return bytes.fromhex(digits).decode("latin-1")
    except ValueError:
        return ""


def _block_lines(block: str) -> list[str]:
    lines: list[str] = []
    current: list[str] = []

    def flush() -> None:
        text = "".join(current)
        current.clear()
        if text.strip():
            lines.extend(text.splitlines() or [text])

    for match in TEXT_RE.finditer(block):
        token = match.group(0)
        if token in ("[", "]", "Tj", "TJ"):
            continue
        if token in ("T*", "Td", "TD"):
            flush()
            continue
        current.append(_string(token))
    flush()
    return lines


def _inflate(body: bytes, limit: int, message: str) -> bytes | None:
    try:
        out = zlib.decompressobj().decompress(body, limit + 1)
    except zlib.error:
        return None
    if len(out) > limit:
        raise OcrLimit(message)
    return out


def _dict_before(data: bytes, at: int) -> bytes:
    limit = max(0, at - MAX_LOOKBACK)
    pos = at
    while pos > limit and data[pos - 1] in b" \t\r\n\f\v":
        pos -= 1
    if pos - 2 < limit or data[pos - 2:pos] != b">>":
        return b""
    depth = 1
    pos -= 2
    while pos - 2 >= limit:
        pair = data[pos - 2:pos]
        if pair == b">>":
            depth += 1
            pos -= 2
            continue
        if pair == b"<<":
            depth -= 1
            pos -= 2
            if depth == 0:
                return data[pos:at]
            continue
        pos -= 1
    return b""


def _word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _find_word(text: str, word: str, start: int) -> int:
    pos = start
    while True:
        found = text.find(word, pos)
        if found < 0:
            return -1
        after = found + len(word)
        before_ok = found == 0 or not _word_char(text[found - 1])
        after_ok = after >= len(text) or not _word_char(text[after])
        if before_ok and after_ok:
            return found
        pos = found + 1


def _blocks(text: str):
    position = 0
    while True:
        start = _find_word(text, "BT", position)
        if start < 0:
            return
        end = _find_word(text, "ET", start + 2)
        if end < 0:
            return
        yield text[start + 2:end]
        position = end + 2


def _streams(data: bytes) -> list[bytes]:
    out = []
    inflated = 0
    count = 0
    pos = 0
    while True:
        found = data.find(b"stream", pos)
        if found < 0:
            break
        pos = found + 6
        if data[max(0, found - 3):found] == b"end":
            continue
        head = _dict_before(data, found)
        if not head:
            continue
        body_start = found + 6
        if data[body_start:body_start + 2] == b"\r\n":
            body_start += 2
        elif data[body_start:body_start + 1] == b"\n":
            body_start += 1
        end = data.find(b"endstream", body_start)
        if end < 0:
            break
        body = data[body_start:end]
        if body.endswith(b"\r\n"):
            body = body[:-2]
        elif body.endswith(b"\n"):
            body = body[:-1]
        pos = end + 9
        count += 1
        if count > MAX_STREAMS:
            raise OcrLimit(f"OCR: the PDF has more than {MAX_STREAMS} streams")
        if b"/Filter" in head:
            if b"/FlateDecode" not in head:
                continue
            room = MAX_INFLATED - inflated
            limit = MAX_STREAM if room > MAX_STREAM else max(room, 0)
            message = (f"OCR: a PDF stream inflates past the {MAX_STREAM} byte limit" if limit == MAX_STREAM
                       else f"OCR: the PDF inflates past the {MAX_INFLATED} byte limit")
            got = _inflate(body, limit, message)
            if got is None:
                continue
            inflated += len(got)
            body = got
        out.append(body)
    return out


def read_pdf_text(path: Path, max_pages: int | None = None) -> list[str]:
    source = Path(path)
    with open(source, "rb") as handle:
        data = handle.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise OcrLimit(f"OCR: the PDF is larger than {size_text(MAX_INPUT)}")
    if not data.startswith(b"%PDF-"):
        raise OcrError("OCR: the file is not a PDF")
    limit = PDF_PAGES if max_pages is None else max_pages
    pages = len(PAGE_RE.findall(data))
    if pages > limit:
        raise OcrLimit(f"OCR: the PDF has {pages} pages; the limit is {limit}")
    lines: list[str] = []
    used = 0
    operations = 0
    for stream in _streams(data):
        pages += len(PAGE_RE.findall(stream))
        if pages > limit:
            raise OcrLimit(f"OCR: the PDF has {pages} pages; the limit is {limit}")
        text = stream.decode("latin-1")
        operations += sum(1 for _ in TJ_RE.finditer(text))
        if operations > MAX_TEXT_OPS:
            raise OcrLimit(f"OCR: the PDF has more than {MAX_TEXT_OPS} text operations")
        for block in _blocks(text):
            for line in _block_lines(block):
                used += len(line) + 1
                if used > MAX_OUTPUT:
                    raise OcrLimit(f"OCR: the PDF text is larger than {size_text(MAX_OUTPUT)}")
                lines.append(line)
    return lines
