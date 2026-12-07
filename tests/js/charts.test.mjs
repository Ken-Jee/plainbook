import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const MHChart = require("../../moneyhub_oss/static/charts.js");
const M = MHChart.math;
const fmt = (c) => "$" + (c / 100).toLocaleString("en-US", { maximumFractionDigits: 0 });
const MINUS = "−";

const FIXTURE = [
  { key: "2030-01", label: "Jan 30", value: 120000 },
  { key: "2030-02", label: "Feb 30", value: 95000 },
  { key: "2030-03", label: "Mar 30", value: 100050 },
  { key: "2030-04", label: "Apr 30", value: 310000 },
  { key: "2030-05", label: "May 30", value: 40000, partial: true },
];
const TYPICAL = 100000;

test("module exports the public API in node", () => {
  for (const k of ["bars", "line", "math", "stats"]) assert.ok(k in MHChart, k);
  assert.ok(Array.isArray(MHChart.stats.frames));
  MHChart.stats.frames.push(1);
  MHChart.stats.reset();
  assert.equal(MHChart.stats.frames.length, 0);
});

test("niceScale: 0, 1, 99, 123456, 9999999", () => {
  assert.deepEqual(M.niceScale(0), { max: 100, step: 100, ticks: [0, 100] });
  assert.deepEqual(M.niceScale(1), { max: 1, step: 1, ticks: [0, 1] });
  assert.deepEqual(M.niceScale(99), { max: 100, step: 25, ticks: [0, 25, 50, 75, 100] });
  assert.deepEqual(M.niceScale(123456), { max: 150000, step: 50000, ticks: [0, 50000, 100000, 150000] });
  assert.deepEqual(M.niceScale(9999999), { max: 10000000, step: 2500000, ticks: [0, 2500000, 5000000, 7500000, 10000000] });
});

test("niceScale invariants over many values", () => {
  for (let v = 1; v < 5e8; v = Math.ceil(v * 1.37) + 3) {
    for (const mt of [3, 4]) {
      const s = M.niceScale(v, mt);
      assert.ok(s.max >= v, `max ${s.max} >= ${v}`);
      assert.equal(s.ticks[0], 0);
      assert.ok(s.ticks.length - 1 <= mt, `ticks for ${v}`);
      assert.ok(Number.isInteger(s.step) && s.step >= 1);
      const m = s.step / Math.pow(10, Math.floor(Math.log10(s.step)));
      assert.ok([1, 2, 2.5, 5].includes(m), `nice step ${s.step}`);
      assert.equal(s.ticks.at(-1), s.max);
    }
  }
  assert.equal(M.niceScale(-50).max, 100);
  assert.equal(M.niceScale(NaN).max, 100);
});

test("lineScale handles signed, flat and inverted ranges", () => {
  const s = M.lineScale(-12345, 67890);
  assert.ok(s.min <= -12345 && s.max >= 67890);
  assert.ok(s.ticks.includes(0));
  assert.ok(s.ticks.length - 1 <= 4);
  const f = M.lineScale(50000, 50000);
  assert.ok(f.min < 50000 && f.max > 50000);
  assert.deepEqual(M.lineScale(300, -300), M.lineScale(-300, 300));
  const z = M.lineScale(0, 0);
  assert.ok(z.min <= 0 && z.max > 0);
  for (let i = 0; i < 200; i++) {
    const a = Math.round(Math.sin(i) * 10 ** (i % 8)), b = a + Math.round(Math.abs(Math.cos(i)) * 10 ** (i % 7)) + 1;
    const r = M.lineScale(a, b, 4);
    assert.ok(r.min <= a && r.max >= b && r.ticks.length - 1 <= 4, `${a}..${b}`);
  }
});

test("clampView keeps integer windows inside [0, n]", () => {
  assert.deepEqual(M.clampView(-5, 3, 10), { start: 0, end: 8 });
  assert.deepEqual(M.clampView(8, 14, 10), { start: 4, end: 10 });
  assert.deepEqual(M.clampView(4, 5, 10), { start: 4, end: 7 });
  assert.deepEqual(M.clampView(0, 50, 10), { start: 0, end: 10 });
  assert.deepEqual(M.clampView(0, 1, 2), { start: 0, end: 2 });
  assert.deepEqual(M.clampView(0, 5, 0), { start: 0, end: 0 });
  assert.deepEqual(M.clampView(2.4, 6.6, 10), { start: 2, end: 7 });
});

test("zoomView keeps the point under the centre fixed", () => {
  const n = 24, v = { start: 0, end: 24 };
  for (const frac of [0, 0.25, 0.5, 0.8, 1]) {
    const before = M.indexAt(frac * 240, 0, 240, v);
    const z = M.zoomView(v, 2, frac, n);
    assert.equal(z.end - z.start, 12);
    const after = M.indexAt(frac * 240, 0, 240, z);
    assert.ok(Math.abs(after - before) <= 1, `frac ${frac}: ${before} -> ${after}`);
    assert.ok(before >= z.start && before < z.end, "centre point stays visible");
  }
  assert.deepEqual(M.zoomView({ start: 10, end: 14 }, 10, 0.5, 24), { start: 11, end: 14 });
  assert.deepEqual(M.zoomView({ start: 10, end: 14 }, 0.01, 0.5, 24), { start: 0, end: 24 });
  assert.deepEqual(M.zoomView({ start: 12, end: 24 }, 1, 0.5, 24), { start: 12, end: 24 });
  const out = M.zoomView({ start: 12, end: 24 }, 0.5, 1, 24);
  assert.deepEqual(out, { start: 0, end: 24 });
});

test("panView clamps at both ends", () => {
  const v = { start: 5, end: 10 };
  assert.deepEqual(M.panView(v, -3, 20), { start: 2, end: 7 });
  assert.deepEqual(M.panView(v, -30, 20), { start: 0, end: 5 });
  assert.deepEqual(M.panView(v, 30, 20), { start: 15, end: 20 });
  assert.deepEqual(M.panView(v, 2.6, 20), { start: 8, end: 13 });
  assert.deepEqual(M.panView(v, 0, 20), v);
});

test("indexAt and nearestIndex at the edges", () => {
  const v = { start: 10, end: 20 };
  assert.equal(M.indexAt(0, 0, 100, v), 10);
  assert.equal(M.indexAt(9.99, 0, 100, v), 10);
  assert.equal(M.indexAt(10, 0, 100, v), 11);
  assert.equal(M.indexAt(99.9, 0, 100, v), 19);
  assert.equal(M.indexAt(100, 0, 100, v), 19);
  assert.equal(M.indexAt(-50, 0, 100, v), 10);
  assert.equal(M.indexAt(500, 0, 100, v), 19);
  assert.equal(M.indexAt(25, 20, 100, v), 10);
  assert.equal(M.indexAt(5, 0, 100, { start: 0, end: 0 }), -1);
  const lv = { start: 0, end: 365 };
  assert.equal(M.nearestIndex(0, 0, 364, lv), 0);
  assert.equal(M.nearestIndex(364, 0, 364, lv), 364);
  assert.equal(M.nearestIndex(181.6, 0, 364, lv), 182);
  assert.equal(M.nearestIndex(-9, 0, 364, lv), 0);
  assert.equal(M.nearestIndex(999, 0, 364, lv), 364);
  assert.equal(M.nearestIndex(50, 0, 100, { start: 7, end: 8 }), 7);
});

test("barGeometry: bands, gaps and centres", () => {
  const g = M.barGeometry({ start: 2, end: 6 }, 10, 400, 0.25);
  assert.equal(g.length, 4);
  assert.deepEqual(g.map((b) => b.i), [2, 3, 4, 5]);
  assert.equal(g[0].w, 75);
  assert.equal(g[0].x, 10 + 12.5);
  assert.equal(g[0].cx, 60);
  assert.equal(g[3].x + g[3].w, 410 - 12.5);
  for (const b of g) assert.equal(M.indexAt(b.cx, 10, 400, { start: 2, end: 6 }), b.i);
  assert.deepEqual(M.barGeometry({ start: 3, end: 3 }, 0, 100), []);
});

test("defaultReadout against the synthetic fixture", () => {
  assert.deepEqual(M.defaultReadout(FIXTURE[0], TYPICAL, fmt), { title: "Jan 30", value: "$1,200", sub: "+$200 vs typical" });
  assert.deepEqual(M.defaultReadout(FIXTURE[1], TYPICAL, fmt), { title: "Feb 30", value: "$950", sub: MINUS + "$50 vs typical" });
  assert.deepEqual(M.defaultReadout(FIXTURE[2], TYPICAL, fmt), { title: "Mar 30", value: "$1,001", sub: "at typical" });
  assert.deepEqual(M.defaultReadout(FIXTURE[4], TYPICAL, fmt), { title: "May 30 · so far", value: "$400", sub: MINUS + "$600 vs typical" });
  assert.deepEqual(M.defaultReadout(FIXTURE[0], null, fmt), { title: "Jan 30", value: "$1,200", sub: "" });
  assert.deepEqual(M.defaultReadout({ ...FIXTURE[0], sub: "3 charges" }, TYPICAL, fmt).sub, "3 charges");
  assert.equal(M.defaultReadout({ key: "2030-06", label: "Jun 30", value: 100099 }, TYPICAL, fmt).sub, "at typical");
  assert.equal(M.defaultReadout({ key: "2030-06", label: "Jun 30", value: 100100 }, TYPICAL, fmt).sub, "+$1 vs typical");
});

test("lineReadout: vs first guide, else since previous point", () => {
  const pts = [
    { key: "2030-06-01", label: "Jun 1", value: 50000 },
    { key: "2030-06-02", label: "Jun 2", value: 52000 },
    { key: "2030-06-03", label: "Jun 3", value: 49000 },
    { key: "2030-06-04", label: "Jun 4", value: -2500 },
  ];
  assert.deepEqual(M.lineReadout(pts[1], pts[0], null, fmt), { title: "Jun 2", value: "$520", sub: "+$20 since Jun 1" });
  assert.deepEqual(M.lineReadout(pts[2], pts[1], null, fmt), { title: "Jun 3", value: "$490", sub: MINUS + "$30 since Jun 2" });
  assert.deepEqual(M.lineReadout(pts[0], null, null, fmt), { title: "Jun 1", value: "$500", sub: "" });
  assert.deepEqual(M.lineReadout(pts[1], pts[0], { value: 50000, label: "typical" }, fmt), { title: "Jun 2", value: "$520", sub: "+$20 vs typical" });
  assert.equal(M.lineReadout(pts[0], null, { value: 50050, label: "typical" }, fmt).sub, "at typical");
  assert.equal(M.lineReadout(pts[3], pts[2], null, fmt).sub, MINUS + "$515 since Jun 3");
});

test("thinLabels never lets labels overlap", () => {
  assert.equal(M.thinLabels(12, 358), 2);
  assert.equal(M.thinLabels(6, 358), 1);
  assert.equal(M.thinLabels(365, 320), 51);
  assert.equal(M.thinLabels(0, 300), 1);
  for (let count = 1; count < 400; count += 7) for (const w of [200, 320, 358, 600]) {
    const step = M.thinLabels(count, w, 44);
    assert.ok((w / count) * step >= 44, `${count}@${w}`);
    if (step > 1) assert.ok((w / count) * (step - 1) < 44, "step is the smallest that fits");
  }
});

test("y domain is fixed from all points, not the visible window", () => {
  const pts = Array.from({ length: 24 }, (_, i) => ({ key: "k" + i, value: i === 3 ? 900000 : 50000 + i * 1000 }));
  const fixed = M.niceScale(Math.max(...pts.map((p) => p.value), TYPICAL));
  const v1 = { start: 12, end: 24 }, v2 = M.panView(v1, -12, 24), v3 = M.zoomView(v1, 3, 0.5, 24);
  const windowed = (v) => M.niceScale(Math.max(...pts.slice(v.start, v.end).map((p) => p.value), TYPICAL)).max;
  assert.notEqual(windowed(v1), fixed.max);
  assert.equal(fixed.max, 1000000);
  for (const v of [v1, v2, v3]) assert.ok(fixed.max >= windowed(v));
});

test("bars controller: fixed scale, default window, setView/getView/select", () => {
  const made = [];
  const node = (tag) => {
    const n = {
      tag, children: [], attrs: {}, style: {}, classList: { s: new Set(), add(c) { this.s.add(c); }, remove(c) { this.s.delete(c); }, toggle(c, on) { on ? this.s.add(c) : this.s.delete(c); }, contains(c) { return this.s.has(c); } },
      set className(v) { v.split(" ").forEach((c) => this.classList.add(c)); },
      appendChild(c) { this.children.push(c); c.parentNode = this; return c; },
      removeChild(c) { this.children.splice(this.children.indexOf(c), 1); c.parentNode = null; },
      get firstChild() { return this.children[0] || null; },
      setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k]; },
      addEventListener() {}, removeEventListener() {},
      getBoundingClientRect() { return { left: 0, top: 0, width: 390, height: 190 }; },
      clientWidth: 358, offsetWidth: 100, textContent: "",
    };
    made.push(n);
    return n;
  };
  globalThis.document = { createElement: node, createElementNS: (_, t) => node(t) };
  try {
    const host = node("div");
    const pts = Array.from({ length: 25 }, (_, i) => ({ key: `2030-${String(i).padStart(2, "0")}`, label: "M" + i, value: i === 2 ? 500000 : 80000, partial: i === 24 }));
    const selected = [];
    const c = MHChart.bars(host, { points: pts, typical: 90000, format: fmt, onSelect: (k) => selected.push(k) });
    assert.deepEqual(c.getView(), { start: 13, end: 25 });
    const ylabs = made.filter((n) => n.tag === "text" && n.attrs.class === "mhc-ylab").map((n) => n.textContent);
    assert.equal(ylabs.at(-1), "$6,000", "top tick comes from the off-screen max ($5,000), not the visible $800");
    assert.deepEqual(c.setView(-4, 2), { start: 0, end: 6 });
    assert.deepEqual(c.setView(5, 6), { start: 5, end: 8 });
    assert.deepEqual(c.setView(0, 99), { start: 0, end: 25 });
    c.setView(13, 25);
    c.select("2030-01");
    assert.ok(c.getView().start <= 1 && c.getView().end > 1, "select pans the selection into view");
    const xl = made.filter((n) => n.tag === "text" && n.attrs.class === "mhc-xlab" && n.parentNode);
    assert.ok(xl.length > 0 && xl.every((n) => +n.attrs.x >= 0 && +n.attrs.x <= 358));
    const reflab = made.find((n) => n.attrs.class === "mhc-reflab");
    assert.equal(reflab.textContent, "typical $900");
    c.destroy();
    assert.equal(host.children.length, 0);
  } finally {
    delete globalThis.document;
  }
});

const S = MHChart.spending;
test("tiles: income and spend share one scale; a zero is a flat stub", () => {
  const h = S.tileHeights([{ income_cents: 1000, spend_cents: 500 }, { income_cents: 0, spend_cents: 2000 }, { income_cents: 10, spend_cents: -40 }]);
  assert.deepEqual(h.map((x) => [x.inc, x.spd]), [[28, 14], [0, 56], [0, 0]]);
  assert.deepEqual(h.map((x) => [x.incZero, x.spdZero]), [[false, false], [true, false], [true, true]]);
  const html = S.periodTiles([{ start: "2030-05-01", label: "May", income_cents: 1, spend_cents: 1 }, { start: "2030-06-01", label: "Jun", partial: true, selected: true, income_cents: 1, spend_cents: 1 }], { tap: true });
  assert.equal((html.match(/<button/g) || []).length, 2);
  assert.match(html, /data-at="2030-06-01" data-cur="1" aria-pressed="true"/);
  assert.doesNotMatch(S.periodTiles([{ start: "x", label: "<b>", income_cents: 0, spend_cents: 0 }]), /<b>/);
});
test("ring: six biggest then Other, 2° gaps, no icon badges, total above the ring, shares add to one", () => {
  const list = [500, 300, 60, 50, 40, 30, 10, 10].map((c, i) => ({ id: "c" + i, label: "C" + i, cents: c }));
  const g = S.ringSegments(list);
  assert.deepEqual(g.segs.map((s) => s.id), ["c0", "c1", "c2", "c3", "c4", "c5", "other"]);
  assert.equal(g.segs.at(-1).cents, 20);
  assert.deepEqual(g.folded, ["c6", "c7"]);
  assert.equal(g.total, 1000);
  assert.ok(Math.abs(g.segs.reduce((a, s) => a + s.share, 0) - 1) < 1e-9);
  const gap = (2 / 360) * g.C, drawn = g.segs.reduce((a, s) => a + s.dash, 0);
  assert.ok(Math.abs(drawn + gap * g.segs.length - g.C) < 0.1);
  assert.equal(g.segs[0].offset, -Math.round((gap / 2) * 100) / 100);
  assert.equal(S.ringSegments([]).total, 0);
  assert.match(S.breakdownRing([], {}), /var\(--fill\)/);
  const html = S.breakdownRing(list.map((b) => ({ ...b, color: "var(--chart-1)", icon: "<svg class=icon></svg>" })), { caption: "Spent", hero: "<a class=t-hero>$10</a>" });
  assert.doesNotMatch(html, /sp-badge|class=icon/);
  assert.ok(html.indexOf("t-hero") < html.indexOf("<svg"), "the total comes before the ring");
});
test("mini ring: spent of planned, capped; over plan gets the ! badge", () => {
  assert.match(S.miniRing({ planned_cents: 100, spent_cents: 150, color: "var(--c-blue)" }), /class="over"/);
  assert.doesNotMatch(S.miniRing({ planned_cents: 100, spent_cents: 50, color: "var(--c-blue)" }), /class="over"/);
  const half = S.miniRing({ planned_cents: 100, spent_cents: 50, color: "x" }).match(/stroke-dasharray="([\d.]+) ([\d.]+)"/);
  assert.ok(Math.abs(+half[1] / +half[2] - 0.5) < 0.01);
});

const D = MHChart.dashboard;
test("dashboard line: one scale from 0, this month over the month's days, the dot at the last day, the guide at its value", () => {
  const g = D.dashGeometry({ values: [100, 300, 500], n: 31, ref: [200, 400, 1000], guide: 1000 });
  assert.equal(g.line.length, 3);
  assert.equal(g.line[0][0], 0);
  assert.equal(g.line[2][0], Math.round((2 / 30) * 360 * 100) / 100);
  assert.deepEqual(g.end, g.line[2]);
  assert.equal(g.guideY, 10);
  assert.equal(g.ref[2][1], 10);
  const zero = D.dashGeometry({ values: [0, 0], n: 2 });
  assert.equal(zero.line[0][1], 80);
  const nw = D.dashGeometry({ values: [-800, -900, -700], zero: false, guide: -800 });
  assert.equal(nw.line[1][1], 80);
  assert.equal(nw.line[2][1], 10);
  const html = D.dashLine({ values: [1, 2], n: 30, ref: [1, 3], guide: 3, guideLabel: "LAST MONTH", aria: "a <b>" });
  assert.match(html, /class="db-dot"/);
  assert.match(html, /LAST MONTH/);
  assert.match(html, /aria-label="a &lt;b&gt;"/);
  assert.doesNotMatch(D.dashLine({ values: [1, 2] }), /db-lab/);
});
