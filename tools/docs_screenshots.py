#!/usr/bin/env python3
"""Retake the README and docs images in docs/images from a build, using the demo's made-up data.

Usage: .venv/bin/python tools/docs_screenshots.py rust/target/release/moneyhub [--out docs/images]

It starts `moneyhub demo` in a temporary folder with the date pinned to 2026-10-24, signs in with the demo PIN,
captures each screen in light and dark, frames them side by side and writes PNGs without metadata.
"""
import argparse
import base64
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
TODAY = "2026-10-24"
CLOCK = "2026-10-24T09:00:00"  # the browser's "now", local time
SCALE = 1.5  # the phone images
PHONE = {"width": 400, "height": 868}  # even, so 1.5x lands on whole device pixels and no content row shows under the tab bar
AGENTS_SCALE = 2  # the agent access image is a closer crop
AGENTS = {"width": 428, "height": 626}
# Each image: the screens in it, as (hash route, wait-for selector).
IMAGES = {
    "hero": [("#/dashboard", ".db-carousel"), ("#/recurring?view=paychecks", ".band-tabs")],
    "screens": [("#/spending", ".view .card"), ("#/transactions", ".view"), ("#/recurring", ".band-tabs")],
}
STYLE = {  # page background, frame border
    "light": ("#f7f7f7", "#e1e1e1"),
    "dark": ("#000000", "#2a2a2a"),
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_demo(binary, data):
    port = free_port()
    env = {**os.environ, "MONEYHUB_DATA_DIR": str(data), "MONEYHUB_PORT": str(port), "MONEYHUB_TODAY": TODAY,
           "MONEYHUB_STATIC": str(ROOT / "moneyhub_oss/static")}
    proc = subprocess.Popen([str(binary), "demo"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/api/health", timeout=1)
            return proc, base
        except OSError:
            if proc.poll() is not None:
                sys.exit("moneyhub demo exited early")
            time.sleep(0.2)
    proc.terminate()
    sys.exit("moneyhub demo did not start")


def settle(page):
    page.wait_for_load_state("networkidle")
    page.evaluate("document.fonts.ready")
    page.evaluate("Promise.all(document.getAnimations().map(a => a.finished.catch(() => {})))")
    page.wait_for_timeout(300)


def phone_shots(ctx, base, routes):
    page = ctx.new_page()
    shots = []
    for route, ready in routes:
        page.goto(base + "/" + route)
        page.wait_for_selector(ready)
        settle(page)
        shots.append(page.screenshot())
    page.close()
    return shots


def agents_shot(browser, scheme, cookies, base):
    ctx = browser.new_context(viewport={"width": AGENTS["width"], "height": 1200}, device_scale_factor=AGENTS_SCALE,
                              color_scheme=scheme, locale="en-US")
    ctx.add_cookies(cookies)
    page = ctx.new_page()
    page.goto(base + "/agents")
    page.wait_for_selector("#scopes input")
    settle(page)
    top = page.locator("section.card").first.bounding_box()["y"]
    png = page.screenshot(clip={"x": 0, "y": top, **AGENTS})
    ctx.close()
    return png


def compose(browser, scheme, shots, size, scale=SCALE, margin=40):
    """Frame the shots side by side on a plain background."""
    bg, line = STYLE[scheme]
    w, h = size
    imgs = "".join(f'<img src="data:image/png;base64,{base64.b64encode(s).decode()}" style="width:{w}px;height:{h}px">' for s in shots)
    width = margin * 2 + len(shots) * (w + 2) + (len(shots) - 1) * 32
    height = margin * 2 + h + 2
    html = (f"<!doctype html><style>html,body{{margin:0;background:{bg}}}"
            f"main{{display:flex;gap:32px;padding:{margin}px}}img{{display:block;border:1px solid {line}}}</style><main>{imgs}</main>")
    page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=scale)
    page.set_content(html)
    page.wait_for_load_state("load")
    png = page.screenshot()
    page.close()
    return png


def strip_png(data):
    """Keep only the chunks needed to draw the image (drops text, time, gamma and colour-profile chunks)."""
    keep = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
    out, pos = [data[:8]], 8
    while pos < len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if kind in keep:
            out.append(data[pos:pos + 12 + n])
        pos += 12 + n
    return b"".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("binary", type=Path, help="the moneyhub release binary")
    ap.add_argument("--out", type=Path, default=ROOT / "docs/images")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="plainbook-shots-") as tmp:
        proc, base = start_demo(args.binary.resolve(), Path(tmp))
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                for scheme in ("light", "dark"):
                    ctx = browser.new_context(viewport=PHONE, device_scale_factor=SCALE, color_scheme=scheme,
                                              timezone_id="America/New_York", locale="en-US")
                    ctx.clock.install(time=CLOCK)
                    page = ctx.new_page()
                    page.goto(base + "/")
                    page.fill("#pin", "demo")
                    page.click("button[type=submit]")
                    page.wait_for_selector("#pin", state="hidden", timeout=15000)
                    page.close()
                    results = {name: compose(browser, scheme, phone_shots(ctx, base, routes), PHONE.values())
                               for name, routes in IMAGES.items()}
                    shot = agents_shot(browser, scheme, ctx.cookies(), base)
                    results["agents"] = compose(browser, scheme, [shot], AGENTS.values(), AGENTS_SCALE, 21)
                    for name, png in results.items():
                        path = args.out / f"{name}-{scheme}.png"
                        path.write_bytes(strip_png(png))
                        print(path)
                    ctx.close()
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()
