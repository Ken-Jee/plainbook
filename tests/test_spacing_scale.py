from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tests import cssscan as c

ROOT = Path(__file__).resolve().parent.parent
SCALE = {4, 8, 12, 16, 20, 24, 32}
TINY = {0, 1, 2}
SPACING = re.compile(r"^(margin|padding)(-(block|inline))?(-(top|right|bottom|left|start|end))?$|^(row-|column-)?gap$"
                     r"|^scroll-(margin|padding)(-.*)?$|^inset(-.*)?$")
GEOMETRY = {
    "--nw-section-gap": "28 px between the paired net-worth hero and group label",
    "--hit": "44 px touch target: (size − hit) / 2 insets grow a small control's tap area",
    "--chip-h": "chip height, for its tap-area inset", "--chevron": "chevron column, for the info button's tap-area inset",
    "--lh-hero": "the hero figure's line height, for its tap-area inset",
    "--icon-circle": "the row icon column (text starts at icon + row gap)",
    "--overlap": "the band's overlap under the first card (0 px: the first card starts below the band)", "--band-overlap": "same, the token behind --overlap",
    "--tab-h": "tab bar height: the view's bottom padding clears it",
    "--tabbar-inset": "the measured tab bar side inset (7.7 px), the bar's own geometry",
    "--bar-gap": "the gap between chart bars (3 px), a chart mark, not layout spacing",
}
ALLOWED = {
    (".card.action", "padding"): "the 1.5 px ring comes off the card padding, so the content lines up at 24 px",
    (".meter > b", "margin-left"): "centres a 3 px tick on its value",
    (".login", "margin"): "the sign-in card sits a sixth down the screen (16vh)",
    (".plan-row .meter", "margin-left"): "the meter starts under the plan row's text column (batch A geometry)",
    (".node.d3 .main", "padding-left"): "the third tree level's indent (batch A geometry)",
}
FLOOR = 13.0
TAB_TYPE = {"--fs-tab"}
TAB_SELECTORS = {".tabs a"}
CAPTION_TYPE = {"--fs-caption", "--fs-eyebrow", "--t-small"}
FROZEN_TYPE = {
    ".mhc-ylab, .mhc-xlab", ".mhc-empty", ".mhc-reflab", ".mhc-rt", ".mhc-rv", ".mhc-rs", "html", ".chev",
    ".ring text",
    ".action.tap::after", ".chart .lbl", ".period-ctl .caret", ".yn", ".mhc-btn",
    ".sp-mring .over",
}


def _vars(value: str) -> set[str]:
    return set(re.findall(r"var\(\s*(--[-\w]+)", value))


class SpacingScale(unittest.TestCase):
    def setUp(self):
        self.props = c.custom_props()

    def off_scale(self, value: str) -> list:
        if _vars(value) & set(GEOMETRY):
            for v in _vars(value) - set(GEOMETRY):
                bad = [x for r in c.resolve(f"var({v})", self.props) for x in c.lengths(r) if isinstance(x, str) or abs(x) not in TINY | SCALE]
                if bad:
                    return bad
            raw = re.sub(r"var\([^()]*\)", "0px", value)
            return [x for x in c.lengths(raw) if not isinstance(x, str) and abs(x) not in TINY | SCALE]
        return [x for r in c.resolve(value, self.props) for x in c.lengths(r) if isinstance(x, str) or abs(x) not in TINY | SCALE]

    def test_every_spacing_value_is_on_the_scale(self):
        bad = []
        for f in ("app.css", "charts.css"):
            for sel, prop, value, line in c.rules(f):
                if SPACING.match(prop) and (sel, prop) not in ALLOWED:
                    off = self.off_scale(value)
                    if off:
                        bad.append(f"{f}:{line} {sel} {{ {prop}: {value} }} -> {off}")
        self.assertEqual(bad, [], "spacing off the scale (use --sp-*, or add geometry with its reason)")

    def test_max_and_min_check_every_argument(self):
        self.assertEqual(self.off_scale("12px 0 max(12px, env(safe-area-inset-bottom))"), [])
        self.assertEqual(self.off_scale("max(10px, env(safe-area-inset-top))"), [10.0])
        self.assertEqual(self.off_scale("min(var(--sp-2), 6px)"), [6.0])

    def test_inline_styles_are_on_the_scale(self):
        bad = []
        for style, line in c.inline_styles():
            for d in re.finditer(r"([-\w]+)\s*:\s*([^;]+)", style):
                if SPACING.match(d.group(1)) and self.off_scale(d.group(2)):
                    bad.append(f"app.js:{line} {d.group(0)}")
        self.assertEqual(bad, [])

    def test_every_custom_property_used_for_spacing_resolves(self):
        for f in ("app.css", "charts.css"):
            for sel, prop, value, line in c.rules(f):
                if SPACING.match(prop):
                    c.resolve(value, self.props)

    def test_allow_list_is_live(self):
        seen = {(sel, prop) for f in ("app.css", "charts.css") for sel, prop, _, _ in c.rules(f)}
        self.assertEqual([k for k in ALLOWED if k not in seen], [], "an allow-list entry no longer matches a rule: drop it")

    def test_scale_and_snapped_tokens(self):
        t = json.loads((ROOT / "design" / "tokens" / "tokens.json").read_text())["space"]
        self.assertEqual({t[f"sp-{i}"]["value"] for i in (1, 2, 3, 4, 5, 6, 8)}, SCALE)
        for k in ("lineGap2", "sectionGap", "eyebrowToCard", "tilesToLegend", "legendToCard", "stackGap", "cardPad", "pageMargin", "rowGap"):
            self.assertIn(t[k]["value"], SCALE, k)


SCRIPTS = ("app.js", "charts.js", "catsearch.js", "seal.js", "connect.js")
SIZE_KEYWORDS = {"xx-small", "x-small", "small", "smaller"}


def font_size_of(prop: str, value: str, props: dict) -> str | None:
    v = " ".join(value.replace("!important", "").split())
    if prop == "font-size":
        return v
    if prop != "font" or v in ("inherit", "initial", "unset", "revert") or not v:
        return None
    head = v.split(",")[0]
    toks = re.findall(r"(?:var|calc|max|min|clamp)\((?:[^()]|\([^()]*\))*\)|[^\s/]+|/", head)
    for i, tok in enumerate(toks):
        if i + 1 < len(toks) and toks[i + 1] == "/":
            return tok
    for tok in toks:
        if tok in SIZE_KEYWORDS or re.fullmatch(r"-?\d*\.?\d+(px|rem|em|%|pt|vw|vh)", tok) or re.match(r"(calc|max|min|clamp)\(", tok):
            return tok
        if tok.startswith("var("):
            try:
                if any(isinstance(x, float) for r in c.resolve(tok, props) for x in c.lengths(r)):
                    return tok
            except ValueError:
                return tok
    return None


def type_floor(decls, props: dict) -> tuple[list[str], int]:
    return _type_floor(decls, props)


def _type_floor(decls, props: dict) -> tuple[list[str], int]:
    bad, pending = [], 0
    for where, sel, prop, value in decls:
        size = font_size_of(prop, value, props)
        if size is None or size in ("inherit", "100%"):
            continue
        if size in SIZE_KEYWORDS:
            bad.append(f"{where} {sel or 'inline'}: keyword size {size}")
            continue
        if _vars(size) & TAB_TYPE and sel in TAB_SELECTORS:
            continue
        frozen = sel is not None and sel in FROZEN_TYPE
        if not _vars(size) and not frozen:
            bad.append(f"{where} {sel or 'inline'}: raw {prop} {value} (use a type token)")
            continue
        if frozen:
            continue
        try:
            resolved = c.resolve(size, props)
        except ValueError as e:
            bad.append(f"{where} {sel or 'inline'}: {e}")
            continue
        for r in resolved:
            for x in c.lengths(r):
                if not isinstance(x, str) and x < FLOOR:
                    bad.append(f"{where} {sel or 'inline'}: {value} = {x}px")
                    pending += 1 if _vars(size) else 0
    return bad, pending


def app_decls():
    for f in ("app.css", "charts.css"):
        for sel, prop, value, line in c.rules(f):
            yield f"{f}:{line}", sel, prop, value
    for f in SCRIPTS:
        for style, line in c.inline_styles(f):
            for d in re.finditer(r"([-\w]+)\s*:\s*([^;]+)", style):
                yield f"{f}:{line}", None, d.group(1), d.group(2)
        for value, line in c.script_font_sizes(f):
            yield f"{f}:{line}", None, "font-size", value


class TypeFloor(unittest.TestCase):
    def test_no_text_under_13px(self):
        bad, _ = type_floor(app_decls(), c.custom_props())
        self.assertEqual(bad, [])

    def test_captions_and_eyebrows_are_13px_and_no_text_rides_a_12px_token(self):
        props = c.custom_props()
        for t in CAPTION_TYPE:
            self.assertEqual([x for r in c.resolve(f"var({t})", props) for x in c.lengths(r)], [13.0], t)
        _, n = type_floor(app_decls(), props)
        self.assertEqual(n, 0, "text on a token under 13 px")

    def test_frozen_list_is_live(self):
        seen = {sel for f in ("app.css", "charts.css") for sel, prop, v, _ in c.rules(f) if font_size_of(prop, v, {}) is not None or prop == "font-size"}
        self.assertEqual(sorted(FROZEN_TYPE - seen), [])

    def test_slips_are_caught(self):
        props = c.custom_props()
        css = """.a { font: 600 11px/1.2 var(--font); }
.b { font: 11px sans-serif; }
.c { font: italic 600 0.7rem var(--font); }
.d { font: calc(var(--fs-callout) - 1px)/1 var(--font); }
.e { font: small var(--font); }
.f { font: 600 calc(10px + 1px)/1 x; }
.ok1 { font: inherit; } .ok2 { font: 600 var(--fs-callout)/1.2 var(--font); } .ok3 { font-size: var(--t-body); }
.g { font: var(--fs-tab)/1 var(--font); } .h { font-size: var(--fs-tab); }
.tabs a { font-size: var(--fs-tab); } .ok5 { font-size: var(--t-small); }"""
        decls = [(f"slip:{line}", sel, prop, v) for sel, prop, v, line in c.rules("slip", css)]
        bad, pending = type_floor(decls, props)
        for sel in (".a", ".b", ".c", ".d", ".e", ".f", ".g", ".h"):
            self.assertTrue(any(b.split()[1].rstrip(":") == sel for b in bad), f"{sel} not caught: {bad}")
        self.assertFalse(any(b.split()[1].rstrip(":").startswith(".ok") for b in bad), bad)
        self.assertFalse(any(".tabs a" in b for b in bad), bad)
        self.assertEqual(pending, 3)
        js = """h(`<span style="font-size:11px">`); h(`<b style="color:red;--c:${x};font-size:12px">`);
h('<i style=\\"font:600 10px/1 x\\">'); h(`<u style="font-size:var(--fs-callout)">`); el.style.fontSize = "9px"; s.setProperty("font-size", "0.6rem");"""
        decls = []
        for style, line in c.inline_styles("slip.js", js):
            for d in re.finditer(r"([-\w]+)\s*:\s*([^;]+)", style):
                decls.append((f"slip.js:{line}", None, d.group(1), d.group(2)))
        for value, line in c.script_font_sizes("slip.js", js):
            decls.append((f"slip.js:{line}", None, "font-size", value))
        bad, _ = type_floor(decls, props)
        self.assertEqual(len(bad), 5, bad)


if __name__ == "__main__":
    unittest.main()
