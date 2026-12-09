from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "moneyhub_oss" / "static"
TOK = json.loads((ROOT / "design" / "tokens" / "tokens.json").read_text())
TCSS = (STATIC / "tokens.css").read_text()
FRONT = ("app.css", "charts.css", "app.js", "charts.js", "catsearch.js", "seal.js", "connect.js", "index.html", "connect.html", "sw.js")
CSS_NAMED = dict(x.split("=") for x in (
    "aliceblue=F0F8FF antiquewhite=FAEBD7 aqua=00FFFF aquamarine=7FFFD4 azure=F0FFFF beige=F5F5DC bisque=FFE4C4 black=000000 "
    "blanchedalmond=FFEBCD blue=0000FF blueviolet=8A2BE2 brown=A52A2A burlywood=DEB887 cadetblue=5F9EA0 chartreuse=7FFF00 "
    "chocolate=D2691E coral=FF7F50 cornflowerblue=6495ED cornsilk=FFF8DC crimson=DC143C cyan=00FFFF darkblue=00008B darkcyan=008B8B "
    "darkgoldenrod=B8860B darkgray=A9A9A9 darkgreen=006400 darkgrey=A9A9A9 darkkhaki=BDB76B darkmagenta=8B008B darkolivegreen=556B2F "
    "darkorange=FF8C00 darkorchid=9932CC darkred=8B0000 darksalmon=E9967A darkseagreen=8FBC8F darkslateblue=483D8B darkslategray=2F4F4F "
    "darkslategrey=2F4F4F darkturquoise=00CED1 darkviolet=9400D3 deeppink=FF1493 deepskyblue=00BFFF dimgray=696969 dimgrey=696969 "
    "dodgerblue=1E90FF firebrick=B22222 floralwhite=FFFAF0 forestgreen=228B22 fuchsia=FF00FF gainsboro=DCDCDC ghostwhite=F8F8FF "
    "gold=FFD700 goldenrod=DAA520 gray=808080 green=008000 greenyellow=ADFF2F grey=808080 honeydew=F0FFF0 hotpink=FF69B4 "
    "indianred=CD5C5C indigo=4B0082 ivory=FFFFF0 khaki=F0E68C lavender=E6E6FA lavenderblush=FFF0F5 lawngreen=7CFC00 "
    "lemonchiffon=FFFACD lightblue=ADD8E6 lightcoral=F08080 lightcyan=E0FFFF lightgoldenrodyellow=FAFAD2 lightgray=D3D3D3 "
    "lightgreen=90EE90 lightgrey=D3D3D3 lightpink=FFB6C1 lightsalmon=FFA07A lightseagreen=20B2AA lightskyblue=87CEFA "
    "lightslategray=778899 lightslategrey=778899 lightsteelblue=B0C4DE lightyellow=FFFFE0 lime=00FF00 limegreen=32CD32 linen=FAF0E6 "
    "magenta=FF00FF maroon=800000 mediumaquamarine=66CDAA mediumblue=0000CD mediumorchid=BA55D3 mediumpurple=9370DB "
    "mediumseagreen=3CB371 mediumslateblue=7B68EE mediumspringgreen=00FA9A mediumturquoise=48D1CC mediumvioletred=C71585 "
    "midnightblue=191970 mintcream=F5FFFA mistyrose=FFE4E1 moccasin=FFE4B5 navajowhite=FFDEAD navy=000080 oldlace=FDF5E6 olive=808000 "
    "olivedrab=6B8E23 orange=FFA500 orangered=FF4500 orchid=DA70D6 palegoldenrod=EEE8AA palegreen=98FB98 paleturquoise=AFEEEE "
    "palevioletred=DB7093 papayawhip=FFEFD5 peachpuff=FFDAB9 peru=CD853F pink=FFC0CB plum=DDA0DD powderblue=B0E0E6 purple=800080 "
    "rebeccapurple=663399 red=FF0000 rosybrown=BC8F8F royalblue=4169E1 saddlebrown=8B4513 salmon=FA8072 sandybrown=F4A460 "
    "seagreen=2E8B57 seashell=FFF5EE sienna=A0522D silver=C0C0C0 skyblue=87CEEB slateblue=6A5ACD slategray=708090 slategrey=708090 "
    "snow=FFFAFA springgreen=00FF7F steelblue=4682B4 tan=D2B48C teal=008080 thistle=D8BFD8 tomato=FF6347 turquoise=40E0D0 "
    "violet=EE82EE wheat=F5DEB3 white=FFFFFF whitesmoke=F5F5F5 yellow=FFFF00 yellowgreen=9ACD32").split())
HUED = sorted((n for n, h in CSS_NAMED.items() if max(int(h[i:i + 2], 16) for i in (0, 2, 4)) - min(int(h[i:i + 2], 16) for i in (0, 2, 4)) > 4),
              key=len, reverse=True)
NAMED = re.compile(r"(?<![-\w$])(" + "|".join(HUED) + r")(?![-\w])", re.I)
JS_NAMED = re.compile(r"""["'`](%s)["'`]|(?:color|background|border|fill|stroke|outline|shadow)[\w-]*["'`]?\s*[:=,]\s*["'`]?(%s)\b"""
                      % ("|".join(HUED), "|".join(HUED)), re.I)
OTHER_HUE = re.compile(r"(?<![-\w])color\(|hue-rotate\(|sepia\(|saturate\(", re.I)

ACCENT = re.compile(r"var\(--(c-[a-z]+(?:-bg)?|chart(?:-bg)?|positive|other|alert|pos|amber(?:-soft)?|rose(?:-soft)?|mc|mcb|c)\b")


def hues(text: str) -> list[str]:
    out = []
    text = re.sub(r"%23(?=[0-9A-Fa-f]{3})", "#", text)
    for h in re.findall(r"#(?:[0-9A-Fa-f]{8}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{4}|[0-9A-Fa-f]{3})(?![-\w])", text):
        x = h[1:]
        x = "".join(c * 2 for c in x[:3]) if len(x) in (3, 4) else x[:6]
        r, g, b = (int(x[i:i + 2], 16) for i in (0, 2, 4))
        if max(r, g, b) - min(r, g, b) > 4:
            out.append("#" + x.upper())
    for m in re.findall(r"rgba?\(([^)]*)\)", text):
        nums = [float(v) for v in re.findall(r"[\d.]+", m)[:3]]
        if len(nums) == 3 and max(nums) - min(nums) > 4:
            out.append("rgb(" + m + ")")
    out += re.findall(r"\b(?:hsla?|oklch|oklab|lch|lab|hwb)\([^)]*\)", text)
    return out


def rules(css: str):
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        yield " ".join(sel.split()), body


class TokensCss(unittest.TestCase):
    def test_generated_file_is_current(self):
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "tokens_css.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def var(self, name, css=TCSS):
        m = re.search(r"--%s:\s*([^;]+);" % re.escape(name), css)
        self.assertIsNotNone(m, name)
        return m.group(1).strip()

    def test_values_agree_with_the_tokens(self):
        light = TOK["color"]["light"]
        for k in ("ink", "ink2", "ink3", "ink4", "page", "surface", "fill", "hairline", "band", "alert"):
            self.assertEqual(self.var(k).upper(), light[k]["value"].upper(), k)
        for name, a in TOK["color"]["accent"]["categories"].items():
            self.assertEqual((self.var("c-" + name), self.var(f"c-{name}-bg")), (a["fg"], a["bg"]), name)
        dark = TCSS[TCSS.index(':root[data-theme="dark"]'):]
        for k in ("ink", "ink2", "ink3", "page", "surface", "fill", "hairline", "band", "alert"):
            self.assertEqual(self.var(k, dark).upper(), TOK["color"]["dark"][k].upper(), "dark " + k)
        for role, r in TOK["type"].items():
            self.assertEqual(self.var("fs-" + role), f"{r['size']:g}px", role)
            self.assertEqual(self.var("fw-" + role), str(r["weight"]), role)
        s, z, rad = TOK["space"], TOK["size"], TOK["radius"]
        for var, v in {"page-margin": s["pageMargin"]["value"], "card-pad": s["cardPad"]["value"], "row-h1": s["rowH1"]["value"],
                       "row-h2": s["rowH2"]["value"], "stack-gap": s["stackGap"]["value"], "section-gap": s["sectionGap"]["value"],
                       "nav-h": s["navH"]["value"], "chip-h": z["chip"]["h"], "icon-circle": z["iconCircle"]["value"],
                       "tabbar-h": z["tabBar"]["h"], "r-card": rad["card"]["value"], "r-tile": rad["tile"]["value"],
                       "button-h": z["button"]["h"], "hit": z["minTarget"]["value"]}.items():
            self.assertEqual(self.var(var), f"{v:g}px", var)
        self.assertEqual(self.var("word-space"), f"{TOK['font']['word_spacing_em']:g}em")
        series = TOK["color"]["accent"]["chart"]["series"]
        self.assertEqual(len(series["light"]), len(series["dark"]))
        for i, (lt, dk) in enumerate(zip(series["light"], series["dark"]), 1):
            self.assertEqual((self.var(f"chart-{i}"), self.var(f"chart-{i}", dark)), (lt, dk), f"chart-{i}")
        self.assertIn("font-display: block", TCSS)
        self.assertIn(f"font-family: '{TOK['font']['family']}';", TCSS)
        self.assertTrue((STATIC / TOK["font"]["file"].lstrip("/")).is_file(), "the bundled typeface named in the tokens is there")
        self.assertEqual(self.var("font"), TOK["font"]["stack"])

    def test_dark_is_complete_and_the_same_from_the_system_and_the_setting(self):
        media = re.search(r'@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme="light"\]\) \{([^}]*)\}', TCSS).group(1)
        setting = re.search(r':root\[data-theme="dark"\] \{([^}]*)\}', TCSS).group(1)
        decl = lambda b: dict(re.findall(r"--([a-z0-9-]+):\s*([^;]+);", b))
        self.assertEqual(decl(media), decl(setting))
        light = decl(re.search(r":root \{([^}]*)\}", TCSS).group(1))
        colourish = {k for k, v in light.items() if re.match(r"#|rgba|color-mix", v) and k not in ("on-band-chip", "on-band-line")}
        self.assertEqual(colourish - set(decl(setting)), set(), "dark leaves a colour at its light value")

    def test_hues_reads_every_hex_form(self):
        self.assertEqual(hues("a{color:#f00a} b{color:#ff0000} c{color:#f00} d{color:#ff000080} e{color:#888c}"), ["#FF0000"] * 4)

    def test_hue_only_from_the_accent_palette(self):
        acc = TOK["color"]["accent"]
        allowed = {v.upper() for c in acc["categories"].values() for v in (c["fg"], c["bg"], c["dark_fg"])}
        allowed |= {acc["chart"]["line"].upper(), acc["chart"]["area"].upper(), acc["positive"]["value"].upper(), acc["other"].upper(),
                    TOK["color"]["light"]["alert"]["value"].upper(), TOK["color"]["dark"]["alert"].upper()}
        allowed |= {v.upper() for v in acc["chart"]["series"]["light"] + acc["chart"]["series"]["dark"]}
        for h in hues(TCSS):
            self.assertIn(h.upper(), allowed, h)
        for f in FRONT:
            text = (STATIC / f).read_text()
            with self.subTest(file=f):
                self.assertEqual([h for h in hues(text)], [], "a literal hue outside tokens.css")
                self.assertEqual(OTHER_HUE.findall(text), [], "color() or a hue-shifting filter")
                if not f.endswith(".css"):
                    names = re.search(r"const ACCENTS = (\[[^\]]*\]);", text)
                    if names:
                        self.assertEqual(json.loads(names.group(1)), list(acc["categories"]))
                        text = text.replace(names.group(0), "")
                    self.assertEqual([m.group(0) for m in JS_NAMED.finditer(text)], [], "a named hue in a script or page")
                if f.endswith(".css"):
                    for sel, body in rules(text):
                        for p in body.split(";"):
                            if ":" in p and re.search(r"(color|background|border|fill|stroke|shadow|outline)", p.split(":", 1)[0]):
                                self.assertIsNone(NAMED.search(p.split(":", 1)[1]), f"named colour in {sel}: {p}")

    def test_chrome_stays_black_and_white(self):
        chrome = re.compile(r"^(\.tabs\b|\.top\b|\.brand\b|\.band-title|\.band-nav|h2\.section|\.eyebrow|\.chip\b|\.chips\b|\.btn\b|\.seg\b|\.band \.chip|\.band \.seg|\.t-(hero|headline|title|body|callout|caption)\b)")
        for f in ("app.css", "charts.css"):
            for sel, body in rules((STATIC / f).read_text()):
                for one in (x.strip() for x in sel.split(",")):
                    if chrome.match(one):
                        with self.subTest(selector=one):
                            self.assertIsNone(ACCENT.search(body), f"accent on {one}: {body.strip()[:100]}")

    def test_the_app_loads_tokens_and_the_typeface(self):
        html = (STATIC / "index.html").read_text()
        self.assertLess(html.index('href="/tokens.css'), html.index('href="/app.css'))
        self.assertIn('<link rel="preload" href="/fonts/Inter-latin-var.woff2" as="font" type="font/woff2" crossorigin>', html)
        self.assertLess((STATIC / "connect.html").read_text().index("/tokens.css"), (STATIC / "connect.html").read_text().index("/app.css"))
        sw = (STATIC / "sw.js").read_text()
        self.assertIn('"/tokens.css?v=" + VERSION', sw)
        self.assertIn('"/fonts/Inter-latin-var.woff2"', sw)
        font = STATIC / "fonts" / "Inter-latin-var.woff2"
        self.assertEqual(font.read_bytes()[:4], b"wOF2")
        self.assertIn("SIL OPEN FONT LICENSE", (STATIC / "fonts" / "OFL.txt").read_text().upper())
        for f in ("app.css", "charts.css", "app.js"):
            text = (STATIC / f).read_text()
            self.assertNotIn("@font-face", text, f)
            self.assertNotIn("@import", text, f)
            self.assertIsNone(re.search(r"https?://", re.sub(r"https?://(www\.)?w3\.org/\S+", "", text)), f)

    def test_tab_bar_is_the_five_tabs(self):
        html = (STATIC / "index.html").read_text()
        tabs = re.findall(r'<a href="#/(\w+)" data-tab="(\w+)">.*?<span>([^<]+)</span></a>', html)
        self.assertEqual([(h, l) for h, t, l in tabs], [("dashboard", "Home"), ("spending", "Spending"), ("recurring", "Bills"),
                                                       ("transactions", "Activity"), ("more", "More")])
        self.assertTrue(all(h == t for h, t, _ in tabs))
        js = (STATIC / "app.js").read_text()
        self.assertIn('const OLD_TABS = { home: "dashboard", activity: "transactions", spend: "spending", bills: "recurring", accounts: "networth" };', js)
        for old in ("home", "activity", "spend", "bills", "accounts"):
            self.assertIsNone(re.search(r"#/%s\b" % old, js), old)


if __name__ == "__main__":
    unittest.main()
