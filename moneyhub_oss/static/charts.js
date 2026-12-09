(function (root, factory) {
  "use strict";
  const M = factory(root);
  if (typeof module !== "undefined" && module.exports) module.exports = M;
  if (root) root.MHChart = M;
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  "use strict";
  const MINUS = "−";
  const SVGNS = "http://www.w3.org/2000/svg";
  const HOLD_MS = 180, SLOP_PX = 8, DOUBLE_TAP_MS = 300, TICK_MS = 120;

  function niceStepAtLeast(raw) {
    if (!(raw > 1)) return 1;
    let e = Math.pow(10, Math.floor(Math.log10(raw)));
    for (;;) {
      for (const m of [1, 2, 2.5, 5]) {
        const s = Math.round(m * e * 1000) / 1000;
        if (s >= raw - 1e-9 && Number.isInteger(s)) return s;
      }
      e *= 10;
    }
  }
  function niceScale(maxValue, maxTicks = 4) {
    maxTicks = Math.max(1, Math.floor(maxTicks) || 4);
    const mv = Number.isFinite(maxValue) && maxValue > 0 ? maxValue : 0;
    if (mv === 0) return { max: 100, step: 100, ticks: [0, 100] };
    const step = niceStepAtLeast(mv / maxTicks);
    const max = Math.ceil(mv / step - 1e-9) * step;
    const ticks = [];
    for (let t = 0; t <= max + 1e-9; t += step) ticks.push(t);
    return { max, step, ticks };
  }
  function lineScale(minValue, maxValue, maxTicks = 4) {
    maxTicks = Math.max(1, Math.floor(maxTicks) || 4);
    let lo = Number.isFinite(minValue) ? minValue : 0, hi = Number.isFinite(maxValue) ? maxValue : 0;
    if (lo > hi) [lo, hi] = [hi, lo];
    if (lo === hi) { const pad = Math.max(100, Math.abs(lo) * 0.1); lo -= lo >= 0 && lo - pad < 0 ? lo : pad; hi += pad; }
    let step = niceStepAtLeast((hi - lo) / maxTicks), a, b;
    for (;;) {
      a = Math.floor(lo / step + 1e-9) * step; b = Math.ceil(hi / step - 1e-9) * step;
      if ((b - a) / step <= maxTicks) break;
      step = niceStepAtLeast(step + 0.5);
    }
    const ticks = [];
    for (let t = a; t <= b + 1e-9; t += step) ticks.push(t === 0 ? 0 : t);
    return { min: a, max: b, step, ticks };
  }
  function clampView(start, end, n, minSpan = 3) {
    n = Math.max(0, Math.floor(n) || 0);
    if (n === 0) return { start: 0, end: 0 };
    const lo = Math.min(Math.max(1, minSpan), n);
    let s = Math.round(start), span = Math.round(end) - s;
    if (!Number.isFinite(s)) s = 0;
    if (!Number.isFinite(span)) span = n;
    span = Math.min(n, Math.max(lo, span));
    s = Math.min(n - span, Math.max(0, s));
    return { start: s, end: s + span };
  }
  function zoomView(view, factor, centreFrac, n, minSpan = 3) {
    const span = view.end - view.start;
    if (!(factor > 0) || n <= 0) return clampView(view.start, view.end, n, minSpan);
    const f = Math.min(1, Math.max(0, Number.isFinite(centreFrac) ? centreFrac : 0.5));
    const lo = Math.min(Math.max(1, minSpan), n);
    const ns = Math.min(n, Math.max(lo, Math.round(span / factor)));
    const c = view.start + f * span;
    const s = Math.round(c - f * ns);
    return clampView(s, s + ns, n, minSpan);
  }
  function panView(view, deltaPoints, n) {
    const d = Math.round(deltaPoints) || 0;
    return clampView(view.start + d, view.end + d, n, 1);
  }
  function indexAt(x, plotLeft, plotWidth, view) {
    const span = view.end - view.start;
    if (span <= 0) return -1;
    const i = view.start + Math.floor(((x - plotLeft) / plotWidth) * span);
    return Math.min(view.end - 1, Math.max(view.start, i));
  }
  function nearestIndex(x, plotLeft, plotWidth, view) {
    const span = view.end - view.start;
    if (span <= 0) return -1;
    if (span === 1) return view.start;
    const i = view.start + Math.round(((x - plotLeft) / plotWidth) * (span - 1));
    return Math.min(view.end - 1, Math.max(view.start, i));
  }
  function barGeometry(view, plotLeft, plotWidth, gapFrac = 0.25) {
    const span = view.end - view.start, out = [];
    if (span <= 0) return out;
    const band = plotWidth / span, w = band * (1 - gapFrac);
    for (let i = view.start; i < view.end; i++) out.push({ i, x: plotLeft + (i - view.start) * band + (band - w) / 2, w, cx: plotLeft + (i - view.start + 0.5) * band });
    return out;
  }
  function signed(diff, format) { return (diff >= 0 ? "+" : MINUS) + format(Math.abs(diff)); }
  function defaultReadout(point, typical, format) {
    const title = String(point.label == null ? point.key : point.label) + (point.partial ? " · so far" : "");
    let sub = "";
    if (point.sub) sub = String(point.sub);
    else if (typical != null && Number.isFinite(typical)) {
      const d = point.value - typical;
      sub = Math.abs(d) < 100 ? "at typical" : signed(d, format) + " vs typical";
    }
    return { title, value: format(point.value), sub };
  }
  function lineReadout(point, prev, guide, format) {
    const title = String(point.label == null ? point.key : point.label);
    let sub = "";
    if (point.sub) sub = String(point.sub);
    else if (guide && Number.isFinite(guide.value)) {
      const d = point.value - guide.value, gl = guide.label || "guide";
      sub = Math.abs(d) < 100 ? "at " + gl : signed(d, format) + " vs " + gl;
    } else if (prev) {
      const d = point.value - prev.value, pl = prev.label == null ? prev.key : prev.label;
      sub = Math.abs(d) < 100 ? "no change since " + pl : signed(d, format) + " since " + pl;
    }
    return { title, value: format(point.value), sub };
  }
  function thinLabels(count, plotWidth, minPx = 44) {
    if (count <= 0 || !(plotWidth > 0)) return 1;
    return Math.max(1, Math.ceil((count * minPx) / plotWidth));
  }
  const math = { niceScale, lineScale, clampView, zoomView, panView, indexAt, nearestIndex, barGeometry, defaultReadout, lineReadout, thinLabels, niceStepAtLeast };

  const stats = { frames: [], work: [], ticks: 0, reset() { this.frames.length = 0; this.work.length = 0; this.ticks = 0; } };
  function pushFrame(ms, workMs) {
    stats.frames.push(Math.round(ms * 100) / 100); if (stats.frames.length > 500) stats.frames.shift();
    stats.work.push(Math.round((workMs == null ? ms : workMs) * 100) / 100); if (stats.work.length > 500) stats.work.shift();
  }

  let uid = 0;
  function sv(tag, attrs, parent) {
    const n = document.createElementNS(SVGNS, tag);
    if (attrs) for (const k in attrs) if (attrs[k] != null) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  function hd(tag, cls, parent) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (parent) parent.appendChild(n);
    return n;
  }
  const estW = (s) => String(s).length * 8.2 + 2;
  const r1 = (v) => Math.round(v * 10) / 10;
  const now = () => (root.performance && performance.now ? performance.now() : Date.now());
  function reducedMotion() {
    try { return !!(root.matchMedia && root.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) { return false; }
  }

  function Chart(kind, el, opts) {
    const o = opts || {};
    this.kind = kind; this.el = el; this.o = o;
    this.points = (Array.isArray(o.points) ? o.points : []).filter((p) => p && Number.isFinite(p.value));
    this.n = this.points.length;
    this.format = typeof o.format === "function" ? o.format : (c) => "$" + Math.round(c / 100);
    this.formatAxis = typeof o.formatAxis === "function" ? o.formatAxis : this.format;
    this.H = Math.max(80, o.height || 190);
    this.minSpan = 3;
    this.zoomOn = (o.zoom != null ? !!o.zoom : (kind === "bars" ? this.n > 8 : true)) && this.n > this.minSpan;
    this.guides = kind === "line" ? (Array.isArray(o.guides) ? o.guides.filter((g) => g && Number.isFinite(g.value)) : []) : [];
    this.typical = kind === "bars" && Number.isFinite(o.typical) && o.typical > 0 ? o.typical : null;
    this.selKey = o.selected == null ? null : o.selected;
    this.hot = null; this.g = null; this.touches = new Map(); this.mouse = null;
    this.raf = 0; this.t0 = 0; this.lastX = 0; this.pendingView = null; this.kb = false;
    this.wheelSpan = null; this.wheelPan = 0; this.lastTap = null; this.selectTimer = 0; this.holdTimer = 0; this.fadeTimer = 0;
    const vals = this.points.map((p) => p.value);
    const ticks = this.H >= 150 ? 4 : 3;
    if (kind === "bars") this.scale = Object.assign({ min: 0 }, niceScale(Math.max(0, ...vals, this.typical || 0), ticks));
    else {
      const all = vals.concat(this.guides.map((g) => g.value), o.zero ? [0] : []);
      this.scale = lineScale(all.length ? Math.min(...all) : 0, all.length ? Math.max(...all) : 0, ticks);
      if (o.compact) {
        const lo = Math.min(...all), hi = Math.max(...all);
        if (lo < 0 && hi > 0) {
          const step = niceStepAtLeast((hi - lo) / 20);
          this.scale.min = Math.floor(lo / step) * step;
          this.scale.max = Math.ceil(hi / step) * step;
          this.scale.ticks = [this.scale.min, 0, this.scale.max];
        } else this.scale.ticks = [this.scale.min, (this.scale.min + this.scale.max) / 2, this.scale.max];
      }
    }
    const win = this.zoomOn ? (o.initialWindow > 0 ? Math.floor(o.initialWindow) : (kind === "bars" ? 12 : this.n)) : this.n;
    this.defView = clampView(this.n - win, this.n, this.n, this.minSpan);
    this.view = this.ensureVisible(this.defView, this.indexOf(this.selKey));
    this.build();
  }
  const P = Chart.prototype;

  P.indexOf = function (key) {
    if (key == null) return -1;
    for (let i = 0; i < this.n; i++) if (this.points[i].key === key) return i;
    return -1;
  };
  P.ensureVisible = function (v, i) {
    if (i < 0 || (i >= v.start && i < v.end)) return v;
    const span = v.end - v.start;
    return i < v.start ? clampView(i, i + span, this.n, this.minSpan) : clampView(i - span + 1, i + 1, this.n, this.minSpan);
  };
  P.span = function () { return this.view.end - this.view.start; };
  P.canPan = function () { return this.zoomOn && this.span() < this.n; };
  P.isDefault = function () { return this.view.start === this.defView.start && this.view.end === this.defView.end; };

  P.build = function () {
    const el = this.el;
    while (el.firstChild) el.removeChild(el.firstChild);
    const rootEl = hd("div", "mhc mhc-k-" + this.kind, el);
    rootEl.tabIndex = 0;
    rootEl.setAttribute("role", "application");
    rootEl.setAttribute("aria-roledescription", "chart");
    rootEl.setAttribute("aria-label", (this.o.ariaLabel || (this.kind === "bars" ? "Monthly totals" : "Chart")) + ". Arrow keys move through the points, Enter opens one" + (this.zoomOn ? ", plus and minus zoom" : "") + ".");
    rootEl.style.height = this.H + "px";
    this.root = rootEl;
    this.svg = sv("svg", { class: "mhc-svg", "aria-hidden": "true", focusable: "false" }, rootEl);
    this.ctl = hd("div", "mhc-ctl", rootEl);
    this.olderBtn = hd("button", "mhc-btn mhc-older", this.ctl);
    this.olderBtn.type = "button"; this.olderBtn.textContent = "← older"; this.olderBtn.hidden = true;
    this.olderBtn.setAttribute("aria-label", "Show older");
    this.resetBtn = hd("button", "mhc-btn mhc-reset", this.ctl);
    this.resetBtn.type = "button"; this.resetBtn.textContent = "Reset"; this.resetBtn.hidden = true;
    this.resetBtn.setAttribute("aria-label", "Reset zoom");
    this.readout = hd("div", "mhc-readout", rootEl);
    this.readout.setAttribute("aria-hidden", "true");
    this.rbox = hd("div", "mhc-rbox", this.readout);
    this.rt = hd("div", "mhc-rt", this.rbox); this.rv = hd("div", "mhc-rv", this.rbox); this.rs = hd("div", "mhc-rs", this.rbox);
    this.live = hd("div", "mhc-sr", rootEl);
    this.live.setAttribute("aria-live", "polite");
    this.bind();
    this.W = Math.max(120, Math.round(el.clientWidth || rootEl.clientWidth || 320));
    this.render();
  };

  P.render = function () {
    const svg = this.svg, W = this.W, H = this.H, sc = this.scale;
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    svg.setAttribute("width", W); svg.setAttribute("height", H);
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    const tickLabels = sc.ticks.map((t) => this.formatAxis(t));
    const gutter = Math.ceil(Math.max(24, ...tickLabels.map(estW))) + 6;
    const padT = this.zoomOn ? 32 : 10, padB = this.o.compact ? 10 : 26;
    const inset = this.kind === "line" ? 6 : 1;
    const p = this.plot = { l: this.o.axisLeft ? gutter : inset, r: this.o.axisLeft ? W - inset : W - gutter - (inset - 1), t: padT, b: H - padB };
    p.w = Math.max(10, p.r - p.l); p.h = Math.max(10, p.b - p.t);
    this.y = (v) => p.b - ((v - sc.min) / (sc.max - sc.min || 1)) * p.h;
    this.uid = "mhc" + (++uid);
    const defs = sv("defs", null, svg);
    const clip = sv("clipPath", { id: this.uid + "c" }, defs);
    sv("rect", { x: p.l - 6, y: p.t - 6, width: p.w + 12, height: p.h + 12 }, clip);
    if (this.kind === "bars") {
      const pat = sv("pattern", { id: this.uid + "h", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" }, defs);
      sv("rect", { class: "mhc-hatch-bg", width: 6, height: 6 }, pat);
      sv("line", { class: "mhc-hatch-ln", x1: 0, y1: 0, x2: 0, y2: 6 }, pat);
    }
    const grid = sv("g", { class: "mhc-grid" }, svg);
    sc.ticks.forEach((t, k) => {
      const yy = Math.round(this.y(t)) + 0.5;
      sv("line", { class: t === 0 ? "mhc-gl mhc-base" : "mhc-gl", x1: p.l, x2: p.r, y1: yy, y2: yy }, grid);
      const tx = sv("text", { class: "mhc-ylab", x: this.o.axisLeft ? gutter - 8 : W - 2, y: yy, "text-anchor": "end", "dominant-baseline": "central" }, grid);
      tx.textContent = tickLabels[k];
    });
    this.gData = sv("g", { class: "mhc-data", "clip-path": this.kind === "line" ? "url(#" + this.uid + "c)" : null }, svg);
    const over = sv("g", { class: "mhc-over" }, svg);
    const refs = this.kind === "bars" ? (this.typical != null ? [{ value: this.typical, label: "typical " + this.format(this.typical), cls: "mhc-typ" }] : [])
      : this.guides.map((g) => ({ value: g.value, label: g.label ? g.label + " " + this.format(g.value) : this.format(g.value), cls: "mhc-guide" }));
    refs.forEach((g) => {
      const yy = r1(this.y(g.value));
      sv("line", { class: "mhc-ref " + g.cls, x1: p.l, x2: p.r, y1: yy, y2: yy }, over);
      const below = yy - 20 < (this.zoomOn ? 30 : 4);
      const ty = below ? yy + 16 : yy - 7;
      const bg = sv("rect", { class: "mhc-reflab-bg", x: p.l + 1, y: ty - 14, width: estW(g.label) + 6, height: 19, rx: 4 }, over);
      const tx = sv("text", { class: "mhc-reflab", x: p.l + 4, y: ty }, over);
      tx.textContent = g.label;
      try { const w = tx.getComputedTextLength(); if (w > 0) bg.setAttribute("width", Math.ceil(w) + 7); } catch (e) { }
    });
    this.gX = sv("g", { class: "mhc-x" }, svg);
    if (this.kind === "line") {
      this.cursor = sv("line", { class: "mhc-cursor", x1: 0, x2: 0, y1: p.t, y2: p.b, visibility: "hidden" }, svg);
      this.hotDot = sv("circle", { class: "mhc-hotdot", r: 5, cx: 0, cy: 0, visibility: "hidden" }, svg);
    }
    sv("rect", { class: "mhc-hit", x: 0, y: 0, width: W, height: H }, svg);
    if (!this.n) {
      const tx = sv("text", { class: "mhc-empty", x: p.l + p.w / 2, y: p.t + p.h / 2, "text-anchor": "middle" }, svg);
      tx.textContent = "No data yet";
    }
    this.renderView();
  };

  P.renderView = function () {
    const g = this.gData, gx = this.gX, p = this.plot, v = this.view, n = this.n;
    while (g.firstChild) g.removeChild(g.firstChild);
    while (gx.firstChild) gx.removeChild(gx.firstChild);
    this.barEls = new Map();
    const span = v.end - v.start;
    if (n && span > 0) {
      const axisText = (q) => q.axis != null ? q.axis : q.label == null ? q.key : q.label;
      const maxLab = Math.max(...this.points.slice(v.start, v.end).map((q) => estW(axisText(q))));
      const step = thinLabels(span, p.w, Math.max(44, maxLab + 10));
      // Line charts: labels spread evenly from the first point to the last. The end labels sit flush with the
      // edges, so neighbours need one and a half label widths between centres.
      const fit = Math.max(2, Math.min(span, Math.floor(p.w / (1.5 * maxLab + 8)) + 1));
      const even = this.kind === "bars" || span < 2 ? null : new Set(Array.from({ length: fit }, (_, j) => v.start + Math.round((j * (span - 1)) / (fit - 1))));
      const xs = this.kind === "bars" ? null : (i) => p.l + (span > 1 ? ((i - v.start) / (span - 1)) * p.w : p.w / 2);
      if (this.kind === "bars") {
        const geo = barGeometry(v, p.l, p.w, 0.28);
        const capW = 56;
        for (const b of geo) {
          const q = this.points[b.i], val = Math.max(0, q.value);
          const w = Math.min(b.w, capW), x = b.cx - w / 2;
          let top = this.y(val), h = p.b - top;
          if (val > 0 && h < 1.5) { h = 1.5; top = p.b - h; }
          const rr = Math.min(4, w / 2, h);
          const d = h > 0 ? "M" + r1(x) + "," + r1(p.b) + "V" + r1(top + rr) + "Q" + r1(x) + "," + r1(top) + " " + r1(x + rr) + "," + r1(top) + "H" + r1(x + w - rr) + "Q" + r1(x + w) + "," + r1(top) + " " + r1(x + w) + "," + r1(top + rr) + "V" + r1(p.b) + "Z" : "M0,0";
          const el = sv("path", { class: "mhc-bar", d }, g);
          this.barEls.set(b.i, el);
          this.styleBar(b.i);
        }
        this.cx = (i) => p.l + (i - v.start + 0.5) * (p.w / span);
      } else {
        this.cx = xs;
        const a = Math.max(0, v.start - 1), z = Math.min(n - 1, v.end);
        let d = "";
        for (let i = a; i <= z; i++) d += (i === a ? "M" : "L") + r1(xs(i)) + "," + r1(this.y(this.points[i].value));
        const base = r1(this.y(this.scale.min));
        sv("path", { class: "mhc-area", d: d + "L" + r1(xs(z)) + "," + base + "L" + r1(xs(a)) + "," + base + "Z" }, g);
        sv("path", { class: "mhc-line", d }, g);
        if (this.o.endpoint) sv("circle", { class: "mhc-dot", cx: r1(xs(z)), cy: r1(this.y(this.points[z].value)), r: 3 }, g);
        if (this.o.dots && span <= 62) for (let i = v.start; i < v.end; i++) sv("circle", { class: "mhc-dot", cx: r1(xs(i)), cy: r1(this.y(this.points[i].value)), r: span > 31 ? 2 : 3 }, g);
        const si = this.indexOf(this.selKey);
        if (si >= v.start && si < v.end) sv("circle", { class: "mhc-seldot", cx: r1(xs(si)), cy: r1(this.y(this.points[si].value)), r: 4.5 }, g);
      }
      const ly = this.H - 7;
      let prev = null;
      for (let i = v.start; i < v.end; i++) {
        if (this.o.compact) break;
        if (even ? !even.has(i) : (n - 1 - i) % step !== 0) continue;
        const q = this.points[i], s = axisText(q), w = estW(s);
        let x = this.cx(i), anchor = "middle", left = x - w / 2;
        if (x - w / 2 < 0) { x = 0; anchor = "start"; left = 0; } else if (x + w / 2 > p.l + p.w) { x = p.l + p.w; anchor = "end"; left = x - w; }
        if (prev && left < prev.right + 6) prev.el.remove();
        const tx = sv("text", { class: "mhc-xlab", x: r1(x), y: ly, "text-anchor": anchor }, gx);
        tx.textContent = s;
        prev = { el: tx, right: left + w };
      }
    }
    this.olderBtn.hidden = !(this.zoomOn && v.start > 0);
    this.resetBtn.hidden = !(this.zoomOn && !this.isDefault());
    if (this.hot != null) {
      if (this.hot < v.start || this.hot >= v.end) this.setHot(null);
      else { const h = this.hot; this.hot = null; this.setHot(h, false); }
    }
  };

  P.styleBar = function (i) {
    const el = this.barEls && this.barEls.get(i);
    if (!el) return;
    const q = this.points[i], sel = q.key === this.selKey;
    el.classList.toggle("mhc-sel", sel);
    el.classList.toggle("mhc-partial", !!q.partial);
    el.style.fill = q.partial && !sel ? "url(#" + this.uid + "h)" : "";
  };

  P.readoutFor = function (i) {
    const q = this.points[i];
    const ctx = { index: i, points: this.points, prev: i > 0 ? this.points[i - 1] : null, typical: this.typical, guides: this.guides, format: this.format, kind: this.kind };
    let r = null;
    if (typeof this.o.readout === "function") { try { r = this.o.readout(q, ctx); } catch (e) { r = null; } }
    if (!r) r = this.kind === "bars" ? defaultReadout(q, this.typical, this.format) : lineReadout(q, ctx.prev, this.guides[0] || null, this.format);
    return { title: String(r.title == null ? "" : r.title), value: String(r.value == null ? "" : r.value), sub: String(r.sub == null ? "" : r.sub) };
  };
  P.setHot = function (i, tick) {
    if (i === this.hot) return false;
    const old = this.hot;
    this.hot = i;
    if (this.kind === "bars") {
      if (old != null && this.barEls.get(old)) this.barEls.get(old).classList.remove("mhc-hot");
      if (i != null && this.barEls.get(i)) this.barEls.get(i).classList.add("mhc-hot");
    }
    this.root.classList.toggle("mhc-active", i != null);
    if (i == null) {
      if (this.kind === "line") { this.cursor.setAttribute("visibility", "hidden"); this.hotDot.setAttribute("visibility", "hidden"); }
      this.readout.classList.remove("mhc-show");
      return true;
    }
    const x = this.cx(i);
    if (this.kind === "line") {
      const yy = r1(this.y(this.points[i].value));
      this.cursor.setAttribute("x1", r1(x)); this.cursor.setAttribute("x2", r1(x)); this.cursor.setAttribute("visibility", "visible");
      this.hotDot.setAttribute("cx", r1(x)); this.hotDot.setAttribute("cy", yy); this.hotDot.setAttribute("visibility", "visible");
    }
    const r = this.readoutFor(i);
    this.rt.textContent = r.title; this.rv.textContent = r.value; this.rs.textContent = r.sub;
    this.readout.classList.add("mhc-show");
    clearTimeout(this.fadeTimer);
    const bw = this.readout.offsetWidth || 120;
    const left = Math.max(0, Math.min(this.W - bw, x - bw / 2));
    this.readout.style.transform = "translate3d(" + Math.round(left) + "px,0,0)";
    if (tick && !reducedMotion()) {
      stats.ticks++;
      const target = this.kind === "bars" ? this.barEls.get(i) : this.hotDot;
      try {
        if (this.rbox.animate) this.rbox.animate([{ transform: "scale(1.035)" }, { transform: "scale(1)" }], { duration: TICK_MS, easing: "ease-out" });
        if (target && target.animate) target.animate(this.kind === "bars" ? [{ opacity: 0.55 }, { opacity: 1 }] : [{ transform: "scale(1.5)" }, { transform: "scale(1)" }], { duration: TICK_MS, easing: "ease-out" });
      } catch (e) { }
    }
    return true;
  };
  P.hitIndex = function (clientX) {
    const rect = this.svg.getBoundingClientRect();
    const x = clientX - rect.left;
    return this.kind === "bars" ? indexAt(x, this.plot.l, this.plot.w, this.view) : nearestIndex(x, this.plot.l, this.plot.w, this.view);
  };
  P.fracAt = function (clientX) {
    const rect = this.svg.getBoundingClientRect();
    return Math.min(1, Math.max(0, (clientX - rect.left - this.plot.l) / this.plot.w));
  };
  P.queue = function () {
    if (this.raf) return;
    this.t0 = now();
    const raf = root.requestAnimationFrame || ((f) => setTimeout(f, 16));
    this.raf = raf(() => this.flush());
  };
  P.flush = function () {
    this.raf = 0;
    if (this.destroyed) return;
    const w0 = now();
    if (this.pendingView) { const pv = this.pendingView; this.pendingView = null; this.applyView(pv); }
    const mode = this.g ? this.g.mode : (this.mouse ? "drag" : "hover");
    if (mode === "scrub" || mode === "hover") {
      if (mode === "hover" && !this.hovering) return;
      const i = this.hitIndex(this.lastX);
      if (i >= 0) this.setHot(i, mode === "scrub");
      const t = now();
      pushFrame(t - this.t0, t - w0);
    }
  };

  P.applyView = function (v, keepWheel) {
    v = clampView(v.start, v.end, this.n, this.minSpan);
    if (v.start === this.view.start && v.end === this.view.end) return false;
    this.view = v;
    if (!keepWheel) { this.wheelSpan = null; this.wheelPan = 0; }
    this.renderView();
    return true;
  };
  P.resetView = function () { this.applyView(this.defView); };
  P.zoomBy = function (factor, frac) { this.applyView(zoomView(this.view, factor, frac, this.n, this.minSpan)); };

  P.on = function (target, type, fn, opt) {
    target.addEventListener(type, fn, opt);
    (this.offs || (this.offs = [])).push(() => target.removeEventListener(type, fn, opt));
  };
  P.bind = function () {
    const r = this.root;
    this.on(r, "pointerdown", (e) => this.onDown(e));
    this.on(r, "pointermove", (e) => this.onMove(e));
    this.on(r, "pointerup", (e) => this.onUp(e, false));
    this.on(r, "pointercancel", (e) => this.onUp(e, true));
    this.on(r, "pointerleave", (e) => { if (e.pointerType !== "touch") { this.hovering = false; if (!this.kb && !this.mouse) this.setHot(null); } });
    this.on(r, "touchmove", (e) => {
      const m = this.g && this.g.mode;
      if (m === "scrub" || m === "pan" || m === "pinch" || (this.zoomOn && e.touches && e.touches.length > 1)) { if (e.cancelable) e.preventDefault(); }
    }, { passive: false });
    this.on(r, "contextmenu", (e) => { if (this.g) e.preventDefault(); });
    const gs = (e) => {
      if (!this.zoomOn) return;
      e.preventDefault();
      if (this.touches.size) return;
      if (e.type === "gesturestart") this.gz = { view: this.view, frac: this.fracAt(e.clientX) };
      else if (e.type === "gesturechange" && this.gz && e.scale > 0) { this.pendingView = zoomView(this.gz.view, e.scale, this.gz.frac, this.n, this.minSpan); this.queue(); }
      else if (e.type === "gestureend") this.gz = null;
    };
    for (const t of ["gesturestart", "gesturechange", "gestureend"]) this.on(r, t, gs, { passive: false });
    this.on(r, "wheel", (e) => this.onWheel(e), { passive: false });
    this.on(r, "keydown", (e) => this.onKey(e));
    this.on(r, "blur", () => { if (this.kb) { this.kb = false; this.setHot(null); } });
    this.on(this.resetBtn, "click", (e) => { e.stopPropagation(); this.resetView(); });
    this.on(this.olderBtn, "click", (e) => { e.stopPropagation(); this.applyView(panView(this.view, -Math.max(1, this.span() - 1), this.n)); });
    if (root.ResizeObserver) {
      this.ro = new root.ResizeObserver(() => this.resize());
      this.ro.observe(this.el);
    } else if (root.addEventListener) this.on(root, "resize", () => this.resize());
  };
  P.resize = function () {
    if (this.destroyed) return;
    const w = Math.round(this.el.clientWidth);
    if (w > 0 && w !== this.W) { this.W = w; const h = this.hot; this.hot = null; this.render(); if (h != null && (this.kb || (this.g && this.g.mode === "scrub"))) this.setHot(h, false); }
  };
  P.isUi = (e) => !!(e.target && e.target.closest && e.target.closest("button"));
  P.select_ = function (i) {
    if (i < 0 || i >= this.n || typeof this.o.onSelect !== "function") return;
    this.o.onSelect(this.points[i].key);
  };
  P.onDown = function (e) {
    if (this.isUi(e) || !this.n) return;
    if (e.pointerType !== "touch") {
      if (e.button !== 0) return;
      this.mouse = { id: e.pointerId, x0: e.clientX, view0: this.view, moved: false };
      try { this.root.setPointerCapture(e.pointerId); } catch (err) { }
      return;
    }
    if (e.isPrimary) this.touches.clear();
    try { this.root.setPointerCapture(e.pointerId); } catch (err) { }
    this.touches.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (this.touches.size === 1) {
      this.g = { id: e.pointerId, x0: e.clientX, y0: e.clientY, t0: now(), mode: "pending" };
      this.lastX = e.clientX;
      clearTimeout(this.holdTimer);
      this.holdTimer = setTimeout(() => this.startScrub(), HOLD_MS);
    } else if (this.touches.size === 2) {
      clearTimeout(this.holdTimer);
      if (this.g && this.g.mode === "scrub") this.endScrub();
      if (this.zoomOn) {
        const [a, b] = [...this.touches.values()];
        const mid = (a.x + b.x) / 2, f = this.fracAt(mid), span = this.span();
        this.g = { mode: "pinch", d0: Math.max(20, Math.hypot(a.x - b.x, a.y - b.y)), view0: this.view, c0: this.view.start + f * span };
      } else if (this.g) this.g.mode = "none";
    } else if (this.g) this.g.mode = "none";
  };
  P.startScrub = function () {
    const g = this.g;
    if (!g || g.mode !== "pending") return;
    g.mode = "scrub";
    this.kb = false;
    this.root.classList.add("mhc-scrubbing");
    this.t0 = now();
    const i = this.hitIndex(this.lastX);
    if (i >= 0) this.setHot(i, true);
    pushFrame(now() - this.t0);
  };
  P.endScrub = function () {
    this.root.classList.remove("mhc-scrubbing");
    if (this.g) this.g.mode = "none";
    this.setHot(null);
  };
  P.onMove = function (e) {
    if (e.pointerType !== "touch") {
      const m = this.mouse;
      if (m && m.id === e.pointerId) {
        if (!m.moved && Math.abs(e.clientX - m.x0) > SLOP_PX && this.canPan()) m.moved = true;
        if (m.moved) {
          this.pendingView = panView(m.view0, (-(e.clientX - m.x0) / this.plot.w) * (m.view0.end - m.view0.start), this.n);
          this.queue();
          return;
        }
      }
      if (this.kb) { this.kb = false; }
      this.hovering = true; this.lastX = e.clientX; this.queue();
      return;
    }
    const t = this.touches.get(e.pointerId);
    if (t) { t.x = e.clientX; t.y = e.clientY; }
    const g = this.g;
    if (!g) return;
    if (g.mode === "pending" && e.pointerId === g.id) {
      const dx = e.clientX - g.x0, dy = e.clientY - g.y0;
      if (Math.hypot(dx, dy) > SLOP_PX) {
        clearTimeout(this.holdTimer);
        if (this.canPan() && Math.abs(dx) > Math.abs(dy)) { g.mode = "pan"; g.view0 = this.view; }
        else g.mode = "none";
      }
    } else if (g.mode === "scrub" && e.pointerId === g.id) {
      this.lastX = e.clientX; this.queue();
    } else if (g.mode === "pan" && e.pointerId === g.id) {
      const span0 = g.view0.end - g.view0.start;
      this.pendingView = panView(g.view0, (-(e.clientX - g.x0) / this.plot.w) * span0, this.n);
      this.queue();
    } else if (g.mode === "pinch" && this.touches.size >= 2) {
      const [a, b] = [...this.touches.values()];
      const d = Math.max(20, Math.hypot(a.x - b.x, a.y - b.y)), f = this.fracAt((a.x + b.x) / 2);
      const span0 = g.view0.end - g.view0.start;
      const lo = Math.min(this.minSpan, this.n);
      const ns = Math.min(this.n, Math.max(lo, Math.round(span0 * (g.d0 / d))));
      const s = Math.round(g.c0 - f * ns);
      this.pendingView = clampView(s, s + ns, this.n, this.minSpan);
      this.queue();
    }
  };
  P.onUp = function (e, cancelled) {
    if (e.pointerType !== "touch") {
      const m = this.mouse;
      if (m && m.id === e.pointerId) {
        this.mouse = null;
        if (!m.moved && !cancelled && !this.isUi(e)) this.select_(this.hitIndex(e.clientX));
      }
      return;
    }
    this.touches.delete(e.pointerId);
    const g = this.g;
    if (g) {
      if (g.mode === "pending" && e.pointerId === g.id) {
        clearTimeout(this.holdTimer);
        if (!cancelled) this.tap(e.clientX);
        g.mode = "none";
      } else if (g.mode === "scrub" && e.pointerId === g.id) this.endScrub();
      else if (g.mode === "pinch" || g.mode === "pan") g.mode = "none";
    }
    if (!this.touches.size) this.g = null;
  };
  P.tap = function (clientX) {
    const t = now(), i = this.hitIndex(clientX);
    const lt = this.lastTap;
    if (lt && t - lt.t < DOUBLE_TAP_MS && Math.abs(clientX - lt.x) < 30) {
      this.lastTap = null; clearTimeout(this.selectTimer);
      this.resetView();
      return;
    }
    this.lastTap = { t, x: clientX };
    if (this.zoomOn && !this.isDefault()) {
      clearTimeout(this.selectTimer);
      this.selectTimer = setTimeout(() => { this.lastTap = null; this.select_(i); }, DOUBLE_TAP_MS);
    } else this.select_(i);
  };
  P.onWheel = function (e) {
    if (!this.zoomOn || !this.n) return;
    const unit = e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? 400 : 1;
    if (e.ctrlKey) {
      e.preventDefault();
      const span = this.span();
      const lo = Math.min(this.minSpan, this.n);
      this.wheelSpan = Math.min(this.n, Math.max(lo, (this.wheelSpan == null ? span : this.wheelSpan) * Math.exp(e.deltaY * unit * 0.01)));
      const ns = Math.round(this.wheelSpan);
      if (ns !== span) this.applyView(zoomView(this.view, span / ns, this.fracAt(e.clientX), this.n, this.minSpan), true);
      return;
    }
    const dx = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : (e.shiftKey ? e.deltaY : 0);
    if (!dx || !this.canPan()) return;
    e.preventDefault();
    this.wheelPan += ((dx * unit) / this.plot.w) * this.span();
    const whole = Math.trunc(this.wheelPan);
    if (whole) { this.wheelPan -= whole; this.applyView(panView(this.view, whole, this.n), true); }
  };
  P.onKey = function (e) {
    if (e.target !== this.root || !this.n || e.altKey || e.metaKey || e.ctrlKey) return;
    const k = e.key, n = this.n;
    let i = this.hot != null && this.kb ? this.hot : null;
    const start = () => { const s = this.indexOf(this.selKey); return s >= this.view.start && s < this.view.end ? s : this.view.end - 1; };
    let target = null;
    if (k === "ArrowRight") target = i == null ? start() : Math.min(n - 1, i + 1);
    else if (k === "ArrowLeft") target = i == null ? start() : Math.max(0, i - 1);
    else if (k === "Home") target = 0;
    else if (k === "End") target = n - 1;
    else if (k === "Enter" || k === " " || k === "Spacebar") { e.preventDefault(); if (i != null) this.select_(i); return; }
    else if (k === "Escape") { if (i != null) { e.preventDefault(); this.kb = false; this.setHot(null); } return; }
    else if (this.zoomOn && (k === "+" || k === "=")) { e.preventDefault(); this.zoomBy(1.5, i != null ? (i - this.view.start + 0.5) / this.span() : 1); return; }
    else if (this.zoomOn && (k === "-" || k === "_")) { e.preventDefault(); this.zoomBy(1 / 1.5, i != null ? (i - this.view.start + 0.5) / this.span() : 1); return; }
    else if (this.zoomOn && k === "0") { e.preventDefault(); this.resetView(); return; }
    else return;
    e.preventDefault();
    const t0 = now();
    this.kb = true;
    if (this.zoomOn) this.applyView(this.ensureVisible(this.view, target));
    this.setHot(target, false);
    const r = this.readoutFor(target);
    this.live.textContent = r.title + ": " + r.value + (r.sub ? ", " + r.sub : "");
    pushFrame(now() - t0);
  };

  function controller(c) {
    return {
      destroy() {
        if (c.destroyed) return;
        c.destroyed = true;
        clearTimeout(c.holdTimer); clearTimeout(c.selectTimer); clearTimeout(c.fadeTimer);
        if (c.raf && root.cancelAnimationFrame) root.cancelAnimationFrame(c.raf);
        if (c.ro) c.ro.disconnect();
        (c.offs || []).forEach((f) => f());
        if (c.root && c.root.parentNode) c.root.parentNode.removeChild(c.root);
      },
      select(key) {
        c.selKey = key == null ? null : key;
        const i = c.indexOf(c.selKey);
        if (i >= 0 && c.zoomOn) c.view = c.ensureVisible(c.view, i);
        c.renderView();
      },
      getView() { return { start: c.view.start, end: c.view.end }; },
      setView(start, end) { c.applyView({ start, end }); return { start: c.view.start, end: c.view.end }; },
    };
  }
  const escH = (v) => String(v == null ? "" : v).replace(/[&<>"'`]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" }[c]));
  const r2 = (v) => Math.round(v * 100) / 100;
  function tileHeights(tiles, full = 56) {
    const max = Math.max(1, ...tiles.map((t) => Math.max(t.spend_cents || 0, t.income_cents || 0)));
    return tiles.map((t) => {
      const inc = Math.max(0, Math.round(full * (t.income_cents || 0) / max)), spd = Math.max(0, Math.round(full * Math.max(0, t.spend_cents || 0) / max));
      return { inc, spd, incZero: inc < 2, spdZero: spd < 2 };
    });
  }
  function periodTiles(tiles, o = {}) {
    const hs = tileHeights(tiles);
    return `<div class="sp-tiles" role="group" aria-label="${escH(o.label || "Periods")}">${tiles.map((t, i) => {
      const h = hs[i], tag = o.tap ? "button" : "div";
      const attrs = o.tap ? ` type="button" data-act="sp-at" data-at="${escH(t.start)}"${t.partial ? ' data-cur="1"' : ""} aria-pressed="${!!t.selected}"` : ` role="img"${t.selected ? ' aria-current="true"' : ""}`;
      return `<${tag} class="sp-tile${t.selected ? " on" : ""}"${attrs} aria-label="${escH(o.aria ? o.aria(t) : t.label)}">
        <span class="bars" aria-hidden="true"><i class="inc${h.incZero ? " zero" : ""}" style="height:${h.inc}px"></i><i class="spd${h.spdZero ? " zero" : ""}" style="height:${h.spd}px"></i></span>
        <span class="lab" aria-hidden="true">${escH(t.label)}</span></${tag}>`;
    }).join("")}</div>`;
  }
  function ringSegments(list, o = {}) {
    const R = o.R || 150, sw = o.stroke || 9, r = R - sw / 2, C = 2 * Math.PI * r, gap = (2 / 360) * C, keep = o.keep || 6;
    const sorted = [...list].filter((b) => b.cents > 0).sort((a, b) => b.cents - a.cents);
    const top = sorted.slice(0, keep).map((b) => ({ ...b }));
    const rest = sorted.slice(keep);
    if (rest.length) top.push({ id: "other", label: "Other", cents: rest.reduce((a, b) => a + b.cents, 0), color: "var(--other)", other: true, n: rest.length });
    const total = top.reduce((a, b) => a + b.cents, 0);
    let off = 0;
    const segs = top.map((b) => {
      const len = total ? (b.cents / total) * C : 0, draw = Math.max(0, len - gap);
      const seg = { ...b, share: total ? b.cents / total : 0, dash: r2(draw), offset: r2(-off - gap / 2) };
      off += len;
      return seg;
    });
    return { R, r, sw, C: r2(C), total, segs, folded: rest.map((b) => b.id) };
  }
  function breakdownRing(list, o = {}) {
    const g = ringSegments(list, o);
    const segs = g.total ? g.segs.map((b) => `<circle cx="${g.R}" cy="${g.R}" r="${g.r}" fill="none" stroke="${escH(b.color)}" stroke-width="${g.sw}" stroke-dasharray="${b.dash} ${r2(g.C - b.dash)}" stroke-dashoffset="${b.offset}" transform="rotate(-90 ${g.R} ${g.R})"/>`).join("")
      : `<circle cx="${g.R}" cy="${g.R}" r="${g.r}" fill="none" stroke="var(--fill)" stroke-width="${g.sw}"/>`;
    const spoken = g.segs.map((b) => `${b.label} ${Math.round(b.share * 100)}%`).join(", ");
    return `<div class="sp-ring"><div class="sp-head">${o.caption ? `<div class="cap2">${o.caption}</div>` : ""}${o.hero || ""}${o.sub ? `<div class="sub">${o.sub}</div>` : ""}</div>
      <div class="sp-ring-chart"><svg viewBox="0 0 ${2 * g.R} ${2 * g.R}" role="img" aria-label="${escH(o.label ? o.label + (spoken ? ": " + spoken : "") : spoken)}">${segs}</svg></div></div>`;
  }
  function miniRing(o) {
    const sw = 3, rr = 20 - sw / 2, C = 2 * Math.PI * rr;
    const pct = o.planned_cents > 0 ? Math.min(1, Math.max(0, o.spent_cents / o.planned_cents)) : 0, over = o.planned_cents > 0 && o.spent_cents > o.planned_cents;
    return `<span class="sp-mring" role="img" aria-label="${escH(o.aria || o.label || "")}"><svg viewBox="0 0 40 40" aria-hidden="true"><circle cx="20" cy="20" r="${r2(rr)}" fill="none" stroke="var(--hairline)" stroke-width="${sw}"/>
      <circle cx="20" cy="20" r="${r2(rr)}" fill="none" stroke="${escH(o.color)}" stroke-width="${sw}" stroke-dasharray="${r2(pct * C)} ${r2(C)}" transform="rotate(-90 20 20)" stroke-linecap="round"/></svg>
      <span class="ic" style="--c:${escH(o.color)}">${o.icon || ""}</span>${over ? '<b class="over" aria-hidden="true">!</b>' : ""}</span>`;
  }
  const spending = { tileHeights, periodTiles, ringSegments, breakdownRing, miniRing };

  function dashGeometry(o) {
    const W = 360, H = 80, top = 10, n = Math.max(2, o.n || o.values.length, (o.ref || []).length);
    const all = [...o.values, ...(o.ref || []), ...(o.guide != null ? [o.guide] : [])];
    let lo = o.zero === false ? Math.min(...all) : Math.min(0, ...all), hi = Math.max(...all);
    if (!(hi > lo)) { hi = lo + 1; }
    const x = (i) => r2((i / (n - 1)) * W), y = (v) => r2(H - ((v - lo) / (hi - lo)) * (H - top));
    const line = o.values.map((v, i) => [x(i), y(v)]);
    const ref = (o.ref || []).slice(0, n).map((v, i) => [x(i), y(v)]);
    const end = line.length ? line[line.length - 1] : null;
    return { W, H, line, ref, end, guideY: o.guide != null ? y(o.guide) : null };
  }
  function dashLine(o) {
    const g = dashGeometry(o), pts = (a) => a.map((p) => p.join(",")).join(" ");
    const area = g.ref.length > 1 ? `<path d="M${g.ref[0][0]},${g.H} L${g.ref.map((p) => p.join(",")).join(" L")} L${g.ref[g.ref.length - 1][0]},${g.H} Z" fill="var(--chart-bg)"/>` : "";
    const guide = g.guideY != null ? `<line x1="0" x2="${g.W}" y1="${g.guideY}" y2="${g.guideY}" stroke="var(--ink4)" stroke-width="1" stroke-dasharray="3 4" vector-effect="non-scaling-stroke"/>` : "";
    const line = g.line.length > 1 ? `<polyline points="${pts(g.line)}" fill="none" stroke="var(--chart)" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>` : "";
    const dot = g.end ? `<i class="db-dot" style="left:${r2((100 * g.end[0]) / g.W)}%;top:${r2((100 * g.end[1]) / g.H)}%"></i>` : "";
    const lab = g.guideY != null && o.guideLabel ? `<span class="db-lab" style="top:${r2((100 * g.guideY) / g.H)}%">${escH(o.guideLabel)}</span>` : "";
    return `<div class="db-chart" role="img" aria-label="${escH(o.aria || "")}"><svg viewBox="0 0 ${g.W} ${g.H}" aria-hidden="true">${area}${guide}${line}</svg>${dot}${lab}</div>`;
  }
  const dashboard = { dashGeometry, dashLine };

  return {
    spending,
    dashboard,
    bars(el, opts) { return controller(new Chart("bars", el, opts)); },
    line(el, opts) { return controller(new Chart("line", el, opts)); },
    math,
    stats,
    version: 1,
  };
});
