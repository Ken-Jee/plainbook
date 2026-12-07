#!/usr/bin/env python3
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "design" / "tokens" / "tokens.json"
OUT = ROOT / "moneyhub_oss" / "static" / "tokens.css"
TINT_DARK = 18


def kebab(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", name).lower()


def px(v) -> str:
    return f"{v:g}px"


def pill(v, h) -> float:
    return v if isinstance(v, (int, float)) else h / 2


def lead(v: str) -> str:
    return re.split(r"\s+\((?=[A-Z])", v, maxsplit=1)[0].strip()


def build(t: dict) -> str:
    light, dark, acc = t["color"]["light"], t["color"]["dark"], t["color"]["accent"]
    f = t["font"]
    out = ["@font-face {", f"  font-family: '{f['family']}';", f"  src: url('{f['file']}') format('woff2');",
           f"  font-weight: {f['weights']}; font-style: normal; font-display: block;", "}"]

    def colours(c: dict, d: bool) -> list[str]:
        val = (lambda k: c[k]) if d else (lambda k: c[k]["value"])
        names = ["ink", "ink2", "ink3", "ink4", "page", "surface", "fill", "hairline", "band", "onBand"]
        rows = [f"--{kebab(k)}: {val(k)};" for k in names]
        if not d:
            rows += [f"--on-band-chip: {c['onBandChip']['value']};", f"--on-band-line: {c['onBandLine']['value']};"]
        rows.append(f"--alert: {val('alert')};")
        for name, a in acc["categories"].items():
            if d:
                rows.append(f"--c-{name}: {a['dark_fg']}; --c-{name}-bg: color-mix(in srgb, {a['dark_fg']} {TINT_DARK}%, {dark['surface']});")
            else:
                rows.append(f"--c-{name}: {a['fg']}; --c-{name}-bg: {a['bg']};")
        if d:
            blue, green = acc["categories"]["teal"]["dark_fg"], acc["categories"]["green"]["dark_fg"]
            rows.append(f"--chart: {blue}; --chart-bg: color-mix(in srgb, {blue} {TINT_DARK}%, {dark['surface']}); --positive: {green}; --other: {acc['other']};")
            rows.append("--shadow-card: none; --shadow-float: none; --shadow-tabbar: none;")
        else:
            rows.append(f"--chart: {acc['chart']['line']}; --chart-bg: {acc['chart']['area']}; --positive: {acc['positive']['value']}; --other: {acc['other']};")
            e = t["elevation"]
            rows.append(f"--shadow-card: {lead(e['card'])}; --shadow-float: {lead(e['floatCard'])}; --shadow-tabbar: {lead(e['tabBar'])};")
        series = acc["chart"]["series"]["dark" if d else "light"]
        rows.append(" ".join(f"--chart-{i}: {v};" for i, v in enumerate(series, 1)))
        return rows

    root = [f"--font: {t['font']['stack']};"]
    for role, r in t["type"].items():
        k = kebab(role)
        root.append(f"--fs-{k}: {px(r['size'])}; --lh-{k}: {px(r['line'])}; --fw-{k}: {r['weight']}; --tr-{k}: {r['tracking_em']:g}em;"
                    if "tracking_em" in r else f"--fs-{k}: {px(r['size'])}; --lh-{k}: {px(r['line'])}; --fw-{k}: {r['weight']}; --fw-{k}-on: {r['weight_active']};")
    root.append(f"--word-space: {t['font']['word_spacing_em']:g}em;")
    root.append(f"--tr-amount-num: {t['font']['features']['amount_tracking_em']:g}em;")
    sp = [f"--{kebab(k)}: {px(v['value'])};" for k, v in t["space"].items() if isinstance(v, dict)]
    root.append(" ".join(sp))
    z = t["size"]
    root.append(" ".join([f"--icon-circle: {px(z['iconCircle']['value'])};", f"--icon: {px(z['icon']['value'])};",
                          f"--chevron: {px(z['chevron']['value'])};", f"--logo: {px(z['logo']['value'])};",
                          f"--chip-h: {px(z['chip']['h'])};", f"--chip-pad: {px(z['chip']['padX'])};", f"--chip-gap: {px(z['chip']['gap'])};",
                          f"--button-h: {px(z['button']['h'])};", f"--hit: {px(z['minTarget']['value'])};"]))
    root.append(" ".join([f"--tile-w: {px(z['tile']['w'])};", f"--tile-h: {px(z['tile']['h'])};", f"--tile-gap: {px(z['tile']['gap'])};",
                          f"--tile-end: {px(z['tile']['endInset'])};", f"--bar-w: {px(z['bar']['w'])};", f"--bar-gap: {px(z['bar']['gap'])};",
                          f"--ring-d: {px(z['ring']['d'])};", f"--ring-stroke: {px(z['ring']['stroke'])};",
                          f"--toggle-w: {px(z['toggle']['w'])};", f"--toggle-h: {px(z['toggle']['h'])};"]))
    tb = z["tabBar"]
    root.append(f"--tabbar-h: {px(tb['h'])}; --tabbar-inset: {px(tb['inset'])}; --tabbar-icon: {px(tb['icon'])}; "
                f"--tabbar-bar-h: {px(tb['indicator']['h'])}; --tabbar-bar-top: {px(tb['indicator']['top'])};")
    r = t["radius"]
    root.append(f"--r-card: {px(r['card']['value'])}; --r-tile: {px(r['tile']['value'])}; --r-inner: {px(r['inner']['value'])}; "
                f"--r-chip: {px(pill(r['chip'], z['chip']['h']))}; --r-button: {px(pill(r['button'], z['button']['h']))}; --r-sheet: {px(r['sheet'])};")
    m = t["motion"]
    root.append(f"--ease: {m['period']['ease']}; --dur-period: {m['period']['ms']}ms; --dur-sheet: {m['sheet']['ms']}ms;")

    def block(sel: str, rows: list[str], indent: str = "  ") -> list[str]:
        return [f"{sel} {{"] + [indent + x for x in rows] + ["}"]

    out += block(":root", ["color-scheme: light dark;"] + root + colours(light, False))
    out += [':root[data-theme="light"] { color-scheme: light; }']
    dk = colours(dark, True)
    out += ["@media (prefers-color-scheme: dark) {"] + ["  " + x for x in block(':root:not([data-theme="light"])', dk)] + ["}"]
    out += block(':root[data-theme="dark"]', ["color-scheme: dark;"] + dk)
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    text = build(json.loads(SRC.read_text()))
    if "--check" in argv:
        if not OUT.is_file() or OUT.read_text() != text:
            print(f"{OUT.relative_to(ROOT)} is stale: run python3 tools/tokens_css.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(ROOT)} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
