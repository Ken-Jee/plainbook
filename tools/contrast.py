#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "moneyhub_oss" / "static"
CSS = STATIC / "app.css"
THEMES = {"b": "black and white"}
ACCENTS = ["blue", "indigo", "raspberry", "orange", "gold", "green", "teal", "slate", "plum"]
CATS = ["income", "transfer", "debt", "rent", "utilities", "insurance", "subscriptions", "groceries", "dining",
        "transport", "shopping", "fun", "health", "personal", "fees", "other"]
TEXT, LARGE = 4.5, 3.0


def parse(v, env):
    v = v.strip()
    if v == "transparent": return (0, 0, 0, 0.0)
    m = re.fullmatch(r"var\(--([a-z0-9-]+)\)", v)
    if m: return parse(env[m.group(1)], env)
    if v.startswith("#"):
        h = v[1:]
        if len(h) == 3: h = "".join(c * 2 for c in h)
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
    m = re.fullmatch(r"rgba?\(([^)]*)\)", v)
    if m:
        p = [x.strip() for x in m.group(1).split(",")]
        return (float(p[0]), float(p[1]), float(p[2]), float(p[3]) if len(p) > 3 else 1.0)
    m = re.fullmatch(r"color-mix\(in srgb,\s*(.+?)\s+(\d+(?:\.\d+)?)%,\s*(.+)\)", v)
    if m:
        a = parse(m.group(1), env); b = parse(m.group(3), env); t = float(m.group(2)) / 100
        if b[3] == 0: return a[:3] + (a[3] * t,)
        a = over(a, (255, 255, 255, 1)) if a[3] < 1 else a; b = b if b[3] == 1 else b
        return tuple(a[i] * t + b[i] * (1 - t) for i in range(3)) + (a[3] * t + b[3] * (1 - t),)
    raise ValueError(v)

def over(fg, bg):
    a = fg[3]
    return tuple(fg[i] * a + bg[i] * (1 - a) for i in range(3)) + (1.0,)

def lum(c):
    def ch(x):
        x /= 255
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c[i]) for i in range(3))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b

def contrast(a, b):
    la, lb = lum(a), lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)

def lab(c):
    def ch(x):
        x /= 255
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c[i]) for i in range(3))
    x = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047
    y = (0.2126 * r + 0.7152 * g + 0.0722 * b)
    z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
    return (116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z)))

def de2000(c1, c2):
    L1, a1, b1 = lab(c1); L2, a2, b2 = lab(c2)
    C1, C2 = math.hypot(a1, b1), math.hypot(a2, b2); Cb = (C1 + C2) / 2
    G = 0.5 * (1 - math.sqrt(Cb ** 7 / (Cb ** 7 + 25 ** 7)))
    a1p, a2p = a1 * (1 + G), a2 * (1 + G)
    C1p, C2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360; h2p = math.degrees(math.atan2(b2, a2p)) % 360
    dL = L2 - L1; dC = C2p - C1p
    dh = h2p - h1p
    if C1p * C2p == 0: dh = 0
    elif dh > 180: dh -= 360
    elif dh < -180: dh += 360
    dH = 2 * math.sqrt(C1p * C2p) * math.sin(math.radians(dh / 2))
    Lb = (L1 + L2) / 2; Cbp = (C1p + C2p) / 2
    if C1p * C2p == 0: hb = h1p + h2p
    elif abs(h1p - h2p) > 180: hb = (h1p + h2p + 360) / 2 if h1p + h2p < 360 else (h1p + h2p - 360) / 2
    else: hb = (h1p + h2p) / 2
    T = 1 - 0.17 * math.cos(math.radians(hb - 30)) + 0.24 * math.cos(math.radians(2 * hb)) + 0.32 * math.cos(math.radians(3 * hb + 6)) - 0.20 * math.cos(math.radians(4 * hb - 63))
    Sl = 1 + 0.015 * (Lb - 50) ** 2 / math.sqrt(20 + (Lb - 50) ** 2); Sc = 1 + 0.045 * Cbp; Sh = 1 + 0.015 * Cbp * T
    dt = 30 * math.exp(-(((hb - 275) / 25) ** 2)); Rc = 2 * math.sqrt(Cbp ** 7 / (Cbp ** 7 + 25 ** 7)); Rt = -Rc * math.sin(math.radians(2 * dt))
    return math.sqrt((dL / Sl) ** 2 + (dC / Sc) ** 2 + (dH / Sh) ** 2 + Rt * (dC / Sc) * (dH / Sh))

def deutan(c):
    def lin(x):
        x /= 255
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
    def enc(x):
        x = min(1, max(0, x))
        return 255 * (12.92 * x if x <= 0.0031308 else 1.055 * x ** (1 / 2.4) - 0.055)
    r, g, b = (lin(c[i]) for i in range(3))
    M = ((0.367322, 0.860646, -0.227968), (0.280085, 0.672501, 0.047413), (-0.011820, 0.042940, 0.968881))
    return tuple(enc(M[i][0] * r + M[i][1] * g + M[i][2] * b) for i in range(3)) + (1.0,)

def hsl(h, s, l):
    s /= 100; l /= 100
    c = (1 - abs(2 * l - 1)) * s; x = c * (1 - abs((h / 60) % 2 - 1)); m = l - c / 2
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][int(h // 60) % 6]
    return ((r + m) * 255, (g + m) * 255, (b + m) * 255, 1.0)


SHARED = ("c-", "mono-")


def blocks(css: str) -> dict[str, dict[str, str]]:
    out = {}
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)):
        sel = " ".join(sel.split())
        m = re.fullmatch(r':root((?::not\(\[data-theme="light"\]\))|\[data-theme="dark"\])?', sel)
        decl = dict((k, v.strip()) for k, v in re.findall(r"--([a-z0-9-]+):\s*([^;]+);", body))
        if not m or not any(k in decl for k in ("paper", "ink", "c-income", "c-blue")):
            continue
        mode = {None: "light", '[data-theme="dark"]': "dark"}.get(m.group(1), "dark-media")
        out.setdefault(mode, {}).update(decl)
    return out


def token_sets(css: str) -> dict[str, dict[str, dict[str, str]]]:
    bl = blocks(css)
    return {k: {"l": bl["light"], "d": {**bl["light"], **bl["dark"]}} for k in THEMES}


def pct(v: str) -> float:
    return float(v.strip().rstrip("%"))


def checks(env: dict[str, str]) -> list[tuple[str, float, float]]:
    P = lambda k: parse(env[k], env)
    card, paper, card2 = P("card"), P("paper"), over(P("card2"), P("card"))
    soft = lambda k: over(P(k), card)
    out = []

    def c(label, fg, bg, need):
        out.append((label, contrast(fg if fg[3] == 1 else over(fg, bg), bg), need))
    for bgname, bg in (("card", card), ("paper", paper)):
        for t in ("ink", "ink2"):
            c(f"{t} text on {bgname}", P(t), bg, TEXT)
    c("ink3 text on card (past calendar days only)", P("ink3"), card, TEXT)
    c("ink2 on inset (card2)", P("ink2"), card2, TEXT)
    c("ink on inset (card2: buttons)", P("ink"), card2, TEXT)
    c("accent text on card (links, tab label)", P("accent"), card, TEXT)
    c("accent text on paper (section links)", P("accent"), paper, TEXT)
    c("accent tag text on accent-soft", P("accent"), soft("accent-soft"), TEXT)
    c("on-accent on accent (primary button)", P("on-accent"), P("accent"), TEXT)
    c("pos (inflow) text on card", P("pos"), card, TEXT)
    c("amber (estimate) text on card", P("amber"), card, TEXT)
    c("amber tag text on amber-soft", P("amber"), soft("amber-soft"), TEXT)
    c("rose text on card", P("rose"), card, TEXT)
    c("rose tag text on rose-soft", P("rose"), soft("rose-soft"), TEXT)
    c("amber banner text on amber-soft over paper", P("amber"), over(P("amber-soft"), paper), TEXT)
    c("info banner text on accent-soft over paper", P("accent"), over(P("accent-soft"), paper), TEXT)
    c("paper on ink (toast, selected chip, today)", P("paper"), P("ink"), TEXT)
    c("toast Undo (paper on its tint over ink)", P("paper"), over(P("paper")[:3] + (0.16,), P("ink")), TEXT)
    for bn in ("band-1", "band-2"):
        band = P(bn)
        c(f"band title on {bn}", P("band-ink"), band, TEXT)
        c(f"band secondary on {bn}", P("band-ink2"), band, TEXT)
        c(f"as-of chip text on glass over {bn}", P("band-ink"), over(P("band-glass"), band), TEXT)
        c(f"fresh dot on {bn} (icon)", P("band-ok"), band, LARGE)
        c(f"band accent (mark, selected tab rule) on {bn}", P("band-accent"), band, LARGE)
    c("selected band chip text", P("band-on-ink"), over(P("band-glass-on"), P("band-1")), TEXT)
    for k in ("accent", "pos", "amber", "rose"):
        c(f"{k} bar/fill on card (graphic)", P(k), card, LARGE)
    for k in ("accent", "amber", "rose"):
        c(f"{k} bar on its track (graphic)", P(k), card2, LARGE)
    for cat in CATS:
        col = P("c-" + cat)
        c(f"tile icon {cat}", col, tuple(col[i] * 0.12 + card[i] * 0.88 for i in range(3)) + (1.0,), LARGE)
    c("pos (good) meter fill on its track (graphic)", P("pos"), card2, LARGE)
    c("ink pace marker on a meter's track (graphic)", P("ink"), card2, LARGE)
    c("ink pace marker beside a meter, on card (graphic)", P("ink"), card, LARGE)
    c("ink2 dashed typical/plan tick on the track (graphic)", P("ink2"), card2, LARGE)
    c("ink2 dashed typical/plan tick on card (graphic)", P("ink2"), card, LARGE)
    c("ink3 legend swatch on card (graphic)", P("ink3"), card, LARGE)
    c("(i) icon, ink2 on card (icon)", P("ink2"), card, LARGE)
    c("(i) icon on the band, band-ink2 on band-1 (icon)", P("band-ink2"), P("band-1"), LARGE)
    c("delta chip ▲/▼ good: pos text on card2", P("pos"), card2, TEXT)
    c("delta chip ▲/▼ bad: amber text on card2", P("amber"), card2, TEXT)
    c("delta chip neutral: ink2 text on card2", P("ink2"), card2, TEXT)
    c("estimate mark ≈: amber text on card", P("amber"), card, TEXT)
    c("tile figure ✓: pos text on card", P("pos"), card, TEXT)
    for cat in CATS:
        c(f"meter fill {cat} on its track (graphic)", P("c-" + cat), card2, LARGE)
    for bn in ("band-1", "band-2"):
        c(f"camera button icon (band-ink) on glass over {bn} (icon)", P("band-ink"), over(P("band-glass"), P(bn)), LARGE)
    c("photo placeholder word: ink2 on inset (card2)", P("ink2"), card2, TEXT)
    c("photo placeholder icon: ink2 on inset (card2) (icon)", P("ink2"), card2, LARGE)
    c("delete refusal / upload error banner in a sheet: amber on amber-soft over card", P("amber"), over(P("amber-soft"), card), TEXT)
    c("state word that waits on you: amber text on card", P("amber"), card, TEXT)
    c("matched tick ✓: pos text on card", P("pos"), card, TEXT)
    c("kept-waiting clock: ink2 on card (icon)", P("ink2"), card, LARGE)
    for cat in CATS:
        c(f"receipt split part {cat} on card (graphic)", P("c-" + cat), card, LARGE)
    for a in ACCENTS:
        c(f"monogram initials {a} on its tint", P("c-" + a), over(P(f"c-{a}-bg"), card), TEXT)
        c(f"accent {a} text on card", P("c-" + a), card, TEXT)
    c("money in (positive) on card", P("positive"), card, TEXT)
    c("chart line on its area (graphic)", P("chart"), over(P("chart-bg"), card), LARGE)
    c("ring Other on card (graphic)", P("other"), card, LARGE)
    return out


def distinct(env: dict[str, str]) -> dict[str, float]:
    P = lambda k: parse(env[k], env)
    pairs = [("pos", "rose"), ("pos", "amber"), ("amber", "rose"), ("accent", "amber"), ("accent", "rose")]
    res = {f"{a}/{b}": round(de2000(P(a), P(b)), 1) for a, b in pairs}
    res["pos/rose deutan"] = round(de2000(deutan(P("pos")), deutan(P("rose"))), 1)
    return res


def css_text() -> str:
    return (STATIC / "tokens.css").read_text() + "\n" + CSS.read_text()


def run(css_text: str) -> dict:
    report = {}
    for theme, modes in token_sets(css_text).items():
        for m, mode in (("l", "light"), ("d", "dark")):
            rs = checks(modes[m])
            report[f"{theme}-{mode}"] = {
                "theme": THEMES[theme], "pairs": len(rs),
                "fails": [{"pair": r[0], "ratio": round(r[1], 2), "need": r[2]} for r in rs if r[1] < r[2]],
                "min_text": round(min(r[1] for r in rs if r[2] == TEXT), 2),
                "min_graphic": round(min(r[1] for r in rs if r[2] == LARGE), 2),
                "delta_e": distinct(modes[m]),
                "all": [(r[0], round(r[1], 2), r[2]) for r in rs]}
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--verbose", action="store_true", help="every pair, not just the summary")
    a = ap.parse_args()
    rep = run(css_text())
    if a.json:
        print(json.dumps({k: {x: y for x, y in v.items() if x != "all" or a.verbose} for k, v in rep.items()}, indent=1))
    else:
        for k, v in rep.items():
            print(f"{k:8} {v['theme']:18} {v['pairs'] - len(v['fails'])}/{v['pairs']} pass · min text {v['min_text']}:1 · "
                  f"min icon/bar {v['min_graphic']}:1 · ΔE pos/rose {v['delta_e']['pos/rose']} (deutan {v['delta_e']['pos/rose deutan']})")
            for f in v["fails"]:
                print(f"   FAIL {f['pair']}: {f['ratio']}:1 < {f['need']}:1")
            if a.verbose:
                for p in v["all"]:
                    print(f"   {p[1]:5.2f}:1 (≥{p[2]}) {p[0]}")
    return 1 if any(v["fails"] for v in rep.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
