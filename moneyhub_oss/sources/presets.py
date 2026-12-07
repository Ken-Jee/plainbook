from __future__ import annotations

from dataclasses import dataclass

BANK = "bank"
CARD = "card"
PRESET_CONFIDENCE = 0.6
USER_MAP_CONFIDENCE = 0.9
UNVERIFIED_NOTE = "(unverified layout)"
DEFAULT_DATE_FORMAT = "%m/%d/%Y"
FIELDS = ("date", "amount", "description", "debit", "credit")


@dataclass(frozen=True)
class Layout:
    headers: tuple[str, ...]
    date: str
    description: str
    amount: str | None = None
    debit: str | None = None
    credit: str | None = None
    pending: str | None = None


@dataclass(frozen=True)
class Positional:
    fields: tuple[str | None, ...]


@dataclass(frozen=True)
class Preset:
    name: str
    sign: str
    layouts: tuple[Layout, ...] = ()
    positional: Positional | None = None
    date_format: str = DEFAULT_DATE_FORMAT
    verified: bool = False


PRESETS = (
    Preset(
        name="signed-amount",
        sign=BANK,
        layouts=(
            Layout(headers=("Details", "Posting Date", "Description", "Amount", "Type", "Balance",
                            "Check or Slip #"),
                   date="Posting Date", description="Description", amount="Amount"),
            Layout(headers=("Date", "Description", "Amount", "Running Bal."),
                   date="Date", description="Description", amount="Amount"),
        ),
    ),
    Preset(
        name="debit-credit",
        sign=BANK,
        layouts=(
            Layout(headers=("Transaction Date", "Posted Date", "Card No.", "Description", "Category",
                            "Debit", "Credit"),
                   date="Transaction Date", description="Description", debit="Debit", credit="Credit"),
            Layout(headers=("Status", "Date", "Description", "Debit", "Credit"),
                   date="Date", description="Description", debit="Debit", credit="Credit", pending="Status"),
        ),
    ),
    Preset(
        name="card-positive",
        sign=CARD,
        layouts=(
            Layout(headers=("Date", "Description", "Amount"),
                   date="Date", description="Description", amount="Amount"),
            Layout(headers=("Trans. Date", "Post Date", "Description", "Amount", "Category"),
                   date="Trans. Date", description="Description", amount="Amount"),
        ),
    ),
    Preset(
        name="positional-no-header",
        sign=BANK,
        positional=Positional(fields=("date", "amount", None, None, "description")),
    ),
    Preset(
        name="quoted-withdrawal-deposit",
        sign=BANK,
        layouts=(
            Layout(headers=("Posting Date", "Description", "Withdrawal", "Deposit", "Balance"),
                   date="Posting Date", description="Description", debit="Withdrawal", credit="Deposit"),
        ),
    ),
    Preset(
        name="iso-date-signed",
        sign=BANK,
        date_format="%Y-%m-%d",
        layouts=(
            Layout(headers=("Date", "Description", "Category", "Amount", "Balance"),
                   date="Date", description="Description", amount="Amount"),
        ),
    ),
    Preset(
        name="card-clearing-date",
        sign=CARD,
        layouts=(
            Layout(headers=("Transaction Date", "Clearing Date", "Description", "Merchant", "Category",
                            "Type", "Amount (USD)", "Purchased By"),
                   date="Transaction Date", description="Description", amount="Amount (USD)"),
        ),
    ),
)

BY_NAME = {preset.name: preset for preset in PRESETS}


def names() -> list[str]:
    return sorted(BY_NAME)


def get(name: str) -> Preset:
    try:
        return BY_NAME[name]
    except KeyError:
        raise KeyError(f"unknown preset {name!r}; choose one of {', '.join(names())}") from None


def _folds(headers) -> list[str]:
    return [str(header).strip().lower() for header in headers]


def _exact(headers, layout: Layout) -> bool:
    folds = _folds(headers)
    if len(folds) != len(layout.headers):
        return False
    return all(fold == expected.strip().lower() for fold, expected in zip(folds, layout.headers))


def detect(headers) -> Preset | None:
    for preset in PRESETS:
        for layout in preset.layouts:
            if _exact(headers, layout):
                return preset
    return None


def _column(name: str, headers) -> str:
    lookup = {str(header).strip().lower(): str(header).strip() for header in headers}
    return lookup.get(name.strip().lower(), name)


def _mapping(preset: Preset, layout: Layout, headers) -> dict:
    mapping = {"date": _column(layout.date, headers), "description": _column(layout.description, headers),
               "date_format": preset.date_format,
               "outflow": "positive" if preset.sign == CARD else "negative"}
    if layout.debit is not None:
        mapping["debit"] = _column(layout.debit, headers)
        mapping["credit"] = _column(layout.credit, headers)
    else:
        mapping["amount"] = _column(layout.amount, headers)
    if layout.pending is not None:
        mapping["pending"] = _column(layout.pending, headers)
    return mapping


def mapping_for(preset: Preset, headers=None) -> dict:
    headers = list(headers or [])
    if preset.positional is not None:
        mapping = {"positional": list(preset.positional.fields), "date_format": preset.date_format,
                   "outflow": "positive" if preset.sign == CARD else "negative"}
        for field in FIELDS:
            if field in preset.positional.fields:
                mapping[field] = field
        return mapping
    for layout in preset.layouts:
        if _exact(headers, layout):
            return _mapping(preset, layout, headers)
    return _mapping(preset, preset.layouts[0], headers)


def mapping(name: str, headers=None) -> dict:
    return mapping_for(get(name), headers)
