from __future__ import annotations

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "moneyhub_oss" / "static"
CSS_FILES = ("tokens.css", "app.css", "charts.css")


def _text(name: str) -> str:
    return re.sub(r"/\*.*?\*/", "", (STATIC / name).read_text(), flags=re.S)


def rules(name: str, raw: str | None = None) -> list[tuple[str, str, str, int]]:
    raw = (STATIC / name).read_text() if raw is None else raw
    text = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), raw, flags=re.S)
    out = []
    for m in re.finditer(r"([^{};]+)\{([^{}]*)\}", text):
        sel = " ".join(m.group(1).split())
        body_at = m.start(2)
        for d in re.finditer(r"([-\w]+)\s*:\s*([^;]+)", m.group(2)):
            line = text.count("\n", 0, body_at + d.start()) + 1
            out.append((sel, d.group(1).strip(), " ".join(d.group(2).split()).replace("!important", "").strip(), line))
    return out


def custom_props() -> dict[str, list[str]]:
    props: dict[str, list[str]] = {}
    for f in CSS_FILES:
        for _sel, p, v, _ in rules(f):
            if p.startswith("--"):
                props.setdefault(p, []).append(v)
    return props


def resolve(value: str, props: dict[str, list[str]], depth: int = 0) -> list[str]:
    if depth > 12:
        raise ValueError(f"var() loop in {value!r}")
    m = re.search(r"var\(\s*(--[-\w]+)\s*(?:,\s*((?:[^()]|\([^()]*\))*))?\)", value)
    if not m:
        return [value]
    alts = props.get(m.group(1)) or ([m.group(2)] if m.group(2) is not None else None)
    if alts is None:
        raise ValueError(f"undefined {m.group(1)}")
    out = []
    for a in alts:
        out += resolve(value[:m.start()] + a + value[m.end():], props, depth + 1)
    return out


UNIT = {"px": 1.0, "rem": 16.0, "em": 16.0}


def _num(tok: str) -> float | None:
    m = re.fullmatch(r"(-?\d*\.?\d+)(px|rem|em)?", tok)
    if not m:
        return None
    return float(m.group(1)) * (UNIT[m.group(2)] if m.group(2) else 1.0)


def _calc(expr: str) -> float | None:
    expr = re.sub(r"env\([^()]*\)", "0px", expr)
    py = re.sub(r"(-?\d*\.?\d+)(px|rem|em)", lambda m: str(float(m.group(1)) * UNIT[m.group(2)]), expr)
    if not re.fullmatch(r"[\d.\s+\-*/()]+", py):
        return None
    return eval(py, {"__builtins__": {}})


def lengths(value: str) -> list[float | str]:
    out: list[float | str] = []
    v = re.sub(r"env\([^()]*\)", "0px", value)
    while True:
        m = re.search(r"calc\(([^()]*(?:\([^()]*\)[^()]*)*)\)", v)
        if not m:
            break
        r = _calc(m.group(1))
        v = v[:m.start()] + (f"{r}px" if r is not None else "§calc§") + v[m.end():]
    v = re.sub(r"env\([^()]*\)", "0px", v)
    v = re.sub(r"\b(?:max|min)\(([^()]*)\)", r" \1 ", v)
    for tok in re.split(r"[\s,]+", v.strip()):
        if not tok or tok in ("auto", "0", "inherit", "initial", "unset", "none"):
            if tok == "0":
                out.append(0.0)
            continue
        n = _num(tok)
        out.append(round(n, 3) if n is not None else tok)
    return out


def inline_styles(name: str = "app.js", text: str | None = None) -> list[tuple[str, int]]:
    text = (STATIC / name).read_text() if text is None else text
    out = []
    for m in re.finditer(r"""style=(\\?["'])((?:\$\{(?:[^{}]|\{[^{}]*\})*\}|(?!\1).)*?)\1""", text):
        out.append((re.sub(r"\$\{(?:[^{}]|\{[^{}]*\})*\}", "", m.group(2)), text.count("\n", 0, m.start()) + 1))
    return out


def script_font_sizes(name: str, text: str | None = None) -> list[tuple[str, int]]:
    text = (STATIC / name).read_text() if text is None else text
    pat = r"""\.style\.(?:fontSize|font)\s*=\s*([`"'])(.*?)\1|setProperty\(\s*["']font(?:-size)?["']\s*,\s*([`"'])(.*?)\3"""
    return [(m.group(2) if m.group(2) is not None else m.group(4), text.count("\n", 0, m.start()) + 1) for m in re.finditer(pat, text)]
