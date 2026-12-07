from __future__ import annotations

import re
import unicodedata

from . import queries

VERSION = 1
WIDGETS = ("stat", "list", "bar", "line", "calendar", "table", "note")
MAX_PAGES = 10
MAX_CARDS = 30
MAX_TITLE = 80
MAX_NOTE = 2000
ID_PATTERN = re.compile(r"^[a-z0-9-]{1,40}$")

_LAYOUT_KEYS = {"version", "pages"}
_PAGE_KEYS = {"id", "title", "cards"}
_CARD_KEYS = {"id", "title", "widget", "query", "options"}
_NOTE_KEYS = {"text"}
_BANNED = ("<", "javascript:", "http")


class SchemaError(ValueError):
    pass


def _object(value, allowed: set, where: str) -> dict:
    if not isinstance(value, dict):
        raise SchemaError(f"{where} must be a JSON object")
    unknown = sorted(set(value) - allowed, key=str)
    if unknown:
        raise SchemaError(f"{where} has unknown key {str(unknown[0])[:40]}")
    return value


def view_id(value) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise SchemaError("a view id must match ^[a-z0-9-]{1,40}$")
    return value


def _plain(value: str, where: str, multiline: bool = False) -> None:
    for ch in value:
        category = unicodedata.category(ch)
        if category in ("Cf", "Cc") and not (multiline and ch == "\n"):
            raise SchemaError(f"{where} must be plain text")
    if not any(not ch.isspace() and unicodedata.category(ch)[0] != "C" for ch in value):
        raise SchemaError(f"{where} must not be empty")


def title(value, where: str = "title", limit: int = MAX_TITLE) -> str:
    if not isinstance(value, str):
        raise SchemaError(f"{where} must be text")
    if len(value) > limit:
        raise SchemaError(f"{where} is longer than {limit} characters")
    _plain(value, where)
    lowered = value.lower()
    if any(bad in lowered for bad in _BANNED):
        raise SchemaError(f"{where} must be plain text, not markup or a link")
    return value


def _card(card, seen: set) -> dict:
    _object(card, _CARD_KEYS, "card")
    for key in ("id", "title", "widget"):
        if key not in card:
            raise SchemaError(f"card is missing {key}")
    ident = view_id(card["id"])
    if ident in seen:
        raise SchemaError(f"duplicate card id {ident}")
    seen.add(ident)
    name = title(card["title"], "card title")
    widget = card["widget"]
    if widget not in WIDGETS:
        raise SchemaError(f"widget must be one of {', '.join(WIDGETS)}")
    options = card.get("options")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise SchemaError("card options must be a JSON object")
    if widget == "note":
        if "query" in card:
            raise SchemaError("note cards take options.text, not a query")
        _object(options, _NOTE_KEYS, "note options")
        if "text" not in options:
            raise SchemaError("note cards need options.text")
        text = options["text"]
        if not isinstance(text, str):
            raise SchemaError("note text must be text")
        if len(text) > MAX_NOTE:
            raise SchemaError(f"note text is longer than {MAX_NOTE} characters")
        _plain(text, "note text", multiline=True)
        lowered = text.lower()
        if any(bad in lowered for bad in _BANNED):
            raise SchemaError("note text must be plain text, not markup or a link")
        return {"id": ident, "title": name, "widget": widget, "options": {"text": text}}
    if options:
        raise SchemaError("only note cards take options")
    if "query" not in card:
        raise SchemaError("a data card needs a query")
    try:
        query = queries.normalise(card["query"])
    except queries.QueryError as exc:
        raise SchemaError(str(exc)) from None
    return {"id": ident, "title": name, "widget": widget, "query": query}


def normalise(layout) -> dict:
    _object(layout, _LAYOUT_KEYS, "layout")
    if "version" not in layout or "pages" not in layout:
        raise SchemaError("a layout needs version and pages")
    version = layout["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != VERSION:
        raise SchemaError(f"version must be {VERSION}")
    pages_in = layout["pages"]
    if not isinstance(pages_in, list):
        raise SchemaError("pages must be a list")
    if not pages_in:
        raise SchemaError("a layout needs at least one page")
    if len(pages_in) > MAX_PAGES:
        raise SchemaError(f"a layout holds at most {MAX_PAGES} pages")
    pages = []
    seen_pages: set[str] = set()
    for page in pages_in:
        _object(page, _PAGE_KEYS, "page")
        for key in ("id", "title", "cards"):
            if key not in page:
                raise SchemaError(f"page is missing {key}")
        ident = view_id(page["id"])
        if ident in seen_pages:
            raise SchemaError(f"duplicate page id {ident}")
        seen_pages.add(ident)
        name = title(page["title"], "page title")
        cards_in = page["cards"]
        if not isinstance(cards_in, list):
            raise SchemaError("cards must be a list")
        if len(cards_in) > MAX_CARDS:
            raise SchemaError(f"a page holds at most {MAX_CARDS} cards")
        cards = []
        seen_cards: set[str] = set()
        for card in cards_in:
            cards.append(_card(card, seen_cards))
        pages.append({"id": ident, "title": name, "cards": cards})
    return {"version": VERSION, "pages": pages}


def validate(layout) -> None:
    normalise(layout)
