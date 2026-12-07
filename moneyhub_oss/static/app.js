(() => {
"use strict";
const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"'`]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" }[c]));
const APP_NAME = "plainbook";
const MINUS = "−";
const CATS = { list: [], label: {}, role: {}, path: {}, parent: {}, byId: {}, roles: [] };
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const DAYS_LONG = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const ROLE_COLOR = { income: "var(--c-income)", fixed: "var(--c-rent)", essential: "var(--c-groceries)", debt: "var(--c-debt)", subscription: "var(--c-subscriptions)", discretionary: "var(--c-fun)", fees: "var(--c-fees)", unsorted: "var(--c-other)", transfer: "var(--c-transfer)" };
const BUCKET_COLOR = { bills: "var(--c-rent)", essentials: "var(--c-groceries)", debt: "var(--c-debt)", subscriptions: "var(--c-subscriptions)", discretionary: "var(--c-fun)", fees: "var(--c-fees)", other: "var(--c-other)", income: "var(--c-income)", transfer: "var(--c-transfer)" };

const fmt = {
  money(cents, o = {}) {
    if (cents == null) return "—";
    const neg = cents < 0, v = Math.abs(cents) / 100;
    const showCents = o.cents === true || (o.cents !== false && v < 1000 && !o.round);
    const s = v.toLocaleString("en-US", { minimumFractionDigits: showCents ? 2 : 0, maximumFractionDigits: showCents ? 2 : 0 });
    return (neg ? MINUS : o.plus && cents > 0 ? "+" : "") + "$" + s;
  },
  date(iso, o = {}) {
    if (!iso) return "";
    const d = new Date(iso.slice(0, 10) + "T12:00:00");
    const m = MONTHS[d.getMonth()].slice(0, 3);
    if (o.short) return `${m} ${d.getDate()}`;
    if (o.year) return `${m} ${d.getDate()}, ${d.getFullYear()}`;
    return `${DAYS[d.getDay()]}, ${m} ${d.getDate()}`;
  },
  rel(iso) {
    if (!iso) return "";
    const t = new Date(state.today + "T12:00:00"), d = new Date(iso.slice(0, 10) + "T12:00:00");
    const n = Math.round((d - t) / 86400000);
    if (n === 0) return "today"; if (n === 1) return "tomorrow"; if (n === -1) return "yesterday";
    if (n > 1 && n < 7) return `in ${n} days`; if (n < 0 && n > -7) return `${-n} days ago`;
    return fmt.date(iso, { short: true });
  },
  month(m, o = {}) { return o.short ? `${MONTHS[+m.slice(5, 7) - 1].slice(0, 3)} \u2019${m.slice(2, 4)}` : `${MONTHS[+m.slice(5, 7) - 1]} ${m.slice(0, 4)}`; },
  age(h) {
    if (h == null) return "unknown";
    if (h < 1) return "just now"; if (h < 36) return `${Math.round(h)} h ago`;
    return `${Math.round(h / 24)} days ago`;
  },
  time(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    const today = new Date().toDateString() === d.toDateString();
    const hm = clock(d);
    return today ? `today ${hm}` : `${MONTHS[d.getMonth()].slice(0, 3)} ${d.getDate()}, ${hm}`;
  },
  pct(a, b) { return b ? `${Math.round(100 * (a / b - 1))}%` : "—"; },
};
const P0_COLOR = { groceries: "var(--c-groceries)", dining: "var(--c-dining)", transport: "var(--c-transport)", shopping: "var(--c-shopping)", fun: "var(--c-fun)", health: "var(--c-health)", personal: "var(--c-personal)", rent: "var(--c-rent)", utilities: "var(--c-utilities)", insurance: "var(--c-insurance)", subscriptions: "var(--c-subscriptions)", debt: "var(--c-debt)", income: "var(--c-income)", transfer: "var(--c-transfer)", fees: "var(--c-fees)" };
const CATEGORY_ICON = { groceries: "cart", dining: "fork", transport: "car", shopping: "bag", fun: "ticket", health: "heart", personal: "person", rent: "home", utilities: "bolt", insurance: "shield", subscriptions: "repeat", debt: "card", income: "down", transfer: "swap", fees: "alert" };
const BUCKET_ICON = { bills: "receipt", essentials: "cart", debt: "card", subscriptions: "repeat", discretionary: "bag", fees: "alert", other: "dot", income: "down", transfer: "swap" };
const ancestry = (c) => { const out = []; let cur = c, n = 0; while (cur && n++ < 8) { out.push(cur); cur = CATS.parent[cur]; } return out; };
const catColor = (c) => { for (const a of ancestry(c)) if (P0_COLOR[a]) return P0_COLOR[a]; const b = bucketOf(c); return BUCKET_COLOR[b] || ROLE_COLOR[CATS.role[c]] || "var(--c-other)"; };
const catIcon = (c) => { for (const a of ancestry(c)) if (CATEGORY_ICON[a]) return CATEGORY_ICON[a]; return BUCKET_ICON[bucketOf(c)] || "tag"; };
const bucketOf = (c) => { let cur = c, n = 0; while (CATS.parent[cur] && n++ < 6) cur = CATS.parent[cur]; return cur; };
const ICONS = {
  cash: '<rect x="2.5" y="6" width="19" height="12" rx="2.5"/><circle cx="12" cy="12" r="2.6"/><path d="M6 9.5v5M18 9.5v5"/>',
  card: '<rect x="2.5" y="5.5" width="19" height="13" rx="2.5"/><path d="M2.5 10h19M6.5 15h4"/>',
  chart: '<path d="M4 4.5V19.5h16"/><path d="m7.5 14.5 3.5-3.5 3 3 5-5.5"/>',
  bank: '<path d="M3 9.5 12 4l9 5.5M5.5 10.5v6.5M9.8 10.5v6.5M14.2 10.5v6.5M18.5 10.5v6.5M3.5 20h17"/>',
  piggy: '<path d="M5 11.5a6.5 5.5 0 0 1 11.6-3.4L19.5 7v3.4l1.5 1.1v2.6l-2 .6a6.5 5.5 0 0 1-2.5 2.6V19h-2.6v-1.3a7.4 7.4 0 0 1-3.8 0V19H7.5v-1.8A5.4 5.4 0 0 1 5 12.5z"/><path d="M3 10.5c.3 1 1 1.5 2 1.5"/>',
  receipt: '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2z"/><path d="M9 8h6M9 12h6"/>',
  cart: '<path d="M3 4h2.5l2.2 10.5h10.6L20.5 7.5H7"/><circle cx="9.5" cy="19" r="1.4"/><circle cx="17" cy="19" r="1.4"/>',
  fork: '<path d="M7 3v8M4.5 3v5a2.5 2.5 0 0 0 5 0V3M7 11v10"/><path d="M17 21V3c-2.2 1.3-3.5 4-3.5 7v3H17"/>',
  car: '<path d="M4 16.5V12l2-5h12l2 5v4.5"/><path d="M3.5 12h17v4.5h-17zM6.5 19v-2.5M17.5 19v-2.5"/><circle cx="7.5" cy="14.2" r=".6"/><circle cx="16.5" cy="14.2" r=".6"/>',
  bag: '<path d="M5 8h14l-1 12.5H6z"/><path d="M9 10V6.5a3 3 0 0 1 6 0V10"/>',
  ticket: '<path d="M3.5 7.5h17v3a2 2 0 0 0 0 3v3h-17v-3a2 2 0 0 0 0-3z"/><path d="M14 7.5v9" stroke-dasharray="2 2"/>',
  heart: '<path d="M12 20s-7.5-4.6-7.5-10A4.3 4.3 0 0 1 12 7.4 4.3 4.3 0 0 1 19.5 10c0 5.4-7.5 10-7.5 10z"/>',
  person: '<circle cx="12" cy="8" r="3.8"/><path d="M4.5 20.5a7.5 7.5 0 0 1 15 0"/>',
  home: '<path d="M4 11 12 4.5l8 6.5"/><path d="M6 9.5V20h12V9.5M10 20v-5.5h4V20"/>',
  bolt: '<path d="M13 3 5.5 13.5H12L11 21l7.5-10.5H12z"/>',
  shield: '<path d="M12 3 19.5 6v5.5c0 4.5-3.2 8-7.5 9.5-4.3-1.5-7.5-5-7.5-9.5V6z"/><path d="m8.8 12 2.3 2.3 4.2-4.6"/>',
  repeat: '<path d="M17 2.5 20.5 6 17 9.5"/><path d="M3.5 11.5v-2A3.5 3.5 0 0 1 7 6h13.5"/><path d="M7 21.5 3.5 18 7 14.5"/><path d="M20.5 12.5v2A3.5 3.5 0 0 1 17 18H3.5"/>',
  alert: '<path d="M12 4 21 19.5H3z"/><path d="M12 10v4M12 17h.01"/>',
  down: '<path d="M12 4v15M6 13l6 6 6-6"/>',
  swap: '<path d="M7 4 3.5 7.5 7 11"/><path d="M3.5 7.5h14"/><path d="M17 13l3.5 3.5L17 20"/><path d="M20.5 16.5h-14"/>',
  dot: '<circle cx="12" cy="12" r="3.5"/>',
  tag: '<path d="M3.5 12.5V4h8.5l8.5 8.5-8.5 8.5z"/><circle cx="8" cy="8.5" r="1.3"/>',
  edit: '<path d="m16 3 5 5-12 12-6 1 1-6zM14 5l5 5"/>',
  ban: '<circle cx="12" cy="12" r="9"/><path d="m6 6 12 12"/>',
  calendar: '<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  "chev-down": '<path d="m6 9 6 6 6-6"/>',
  equal: '<path d="M5 8h14M5 16h14"/>',
  percent: '<path d="M5 19 19 5"/><circle cx="7" cy="7" r="2.5"/><circle cx="17" cy="17" r="2.5"/>',
  bulb: '<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  arrow: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  trend: '<path d="m4 16 5-5 4 4 7-7"/><path d="M15 8h5v5"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5M12 7.8h.01"/>',
  scissors: '<circle cx="6.5" cy="7" r="2.5"/><circle cx="6.5" cy="17" r="2.5"/><path d="M8.6 8.4 20 17M8.6 15.6 20 7"/>',
  question: '<circle cx="12" cy="12" r="8.5"/><path d="M9.6 9.5a2.5 2.5 0 0 1 4.8.9c0 1.7-2.4 2.1-2.4 3.6M12 17h.01"/>',
  link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  settings: '<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="3"/><circle cx="15" cy="17" r="3"/>',
  "chev-l": '<path d="m15 18-6-6 6-6"/>',
  grip: '<circle cx="9" cy="6" r="1"/><circle cx="15" cy="6" r="1"/><circle cx="9" cy="12" r="1"/><circle cx="15" cy="12" r="1"/><circle cx="9" cy="18" r="1"/><circle cx="15" cy="18" r="1"/>',
  sliders: '<path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/>',
  "more-v": '<circle cx="12" cy="5" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="12" cy="19" r="1"/>',
  "up-c": '<circle cx="12" cy="12" r="10"/><path d="m16 12-4-4-4 4"/><path d="M12 16V8"/>',
  "down-c": '<circle cx="12" cy="12" r="10"/><path d="M12 8v8"/><path d="m8 12 4 4 4-4"/>',
  wallet: '<path d="M19 7V4a1 1 0 0 0-1-1H5a2 2 0 0 0 0 4h15a1 1 0 0 1 1 1v4h-3a2 2 0 0 0 0 4h3a1 1 0 0 0 1-1v-2a1 1 0 0 0-1-1"/><path d="M3 5v14a2 2 0 0 0 2 2h15a1 1 0 0 0 1-1v-4"/>',
  invest: '<path d="M18 20V10M12 20V4M6 20v-6"/>',
};
const icon = (n) => `<svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[n] || ICONS.dot}</svg>`;
const tile = (n, c = "var(--accent)", cls = "") => `<span class="tile ${cls}" style="--c:${c}" aria-hidden="true">${icon(n)}</span>`;
const catTile = (c, cls = "") => tile(catIcon(c), catColor(c), cls);
const ACCOUNT_ICON = (a) => a.type === "credit" ? "card" : a.type === "loan" ? "receipt" : /saving/i.test(a.subtype || "") ? "piggy" : "bank";
const band = (title, o = {}) => o.nav
  ? `<section class="band nav-band${o.flat ? " flat" : ""}${o.cls ? " " + o.cls : ""}"><div class="band-nav"><span class="slot">${o.left || ""}</span><h1 class="band-title">${title}</h1><span class="slot r">${o.right || ""}</span></div>${o.extra || ""}</section>`
  : `<section class="band${o.flat ? " flat" : ""}">${o.back || ""}${o.eyebrow ? `<div class="band-eyebrow">${o.eyebrow}</div>` : ""}${o.info ? `<div class="band-head"><h1 class="band-title">${title}</h1>${o.info}</div>` : `<h1 class="band-title">${title}</h1>`}${o.extra || ""}</section>`;
const trialBanner = (list) => (list || []).map((t) => `<div class="trial" role="alert" data-trial="${t.id}"><div class="eyebrow">${esc(t.eyebrow)}</div>
  <div class="t-title">${esc(t.line)}</div><div class="trial-hint">${esc(t.hint)}</div>
  <div class="acts"><button type="button" class="a1" data-act="trial" data-id="${t.id}" data-ends="${esc(t.trial_ends_on)}" data-action="cancelled">I cancelled it</button><button type="button" class="a2" data-act="trial" data-id="${t.id}" data-action="keep">Keep it</button></div></div>`).join("");
let pinObs = null;
function pinTitle(view) {
  if (pinObs) pinObs.disconnect();
  pinObs = null;
  const top = $(".top"), t = view.querySelector(".band-title"), name = $("#brand .brand-t");
  const set = (on) => { top.classList.toggle("pinned", on); const v = on ? t.textContent : APP_NAME; if (name.textContent !== v) name.textContent = v; };
  if (!t || !("IntersectionObserver" in window)) return set(false);
  set(false);
  pinObs = new IntersectionObserver(([e]) => set(!e.isIntersecting && e.boundingClientRect.bottom <= e.rootBounds.top + 1), { rootMargin: `-${top.offsetHeight}px 0px 0px 0px` });
  pinObs.observe(t);
}
const pill = (c, o = {}) => `<span class="pill" style="--c:${catColor(c)}">${esc(o.path ? CATS.path[c] || c : CATS.label[c] || c)}</span>`;
const tag = (text, cls = "") => `<span class="tag ${cls}">${esc(text)}</span>`;
const estimate = (basis) => `<span class="tag amber" title="${esc(basis || "")}">estimate</span>`;
const basisLine = (text) => text ? `<p class="cap basis">${esc(text)}</p>` : "";
const estMark = (basis) => `<span class="est" title="${esc("estimate" + (basis ? ": " + basis : ""))}" aria-label="estimate">≈</span>`;
const pctOf = (v, max) => max > 0 ? Math.max(0, Math.min(100, (100 * v) / max)) : 0;
function meter(value, max, o = {}) {
  const cls = o.cls != null ? o.cls : "";
  const mark = o.markV != null && max > 0 ? `<b style="left:${pctOf(o.markV, max).toFixed(1)}%"></b>` : "";
  const ticks = (o.ticks || []).filter((t) => t != null && max > 0).map((t) => `<u style="left:${pctOf(t, max).toFixed(1)}%"></u>`).join("");
  return `<div class="meter${o.thin ? " thin" : ""}" role="img" aria-label="${esc(o.label || "")}" data-v="${Math.round(value)}" data-max="${Math.round(max)}"><i class="${cls}" style="width:${pctOf(value, max).toFixed(1)}%${o.color ? `;--c:${o.color}` : ""}"></i>${ticks}${mark}</div>`;
}
function delta(cents, o = {}) {
  if (cents == null) return "";
  const up = cents > 0, cls = cents === 0 ? "" : up === (o.good === "up") ? "good" : "bad";
  const v = fmt.money(Math.abs(cents), o.exact ? {} : { round: true });
  return `<span class="delta ${cls}"${o.title ? ` title="${esc(o.title)}"` : ""} aria-label="${esc((up ? "up " : cents ? "down " : "no change ") + v + (o.title ? " " + o.title : ""))}">${cents === 0 ? "=" : up ? "▲" : "▼"} ${esc(v)}</span>`;
}
const info = (title, lines, label = "How it's figured") => `<button type="button" class="info" data-sheet="info" data-info-title="${esc(title)}" data-info="${esc(JSON.stringify((lines || []).filter(Boolean)))}" aria-label="${esc(label)}">${icon("info")}</button>`;
const kpi = (label, value, o = {}) => `<div class="kpi${o.cls ? " " + o.cls : ""}${o.attrs ? " tap" : ""}"${o.attrs ? " " + o.attrs : ""}${o.k ? ` data-k="${o.k}"` : ""}><div class="k-l"><span>${label}</span>${o.right || ""}</div><div class="k-n${o.ncls ? " " + o.ncls : ""}">${value}</div>${o.el || ""}${o.sub ? `<div class="k-s">${o.sub}</div>` : ""}</div>`;
const lrow = (o) => `<div class="row${o.cls ? " " + o.cls : ""}"${o.attrs ? " " + o.attrs : ""}>${o.lead || ""}<div class="main">${o.eb ? `<div class="eb">${o.eb}</div>` : ""}<div class="t">${o.t}</div>${o.s ? `<div class="s">${o.s}</div>` : ""}${o.extra || ""}</div>${o.amt != null ? `<div class="amt${o.amtCls ? " " + o.amtCls : ""}">${o.amt}</div>` : ""}${o.chev === false ? "" : `<span class="chev" aria-hidden="true">›</span>`}</div>`;
const meta = (...parts) => parts.filter(Boolean).join(" · ");
const kebab = (kind, id, name) => `<button type="button" class="kebab" data-teach-open="${esc(kind)}" data-teach-id="${esc(id)}" aria-label="${esc(name)}: options">${icon("more-v")}</button>`;

const state = { today: new Date().toISOString().slice(0, 10), meta: null, route: { tab: "dashboard", q: {} }, offline: false, loading: null, syncPoll: null };
const store = {
  get(k, d) { try { const v = localStorage.getItem(k); return v ? JSON.parse(v) : d; } catch { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { } },
  del(k) { try { localStorage.removeItem(k); } catch { } },
};
function purgeLocal() {
  try {
    const keys = [];
    for (let i = 0; i < localStorage.length; i++) { const k = localStorage.key(i); if (k && (k.startsWith("mh-last-") || k === "mh-meta" || k === "mh-opened")) keys.push(k); }
    keys.forEach((k) => localStorage.removeItem(k));
  } catch { }
  store.set("mh-signed-in", false);
}
const signedIn = () => store.get("mh-signed-in", false) === true;

async function api(method, path, body) {
  let res;
  try {
    res = await window.mhSessionFetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined, credentials: "same-origin" });
  } catch (e) {
    if (e.name === "SessionRequestError") throw e;
    state.offline = true; renderAsOf(); throw new Error("offline");
  }
  state.offline = false;
  if (res.status === 401) { purgeLocal(); showLogin(); throw new Error("unauthorized"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok && res.status !== 409) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
const get = (p) => api("GET", p);

let toastT, txnOpenT;
function clearToast() {
  clearTimeout(toastT);
  $("#toast").classList.remove("show");
  $("#toast").classList.remove("candidate-toast");
  document.querySelectorAll(".sheet-notice").forEach((el) => el.remove());
}
function toast(msg, o = {}) {
  clearToast();
  const sheet = $("#layer-root .sheet") || $("#sheet-root .sheet");
  let el = $("#toast");
  if (sheet) {
    el = document.createElement("div"); el.className = "sheet-notice"; el.setAttribute("role", "status");
    (sheet.querySelector(".txn-hero") || sheet.querySelector(".sheet-head") || sheet.firstElementChild).after(el);
  }
  el.innerHTML = `<span>${esc(msg)}</span>${o.undo != null ? `<button type="button" class="toast-undo" data-act="${esc(o.undoAct || "undo")}" data-id="${esc(o.undo)}">Undo</button>` : ""}`;
  el.classList.add("show"); el.classList.toggle("has-undo", o.undo != null);
  toastT = setTimeout(() => sheet ? el.remove() : el.classList.remove("show"), o.undo != null ? 7000 : 2200);
}
const formError = (root, message = "") => { const el = $("[data-form-error]", root); el.textContent = message; el.hidden = !message; };
const sessionRequestRefused = (err) => err.name === "SessionRequestError" || err.message === "That action wasn't completed. Reload this page and try again.";
const formErrorField = '<p class="form-error" role="alert" data-form-error hidden></p>';

function sparkline(points, w = 160, h = 34, cls = "") {
  const vals = points.map((p) => p.cents);
  if (vals.length < 2) return "";
  let min = Math.min(...vals), max = Math.max(...vals);
  if (max === min) { max += 1; min -= 1; }
  const x = (i) => (i / (vals.length - 1)) * w;
  const y = (v) => h - 3 - ((v - min) / (max - min)) * (h - 6);
  const d = vals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
  const flat = (max - min) <= 2 ? " flat" : "";
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true"><path class="spark-fill" d="${d}L${w},${h}L0,${h}Z"/><path class="spark${flat} ${cls}" d="${d}"/></svg>`;
}
function ring(pct, text, cls = "") {
  const r = 24, c = 2 * Math.PI * r, p = Math.max(0, Math.min(100, pct || 0));
  return `<svg class="ring" viewBox="0 0 56 56" aria-label="${esc(text)}"><circle class="track" cx="28" cy="28" r="${r}"/><circle class="val ${cls}" cx="28" cy="28" r="${r}" stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${(c * (1 - p / 100)).toFixed(1)}"/><text x="28" y="28">${esc(text)}</text></svg>`;
}
function lineChart(points, o = {}) {
  const w = 320, h = 150, pl = 6, pr = 6, pt = 14, pb = 22;
  const vals = points.map((p) => p.cents);
  if (vals.length < 2) return `<div class="empty">Not enough history yet.</div>`;
  let min = Math.min(...vals, o.zero ? 0 : Infinity), max = Math.max(...vals);
  if (max === min) { max += 100; min -= 100; }
  const x = (i) => pl + (i / (vals.length - 1)) * (w - pl - pr);
  const y = (v) => pt + (1 - (v - min) / (max - min)) * (h - pt - pb);
  const d = vals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
  const labels = [];
  const step = Math.max(1, Math.floor(vals.length / 4));
  for (let i = 0; i < vals.length; i += step) labels.push(`<text class="lbl" x="${x(i).toFixed(1)}" y="${h - 6}" text-anchor="${i === 0 ? "start" : i >= vals.length - step ? "end" : "middle"}">${esc(o.labelFn ? o.labelFn(points[i]) : fmt.date(points[i].date, { short: true }))}</text>`);
  const guides = o.guides ? o.guides.filter((g) => g.v >= min && g.v <= max).map((g) => `<line class="axis" x1="${pl}" x2="${w - pr}" y1="${y(g.v).toFixed(1)}" y2="${y(g.v).toFixed(1)}" stroke-dasharray="3 4"/><text class="lbl" x="${w - pr}" y="${(y(g.v) - 3).toFixed(1)}" text-anchor="end">${esc(g.label)}</text>`).join("") : "";
  const dots = o.dots ? vals.map((v, i) => `<circle class="dot" cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3"/>`).join("") : "";
  return `<svg class="chart" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
    <line class="axis" x1="${pl}" x2="${w - pr}" y1="${y(min).toFixed(1)}" y2="${y(min).toFixed(1)}"/>${guides}
    <path class="spark-fill" d="${d}L${x(vals.length - 1).toFixed(1)},${y(min).toFixed(1)}L${pl},${y(min).toFixed(1)}Z"/><path class="spark" d="${d}"/>${dots}
    <text class="lbl" x="${pl}" y="10">${esc(o.fmt ? o.fmt(max) : fmt.money(max, { round: true }))}</text>${labels.join("")}</svg>`;
}
function barChart(points, o = {}) {
  const w = 320, h = 150, pl = 4, pr = 4, pt = 16, pb = 22;
  if (!points.length) return `<div class="empty">Nothing here yet.</div>`;
  const vals = points.map((p) => p.cents);
  const max = Math.max(...vals, o.typical || 0, 1);
  const n = points.length, gap = 3, bw = Math.max(2, (w - pl - pr - gap * (n - 1)) / n);
  const y = (v) => pt + (1 - Math.max(0, v) / max) * (h - pt - pb);
  const bars = points.map((p, i) => {
    const x = pl + i * (bw + gap), yy = y(p.cents), hh = h - pb - yy;
    const cls = (o.current && p.month === o.current ? " partial" : "") + (o.selected === p.month ? " sel" : "");
    return `<g class="bar-g${cls}" data-month="${esc(p.month)}"><rect class="bar-hit" x="${x.toFixed(1)}" y="${pt}" width="${bw.toFixed(1)}" height="${h - pt - pb}"/><rect class="bar-v" x="${x.toFixed(1)}" y="${yy.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(0, hh).toFixed(1)}" rx="2"/></g>`;
  }).join("");
  const labels = [];
  const step = n > 8 ? Math.ceil(n / 6) : 1;
  for (let i = 0; i < n; i += step) labels.push(`<text class="lbl" x="${(i === 0 ? pl : pl + i * (bw + gap) + bw / 2).toFixed(1)}" y="${h - 6}" text-anchor="${i === 0 ? "start" : "middle"}">${esc(fmt.month(points[i].month, { short: true }))}</text>`);
  const typ = o.typical ? `<line class="typ" x1="${pl}" x2="${w - pr}" y1="${y(o.typical).toFixed(1)}" y2="${y(o.typical).toFixed(1)}"/><text class="lbl" x="${w - pr}" y="${(y(o.typical) - 3).toFixed(1)}" text-anchor="end">typical ${esc(fmt.money(o.typical, { round: true }))}</text>` : "";
  return `<svg class="chart bars" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="Monthly totals">${bars}${typ}<line class="axis" x1="${pl}" x2="${w - pr}" y1="${h - pb}" y2="${h - pb}"/><text class="lbl" x="${pl}" y="10">${esc(fmt.money(max, { round: true }))}</text>${labels.join("")}</svg>`;
}
function chargeChart(charges, o = {}) {
  const pts = charges.filter((c) => !c.pending).map((c) => ({ date: c.date, cents: Math.abs(c.amount_cents) }));
  if (pts.length < 2) return "";
  return lineChart(pts, { zero: true, dots: true, labelFn: (p) => fmt.date(p.date, { short: true }), guides: o.typical ? [{ v: o.typical, label: "typical" }] : [] });
}
function onTimeChart(rows) {
  if (!rows.length) return "";
  const w = 320, h = 90, pl = 6, pr = 6, pt = 10, pb = 20;
  const lim = Math.max(5, ...rows.map((r) => Math.abs(r.days)));
  const x = (i) => pl + (rows.length > 1 ? (i / (rows.length - 1)) * (w - pl - pr) : (w - pl - pr) / 2);
  const y = (d) => pt + (1 - (d + lim) / (2 * lim)) * (h - pt - pb);
  const dots = rows.map((r, i) => `<circle class="dot ${r.status === "late" ? "late" : r.status === "early" ? "early" : ""}" cx="${x(i).toFixed(1)}" cy="${y(r.days).toFixed(1)}" r="3.5"><title>${esc(fmt.date(r.date, { short: true }))}: ${esc(r.status)}${r.days ? ` (${r.days > 0 ? "+" : ""}${r.days} d)` : ""}</title></circle>`).join("");
  const step = Math.max(1, Math.floor(rows.length / 4));
  const labels = rows.map((r, i) => i % step === 0 ? `<text class="lbl" x="${x(i).toFixed(1)}" y="${h - 5}" text-anchor="${i === 0 ? "start" : "middle"}">${esc(fmt.month(r.date.slice(0, 7), { short: true }))}</text>` : "").join("");
  return `<svg class="chart ontime" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-label="On time vs late"><line class="axis" x1="${pl}" x2="${w - pr}" y1="${y(0).toFixed(1)}" y2="${y(0).toFixed(1)}"/><text class="lbl" x="${pl}" y="${(y(0) - 4).toFixed(1)}">due day</text><text class="lbl" x="${w - pr}" y="${pt + 6}" text-anchor="end">late ↑</text>${dots}${labels}</svg>`;
}
function bar(spent, planned, o = {}) {
  const pct = planned > 0 ? Math.min(100, (spent / planned) * 100) : 0;
  const over = planned > 0 && spent > planned;
  const cls = over ? "over" : pct > 90 ? "warn" : "";
  const marker = o.pace != null ? `<b style="left:${(o.pace * 100).toFixed(1)}%"></b>` : "";
  return `<div class="bar${o.thin ? " thin" : ""}"><i class="${cls}" style="width:${pct.toFixed(1)}%"></i>${marker}</div>`;
}

function renderAsOf() {
  const el = $("#asof"); if (!el) return;
  const m = state.meta;
  let cls = "", text = "…";
  const sy = m && m.sync;
  const busy = !!(sy && (sy.state === "requested" || sy.state === "syncing"));
  if (state.offline) { cls = "offline"; text = m ? `offline · as of ${fmt.time(m.as_of)}` : "offline"; }
  else if (!m) { text = "…"; }
  else if (busy) { cls = "busy"; text = sy.state === "syncing" ? "syncing…" : "sync requested"; }
  else if (m.error || m.sync_ok === false || (sy && sy.state === "failed" && !m.as_of)) { cls = "error"; text = `sync problem · ${fmt.age(m.age_hours)}`; }
  else if (m.stale) { cls = "stale"; text = `as of ${asofShort(m.as_of)}`; }
  else { text = `as of ${asofShort(m.as_of)}`; }
  el.className = "asof " + cls; $(".asof-text", el).textContent = text;
  const from = m && m.as_of ? `bank data from ${fmt.time(m.as_of)}` : "no bank data yet";
  const said = cls === "offline" ? `Offline, showing ${from}` : cls === "busy" ? `Bank sync running, showing ${from}`
    : cls === "error" ? `Bank sync problem, showing ${from}` : cls === "stale" ? `Not refreshed today, showing ${from}`
    : m ? `Up to date, ${from}` : "Loading bank data";
  el.setAttribute("aria-label", `${said}. Opens settings`); el.title = el.getAttribute("aria-label");
  const ck = $("#checks-badge");
  if (ck) {
    const ok = m ? m.checks_ok : null;
    ck.className = "hdr-btn check " + (ok === false ? "bad" : ok ? "ok" : "");
    ck.textContent = ok === false ? "!" : "✓";
    ck.setAttribute("aria-label", (ok === false ? "A total doesn't match your bank" : ok ? "Totals match your bank" : "Totals not checked against your bank yet")
      + ". Opens the numbers check");
    ck.title = ck.getAttribute("aria-label");
  }
  const rb = $("#resync-btn");
  if (rb) { rb.classList.toggle("busy", busy); rb.disabled = busy; }
}
function asofShort(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const day = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  return day === state.today ? clock(d) : fmt.date(day, { short: true });
}
// The browser puts a narrow no-break space before AM/PM; the typeface has none, so it would fall back to another font.
function clock(d) { return d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" }).replace(/[\u202f\u00a0]/g, " "); }
async function refreshMeta() {
  try { const m = await get("/api/meta"); setMeta(m); renderAsOf(); return m; } catch { return null; }
}
function setMeta(m) {
  state.meta = m; state.today = m.today; CATS.list = m.categories; CATS.roles = m.roles || [];
  CATS.label = {}; CATS.role = {}; CATS.path = {}; CATS.parent = {}; CATS.byId = {};
  for (const c of m.categories) { CATS.label[c.id] = c.label; CATS.role[c.id] = c.role; CATS.path[c.id] = c.path; CATS.parent[c.id] = c.parent_id; CATS.byId[c.id] = c; }
  CATIX.ix = null;
  if (signedIn()) store.set("mh-meta", m);
}
function watchSync() {
  clearTimeout(state.syncPoll);
  const sy = state.meta && state.meta.sync;
  if (!sy || !(sy.state === "requested" || sy.state === "syncing")) return;
  state.syncPoll = setTimeout(async () => {
    const m = await refreshMeta();
    if (m && m.sync && (m.sync.state === "done" || m.sync.state === "failed")) { toast(m.sync.state === "done" ? "Synced" : "Sync failed"); route(); }
    else watchSync();
  }, 3000);
}
async function resync() {
  const r = await api("POST", "/api/sync");
  if (r.accepted) { toast("Sync requested"); await refreshMeta(); watchSync(); }
  else if (r.reason === "cooldown") toast(`Synced recently; try again after ${fmt.time(r.cooldown_until)}`);
  else toast("A sync is already running");
}

const CHART_SLOTS = new Map();
let chartSeq = 0, mountedCharts = [];
function chartSlot(kind, opts, fallback = "", cls = "") {
  const id = "c" + (++chartSeq);
  CHART_SLOTS.set(id, { kind, opts });
  return `<div class="mhc-slot ${cls}" data-chart="${id}">${fallback}</div>`;
}
function mountCharts(root) {
  mountedCharts.forEach((c) => { try { c.destroy(); } catch { } });
  mountedCharts = [];
  if (!window.MHChart) { CHART_SLOTS.clear(); return; }
  root.querySelectorAll("[data-chart]").forEach((el) => {
    const s = CHART_SLOTS.get(el.dataset.chart);
    if (!s || !window.MHChart[s.kind]) return;
    el.innerHTML = "";
    try { mountedCharts.push(window.MHChart[s.kind](el, s.opts)); } catch (e) { el.textContent = "Chart unavailable"; }
  });
  CHART_SLOTS.clear();
}
const money0 = (c) => fmt.money(c, { round: true });
const roundedMoney = (c, o = {}) => `${c % 100 ? "≈" : ""}${fmt.money(c, { round: true, ...o })}`;
const exclusionNote = (nw, reviewLink = true) => {
  const rows = nw.exclusions || [], n = rows.length;
  if (!n) return '<p class="cap" data-nw-completeness>All accounts included</p>';
  const untyped = rows.filter(a => a.reasons.includes("unclassified")).length;
  const missing = rows.filter(a => a.reasons.includes("balance_unavailable")).length;
  return `<p class="cap" data-nw-completeness>Current total incomplete · ${n} account${n === 1 ? "" : "s"} not counted: ${[untyped ? `${untyped} unclassified` : "", missing ? `${missing} balance unavailable` : ""].filter(Boolean).join("; ")}.${reviewLink ? ' <a class="link" href="#/more">Review accounts</a>.' : ""}</p>`;
};
function monthBars(points, o = {}) {
  if (!points.length) return `<div class="empty">Nothing here yet.</div>`;
  const opts = {
    points: points.map((p) => ({ key: p.month, label: fmt.month(p.month, { short: true }), value: Math.max(0, p.cents), partial: !!(o.current && p.month === o.current) })),
    typical: o.typical || null, selected: o.selected || null, format: money0, height: o.height || 200,
    ariaLabel: o.label || "Monthly totals; hold and slide to read each month",
    onSelect: o.onSelect || ((key) => { const q = { ...state.route.q, month: key }; nav(state.route.tab, q); }),
  };
  return chartSlot("bars", opts, barChart(points, o));
}
function dateLine(points, o = {}) {
  if (points.length < 2) return `<div class="empty">Not enough history yet.</div>`;
  const opts = {
    points: points.map((p) => ({ key: p.date, label: fmt.date(p.date, { short: true }), value: p.cents })),
    guides: o.guides || [], dots: !!o.dots, zero: !!o.zero, format: o.format || ((c) => fmt.money(c)), formatAxis: o.formatAxis || money0,
    height: o.height || 190, axisLeft: !!o.axisLeft, compact: !!o.compact, endpoint: !!o.endpoint, ariaLabel: o.label || "History; hold and slide to read each point", onSelect: o.onSelect,
  };
  return chartSlot("line", opts, lineChart(points, { zero: o.zero, dots: o.dots, guides: (o.guides || []).map((g) => ({ v: g.value, label: g.label })), fmt: o.formatAxis }));
}

async function feedback(body, returnTxn) {
  const r = await api("POST", "/api/feedback", body);
  closeSheet(); accountsCache = null; folderDirty();
  if (r.error && r.id == null) { toast(r.error); await route(); return r; }
  await route();
  if (returnTxn) { clearTimeout(txnOpenT); await teach("txn", returnTxn); }
  toast(r.summary || "Saved", { undo: r.id });
  return r;
}
async function undoFeedback(id) {
  const txn = $("#sheet-root .txn-detail") && state.teachTxn ? state.teachTxn.split_of || state.teachTxn.id : null;
  const r = await api("POST", `/api/feedback/${encodeURIComponent(id)}/undo`);
  accountsCache = null; folderDirty(); await route();
  if (txn) { clearTimeout(txnOpenT); await teach("txn", txn); }
  toast(r.error || r.summary || "Undone");
}
const teachAttrs = (kind, id) => `data-teach="${esc(kind)}" data-teach-id="${esc(id)}"`;
const teachChip = (kind, id, o = {}) => `<div class="teach-row">${o.confirm ? `<button class="tchip ok" data-act="fb" data-target="${esc(o.confirmTarget || kind)}" data-id="${esc(o.confirmId || id)}" data-action="confirm">✓ ${esc(o.confirm)}</button>` : ""}<button class="tchip" data-teach-open="${esc(kind)}" data-teach-id="${esc(id)}" aria-label="Fix: teach it what this is">Fix</button></div>`;

function parseHash() {
  const h = location.hash.replace(/^#\/?/, "");
  const [tab, qs] = h.split("?");
  const q = {}; new URLSearchParams(qs || "").forEach((v, k) => (q[k] = v));
  return { tab: tab || "dashboard", q };
}
function nav(tab, q = {}) {
  const qs = new URLSearchParams(q).toString();
  location.hash = `#/${tab}${qs ? "?" + qs : ""}`;
}
const TAB_OF = { dashboard: "dashboard", transactions: "transactions", spending: "spending", plan: "spending", recurring: "recurring", more: "more", checks: "dashboard", connections: "more", merchant: "transactions", category: "spending", account: "more", categories: "spending", receipts: "dashboard", receipt: "dashboard", folder: "spending" };
const OLD_TABS = { home: "dashboard", activity: "transactions", spend: "spending", bills: "recurring", accounts: "more" };
async function route() {
  clearTimeout(txnOpenT);
  state.route = parseHash();
  if (OLD_TABS[state.route.tab]) {
    const qs = location.hash.split("?")[1];
    history.replaceState(history.state, "", `#/${OLD_TABS[state.route.tab]}${qs ? "?" + qs : ""}`);
    state.route = parseHash();
  }
  if (state.route.tab !== "transactions") clearTimeout(searchT);
  const views = { dashboard: home, transactions: activity, spending: spend, plan: (q) => spend({ ...q, view: "plan" }), recurring: bills, more: accounts, checks, merchant, category, folder, account: accountPage, categories, connections,
    ...(receiptsOn() ? { receipts: receiptsView, receipt: receiptPage } : {}) };
  if (state.route.tab !== "connections") clearTimeout(connPoll);
  let fn = views[state.route.tab] || home;
  if (state.route.tab.startsWith("views/")) {
    const id = state.route.tab.slice("views/".length);
    fn = (q) => viewsPage({ ...q, id });
  }
  document.body.classList.toggle("wnav-page", state.route.tab === "category");
  document.body.classList.toggle("nw-page", state.route.tab === "more");
  const activeTab = state.route.tab.startsWith("views/") ? "more" : (TAB_OF[state.route.tab] || "dashboard");
  document.querySelectorAll(".tabs a").forEach((a) => a.classList.toggle("active", a.dataset.tab === activeTab));
  const view = $("#view");
  const token = (state.loading = Symbol());
  try {
    const html = await fn(state.route.q);
    if (state.loading !== token) return;
    const same = state.lastRendered === location.hash;
    const page = state.route.tab + "|" + (state.route.q.id || state.route.q.key || "");
    const quiet = same || state.lastPage === page;
    const y = window.scrollY;
    const keep = same ? [...view.querySelectorAll("details[open] > summary")].map((x) => x.textContent.trim()) : [];
    view.classList.toggle("quiet", quiet);
    view.innerHTML = html;
    if (keep.length) view.querySelectorAll("details > summary").forEach((x) => { if (keep.includes(x.textContent.trim())) x.parentElement.open = true; });
    mountCharts(view);
    pinTitle(view);
    const selTile = view.querySelector(".sp-tiles button.sp-tile.on");
    if (selTile) { const row = selTile.parentElement; row.scrollLeft = Math.max(0, selTile.offsetLeft - row.offsetLeft + selTile.offsetWidth + 20 - row.clientWidth); }
    view.querySelectorAll(".sp-tiles").forEach((row) => {
      const fade = () => { row.classList.toggle("fade-l", row.scrollLeft > 1); row.classList.toggle("fade-r", row.scrollLeft + row.clientWidth < row.scrollWidth - 1); };
      fade(); row.addEventListener("scroll", fade, { passive: true });
    });
    window.scrollTo(0, quiet ? y : 0);
    state.lastRendered = location.hash;
    state.lastPage = page;
    view.dispatchEvent(new CustomEvent("rendered"));
    if (!same && state.route.tab === "connections") {
      const account = view.querySelector(".connection-review");
      if (account) { account.scrollIntoView({ block: "center" }); account.focus({ preventScroll: true }); }
    }
  } catch (e) {
    if (e.message === "unauthorized") return;
    if (state.loading !== token) return;
    const last = signedIn() ? store.get("mh-last-" + (state.route.tab === "folder" ? "folder-" + (state.route.q.id || "") : state.route.tab)) : null;
    if (e.message === "offline" && last) {
      view.innerHTML = `<div class="banner">Offline. Showing data saved ${fmt.time(last.at)}.</div>` + last.html;
    } else {
      document.body.classList.remove("nw-page");  // the error has no band, so don't paint More's dark band behind it
      view.innerHTML = `<div class="empty">${esc(e.message === "offline" ? "You're offline and nothing is saved yet." : "Something went wrong: " + e.message)}<br><button class="btn" data-act="reload">Try again</button></div>`;
    }
  }
}
function remember(tab, html) { if (signedIn()) store.set("mh-last-" + tab, { at: new Date().toISOString(), html }); }
const back = (href, label) => `<a class="back" href="${esc(href)}">‹ ${esc(label)}</a>`;

let AUTH = { auth: "pin", min_length: 4 };
async function loadAuth() {
  try { const r = await fetch("/api/login", { credentials: "same-origin" }); if (r.ok) AUTH = await r.json(); } catch { }
  return AUTH;
}
function loginForm() {
  const pw = AUTH.auth === "password";
  return `<form class="login" id="login" autocomplete="off">
    <div class="mark" aria-hidden="true"></div>
    <div class="title">${APP_NAME}</div><p class="sub">${pw ? "Enter your password" : "Enter your PIN"}</p>
    <div class="field"><input id="pin" type="password" ${pw ? "" : 'inputmode="numeric" '}autocomplete="current-password" aria-label="${pw ? "Password" : "PIN"}" autofocus></div>
    <button class="btn primary block" type="submit">Sign in</button><p class="cap" id="login-err"></p></form>`;
}
function showLogin() {
  const mode0 = AUTH.auth;
  const render = () => {
    $("#view").innerHTML = loginForm();
    const field = $("#pin"); if (field) field.focus();
    $("#login").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("POST", "/api/login", AUTH.auth === "password" ? { password: $("#pin").value } : { pin: $("#pin").value });
        store.set("mh-signed-in", true);
        $("#tabs").style.display = ""; await boot();
      } catch (err) { $("#login-err").textContent = err.message === "unauthorized" ? (AUTH.auth === "password" ? "Wrong password" : "Wrong PIN") : err.message; }
    });
  };
  $("#tabs").style.display = "none"; $("#app").classList.add("signed-out");
  render();
  loadAuth().then((m) => { if (m.auth !== mode0 && m.auth !== "off" && !(($("#pin") || {}).value)) render(); });
}

const moreRow = (title, sub, attrs, right = "", ic = null) => `<div class="row more-row" ${attrs}>${ic ? tile(ic[0], ic[1]) : ""}<div class="main"><div class="t">${title}</div>${sub ? `<div class="s">${sub}</div>` : ""}</div>${right}<span class="chev" aria-hidden="true">›</span></div>`;
const actionCard = (attrs, eyebrow, title, ic = "arrow", sub = "") => `<div class="card action${attrs ? " tap" : ""}" ${attrs}><div class="ico" aria-hidden="true">${icon(ic)}</div><div><div class="eyebrow">${esc(eyebrow)}</div><div class="t">${title}</div>${sub ? `<div class="s">${sub}</div>` : ""}</div></div>`;
const pricedAmount = (cents) => cents == null ? "Amount unavailable" : fmt.money(cents, { cents: true });
const knownTotal = (cents, unknown = 0) => `${fmt.money(cents, { cents: true })}${unknown ? ` known · ${unknown} unavailable` : ""}`;
const scheduledTotal = (rows) => {
  const unknown = rows.filter(r => r.amount_cents == null).length;
  const total = fmt.money(rows.reduce((sum, r) => sum + (r.amount_cents ?? 0), 0), { cents: true });
  return unknown ? `${total} known · ${unknown} amount${unknown === 1 ? "" : "s"} unavailable` : total;
};
function safeSplit(s) {
  if (s.complete === false) {
    const bills = s.unknown_bills_count || 0, balances = (s.excluded_account_ids || []).length;
    const causes = [bills ? `${bills} bill${bills === 1 ? " has" : "s have"} no amount` : "", balances ? `${balances} checking account${balances === 1 ? " has" : "s have"} no balance` : ""].filter(Boolean);
    const actions = [bills ? '<a class="link" href="#/recurring?view=list">Add amounts</a>' : "", balances ? '<a class="link" href="#/more">Review accounts</a>' : ""].filter(Boolean);
    return `<p class="cap">${esc(causes.join(" · ") || "A balance or carried amount is unavailable")} · ${esc(fmt.money(s.bills_cents, { cents: true }))} known bills</p>${actions.length ? `<p class="cap">${actions.join(" · ")}</p>` : ""}`;
  }
  const bills = Math.max(0, s.bills_cents), free = Math.max(0, s.safe_cents), short = Math.max(0, -s.safe_cents);
  const covered = bills - short;
  const est = Math.min(covered, (s.bills || []).filter((b) => b.estimate).reduce((a, b) => a + Math.max(0, b.amount_cents), 0));
  const seg = (cls, v) => v > 0 ? `<i class="${cls}" style="flex:${v} 1 0"></i>` : "";
  const until = fmt.date(s.until, { short: true });
  const label = `${fmt.money(bills)} of bills before ${s.payday_known ? "payday" : until}, ${short ? fmt.money(short) + " more than the cash on checking" : fmt.money(free) + " free"}`;
  const payday = s.payday_known
    ? `<button type="button" class="end" data-sheet="paydays" aria-label="Payday ${esc(until)}">${icon("down")}<span>Payday ${s.payday_source === "deposits" ? "" : estMark("from your calendar")}<b>${esc(until)}</b></span></button>`
    : `<span class="end plain">until <b>${esc(until)}</b></span>`;
  const cell = (k, top, v, attrs = "", cls = "") => `<${attrs ? "button type=\"button\"" : "div"} class="eq-cell${cls}" data-k="${k}" ${attrs}><span class="eq-top">${top}</span><b>${v}</b></${attrs ? "button" : "div"}>`;
  const math = `<div class="safe-eq" data-legend="safe">
    ${cell("available", "Available", esc(roundedMoney(s.available_cents)))}<span class="eq-op" aria-hidden="true">${MINUS}</span>
    ${cell("bills", `<span data-n="bills_count">${s.bills_count}</span> bill${s.bills_count === 1 ? "" : "s"}`, `<span data-n="bills_cents">${esc(roundedMoney(bills))}</span>`, `data-sheet="how-safe" aria-label="${esc(`${s.bills_count} bills before ${until}: ${fmt.money(bills, { cents: true })}. Show them`)}"`, " tap")}<span class="eq-op" aria-hidden="true">=</span>
    ${cell("safe", "Safe", esc(roundedMoney(s.safe_cents)), "", s.safe_cents < 0 ? " neg" : "")}</div>`;
  return `${math}<div class="split" role="img" aria-label="${esc(label)}">${seg("bills", covered - est)}${seg("bills-est", est)}${seg("short", short)}${seg("free", free)}</div>
    <div class="legend"><span style="--c:var(--amber)">Bills</span>${est ? `<span class="hatch" style="--c:var(--amber)">Estimated</span>` : ""}${short ? `<span style="--c:var(--rose)">Short</span>` : `<span style="--c:var(--pos)">Free</span>`}${payday}</div>`;
}
function balanceTile(b, m) {
  if (!b || !b.accounts.length) return "";
  const n = b.accounts.length, when = m && m.as_of ? `as of ${fmt.time(m.as_of)}` : "";
  const href = n === 1 ? `#/account?id=${encodeURIComponent(b.accounts[0].account_id)}` : "#/more";
  const pend = roundedMoney(b.pending_cents, { plus: true });
  return `<a class="card bal-tile" href="${href}" data-k="balance" aria-label="${esc(`Checking: ${roundedMoney(b.available_cents)} available, ${roundedMoney(b.posted_cents)} posted, ${b.pending_count} pending ${pend}`)}">
    <div class="bal-head"><span class="db-label">Checking</span><span class="bal-meta">${esc([n > 1 ? `${n} accounts` : (b.accounts[0].mask ? `·· ${b.accounts[0].mask}` : ""), when].filter(Boolean).join(" · "))}</span><span class="chev" aria-hidden="true">›</span></div>
    <div class="bal-row"><div class="bal-cell main" data-k="available"><span class="eq-top">Available</span><b>${esc(roundedMoney(b.available_cents))}</b></div>
    <div class="bal-cell" data-k="posted"><span class="eq-top">Posted</span><b>${esc(roundedMoney(b.posted_cents))}</b></div>
    <div class="bal-cell" data-k="pending"><span class="eq-top">Pending${b.pending_count ? ` <span class="bal-n">${b.pending_count}</span>` : ""}</span><b>${esc(pend)}</b></div></div></a>`;
}
function soonBill(s) {
  const t = new Date(state.today + "T12:00:00");
  return (s.bills || []).find((b) => { const n = Math.round((new Date(b.date + "T12:00:00") - t) / 86400000); return n >= 0 && n <= 2; });
}
const dbDelta = (d, what) => `<div class="db-delta" data-k="delta">${icon(d >= 0 ? "up-c" : "down-c")}<span>${esc(money0(Math.abs(d)))} ${d >= 0 ? "above" : "below"}<br>${esc(what)}</span></div>`;
const dbCard = (o) => `<section class="card db-card" data-card="${o.k}" aria-label="${esc(o.aria)}">
  <div class="db-top"${o.tap ? ` ${o.tap}` : ""}><div><div class="db-label">${o.label}</div><div class="hero db-hero${o.neg ? " neg" : ""}" data-k="${o.k}">${o.hero}</div>${o.sub ? `<div class="db-sub">${o.sub}</div>` : ""}</div>${o.chip || ""}</div>
  ${o.body}
  ${spRow({ href: o.href, ic: o.ic, t: o.row, cls: "db-go" })}</section>`;
const ACCT_ROWS = [
  ["checking", "Checking", "bank", (a) => a.type === "depository" && a.subtype === "checking"],
  ["cards", "Card balance", "card", (a) => a.type === "credit"],
  ["savings", "Savings", "piggy", (a) => a.type === "depository" && a.subtype !== "checking"],
  ["investments", "Investments", "invest", (a) => a.type === "investment"],
  ["loans", "Loans", "receipt", (a) => a.type === "loan"],
];
function acctGroups(accts) {
  const rows = ACCT_ROWS.map(([k, label, ic, f]) => ({ k, label, ic, list: accts.filter(f) }));
  const other = accts.filter((a) => !ACCT_ROWS.some(([, , , f]) => f(a)));
  if (other.length) rows.push({ k: "other", label: "Other", ic: "bank", list: other });
  for (const r of rows) {
    r.cents = r.list.reduce((t, a) => t + (a.current_cents ?? 0), 0);
    r.incomplete = r.list.some(a => a.current_cents == null);
  }
  return Object.fromEntries(rows.map((r) => [r.k, r]));
}
const acctOpen = (r) => r.list.length ? `<details class="db-acct" data-k="${r.k}"><summary class="row sp-row" aria-label="${esc(`${r.label} ${money0(r.cents)}: ${r.list.length} account${r.list.length > 1 ? "s" : ""}`)}">${tile(r.ic)}<div class="main"><div class="t">${r.label}</div>${r.incomplete ? '<div class="s">Incomplete · known subtotal</div>' : ""}${r.k === "other" ? '<div class="s">Not counted in net worth</div>' : ""}</div><div class="amt">${esc(money0(r.cents))}</div><span class="chev" aria-hidden="true">⌄</span></summary>
  <div class="db-acct-list">${[...r.list].sort((a, b) => (b.current_cents || 0) - (a.current_cents || 0)).map((a) => spRow({ href: `#/account?id=${encodeURIComponent(a.account_id)}`, lead: tile(ACCOUNT_ICON(a), acctColor(a)), t: esc(a.name),
    s: a.current_cents == null ? "Balance unavailable" : meta(a.mask ? `·· ${esc(a.mask)}` : "", a.type === "credit" ? "owed" : ""), amt: a.current_cents == null ? "—" : esc(money0(a.current_cents)), cls: "sub" })).join("")}</div></details>` : "";
function syncLine(m) {
  const sy = m.sync || {}, busy = sy.state === "syncing" || sy.state === "requested";
  const when = busy ? "Syncing now" : m.age_hours == null ? "Not synced yet" : fmt.age(m.age_hours).replace(" h ago", m.age_hours < 1.5 ? " hour ago" : " hours ago");
  return `<div class="db-sync" data-k="sync">${icon("repeat")}<span>${esc(when)}</span>${busy ? "" : `<span aria-hidden="true">|</span><button type="button" class="link" data-act="resync"${sy.cooldown ? ' aria-disabled="true"' : ""}>Sync now</button>`}</div>`;
}
function upStrip(rec) {
  const today = state.today, days = (iso) => Math.round((new Date(iso + "T12:00:00") - new Date(today + "T12:00:00")) / 86400000);
  const ups = (rec.upcoming || []).filter((u) => u.date >= today || u.late).sort((x, y) => x.date.localeCompare(y.date));
  const wk = ups.filter((u) => !u.late && days(u.date) <= 7);
  const sum = sumLine(`${esc(scheduledTotal(wk))} next 7 days`) + `<span aria-hidden="true">·</span><a href="#/recurring">See all</a>`;
  if (!ups.length) return `${eyebrowRow("Upcoming", `<a href="#/recurring">See all</a>`)}<section class="card"><div class="empty">No bills or subscriptions found yet</div></section>`;
  const when = (u) => u.late ? "late" : days(u.date) === 0 ? "today" : days(u.date) === 1 ? "tomorrow" : `in ${days(u.date)} days`;
  const teach = (u) => u.series_key ? teachAttrs("series", u.series_key) : teachAttrs("bill", u.bill_id);
  return `${eyebrowRow("Upcoming", `<span class="db-sum${wk.some(u => u.amount_cents == null) ? " incomplete" : ""}">${sum}</span>`)}
  <div class="db-tiles">${ups.slice(0, 6).map((u) => {
    const inner = `<span class="db-tn">${esc(u.merchant)}</span><span class="db-ta${u.amount_cents == null ? " unavailable" : ""}">${u.amount_cents != null && (u.variable || u.estimate) ? estMark(u.basis || "amount varies") : ""}${cue(u, esc(u.amount_cents == null ? "Unavailable" : pricedAmount(u.amount_cents)))}</span>
    <span class="db-tw${u.late ? " warn" : ""}">${esc(when(u))}</span>`;
    return u.key ? `<button type="button" class="db-tile" ${editAttrs({ ...u, label: u.merchant })} ${teach(u)} aria-label="${esc(`${u.merchant}: ${pricedAmount(u.amount_cents)}, ${when(u)}. Edit`)}">${inner}</button>`
      : `<a class="db-tile" href="#/recurring" ${teach(u)}>${inner}</a>`;
  }).join("")}</div>`;
}
const dbTxn = (t) => spRow({ attrs: `data-sheet="txn" data-id="${esc(t.id)}" ${teachAttrs("txn", t.id)}`, lead: rowLead(t), t: esc(t.merchant || "—"),
  s: `${esc(MONTHS[+t.date.slice(5, 7) - 1])} ${+t.date.slice(8, 10)}${t.pending ? " | Pending" : ""}`,
  amt: txAmt(t), end: false });
async function home(q = {}) {
  const since = store.get("mh-opened");
  const rl = receiptsOn() ? get("/api/receipts").catch(() => null) : null;
  const [d, accts, rec, tx, plan] = await Promise.all([get("/api/home" + (since ? "?since=" + encodeURIComponent(since) : "")), getAccounts(),
    get("/api/recurring"), get("/api/transactions?limit=5"), get("/api/planner").catch((e) => { if (e.message === "unauthorized") throw e; return null; })]);
  if (plan) PLAN.data = plan;
  setMeta(d.meta); renderAsOf(); watchSync();
  const s = d.safe, nw = d.net_worth, m = d.month, ch = d.changed, dl = d.daily;
  const pl = m.has_plan ? await get("/api/plan?month=" + m.month).catch(() => null) : null;
  const C = window.MHChart && window.MHChart.dashboard;
  const t = new Date(state.today + "T12:00:00");
  const spent = dl.this.length ? dl.this[dl.this.length - 1] : 0;
  const lastSame = dl.last.length ? dl.last[Math.min(dl.this.length, dl.last.length) - 1] : null, lastTotal = dl.last.length ? dl.last[dl.last.length - 1] : null;
  const spendCard = dbCard({ k: "spend", aria: "Current spend this month", label: "Current spend this month", hero: esc(money0(spent)),
    chip: lastSame != null ? dbDelta(spent - lastSame, "last month") : "",
    body: C ? C.dashLine({ values: dl.this, n: dl.days, ref: dl.last, guide: lastTotal, guideLabel: lastTotal != null ? "LAST MONTH" : "",
      aria: `Spent ${fmt.money(spent, { round: true })} by day ${dl.this.length}${lastSame != null ? `; ${fmt.money(lastSame, { round: true })} by the same day last month, ${fmt.money(lastTotal, { round: true })} in all` : ""}` }) : "",
    href: "#/spending?period=month", ic: "cash", row: "View spending" });
  const nwh = d.net_worth_history.filter(p => p.partial).slice(-31), nwAgo = nwh.length > 1 ? nwh[0].cents : null;
  const nwInfo = `<button type="button" class="info" data-sheet="net-worth" aria-label="How net worth is computed">${icon("info")}</button>`;
  const nwCard = dbCard({ k: "net-worth", aria: "Net worth", label: `<span>Net worth</span>${nwInfo}`, hero: esc(money0(nw.total_cents)),
    chip: nwh.some(p => p.partial) ? '<span class="db-sub nw-partial">Reconstructed partial history · cash and cards only</span>' : nwAgo != null ? dbDelta(nw.total_cents - nwAgo, "30 days ago") : "",
    body: (C && nwh.length > 1 ? C.dashLine({ values: nwh.map((p) => p.cents), ref: nwh.map((p) => p.cents), zero: false,
      aria: "Reconstructed cash and card history only; excludes investments, loans and manual items" }) : "") + exclusionNote(nw),
    href: "#/more", ic: "chart", row: "View accounts" });
  const safeCard = dbCard({ k: "safe", aria: "This paycheck: safe to spend", label: `<span>This paycheck</span><button type="button" class="info" data-sheet="how-safe" aria-label="How it's figured">${icon("info")}</button>`,
    tap: 'data-href="#/recurring?view=paychecks"', hero: s.complete === false ? "Unavailable" : esc(roundedMoney(s.safe_cents)), neg: s.complete !== false && s.safe_cents < 0, sub: `safe to spend until ${esc(fmt.date(s.until, { short: true }))}`,
    chip: shortChip(plan), body: `<div class="db-safe${s.complete === false ? " incomplete" : ""}">${safeSplit(s)}</div>`, href: "#/recurring?view=paychecks", ic: "calendar", row: "Paychecks" });
  const cards = [safeCard, spendCard, nwCard];
  const carousel = `<div class="db-carousel" role="region" aria-roledescription="carousel" aria-label="Summary: safe to spend, spend, net worth" tabindex="0">${cards.join("")}</div>
    <div class="db-dots" aria-hidden="true">${cards.map((_, i) => `<i${i ? "" : ' class="on"'}></i>`).join("")}</div>`;
  const checks = d.checks_count;
  let action = "";
  if (d.action) {
    const a = d.action, link = `data-href="${esc(a.link)}"`;
    if (a.kind === "checks") action = actionCard(link, "Check these", `${checks} to confirm`, "check");
    else if (a.kind === "subs") action = actionCard(link, "Your subscriptions", `${a.count} to confirm`, "check", "one reply: ✓ or ✗ each");
    else if (a.kind === "bill") {
      const b = soonBill(s), after = (a.text.match(/cash after it is (\S+?);?$/) || a.text.match(/cash after it is ([^ ]+)/) || [])[1];
      const est = /\(estimate\)\s*$/.test(a.text) || !!(b && b.estimate);
      action = b ? actionCard(link, fmt.rel(b.date), `${esc(b.merchant)} ${b.estimate ? estMark(b.basis) : ""}${esc(pricedAmount(b.amount_cents))}`, "calendar", after ? `cash after <b>${est ? estMark(s.basis) : ""}${esc(after.replace(/[.,;]$/, ""))}</b>` : "")
        : actionCard(link, "Bill soon", esc(a.text), "calendar");
    } else action = actionCard(link, "One thing to do", esc(a.text), "arrow");
  } else if (checks) action = actionCard('data-href="#/checks"', "Check these", `${checks} to confirm`, "check");
  const g = acctGroups(accts);
  const netCash = g.checking.cents - g.cards.cents;
  const netCashIncomplete = g.checking.incomplete || g.cards.incomplete || !!g.other?.list.length;
  const ncInfo = info("Net cash", [`Known checking ${MINUS} card balances: ${fmt.money(g.checking.cents, { round: true })} ${MINUS} ${fmt.money(g.cards.cents, { round: true })}.`, "Savings and investments are not in it; net worth has the whole picture.", ...(netCashIncomplete ? ["Incomplete: unavailable balances and unclassified accounts are excluded from this known subtotal."] : [])], "How net cash is figured");
  const grp1 = [acctOpen(g.checking), acctOpen(g.cards), g.checking.list.length || g.cards.list.length ? `<div class="row sp-row" data-k="net-cash">${tile("wallet")}<div class="main"><div class="t">Net cash</div>${netCashIncomplete ? '<div class="s">Incomplete · known subtotal</div>' : ""}</div><div class="amt">${esc(money0(netCash))}</div>${ncInfo}</div>` : ""].join("");
  const grp2 = ["savings", "investments", "loans", "other"].map((k) => g[k] ? acctOpen(g[k]) : "").join("");
  const acctsHtml = `${eyebrowRow("Accounts", `<a href="#/connections">Add account</a>`)}
    ${grp1 ? `<section class="card list db-accts">${grp1}</section>` : ""}${grp2 ? `<section class="card list db-accts">${grp2}</section>` : ""}
    ${!accts.length ? `<section class="card"><div class="empty">No accounts yet</div></section>` : ""}${syncLine(d.meta)}`;
  const recent = `${eyebrowRow("Recent transactions", sumLine(`${esc(money0(d.week.spent_cents))} spent this week`))}
    <section class="card list db-recent">${tx.items.length ? tx.items.slice(0, 5).map(dbTxn).join("") : `<div class="empty">No transactions yet</div>`}<a class="btn outline block" href="#/transactions">See more</a></section>`;
  const cash = d.cash_history, cashDelta = cash.length > 30 ? cash[cash.length - 1].cents - cash[cash.length - 31].cents : null;
  const ins = d.insights;
  const rd = rl && receiptsOn() ? await rl : null;
  const rMonth = rd ? rd.items.filter((r) => R_COUNTING.includes(r.status) && (r.purchased_at || "").slice(0, 7) === state.today.slice(0, 7)).length : 0;
  const rCheck = rd ? rd.items.filter((r) => r.status === "asked" || r.status === "needs_look").length : 0;
  const amt = (v, k) => `<div class="amt" data-k="${k}">${v}</div>`;
  const moreRows = [
    checks && !(d.action && d.action.link === "#/checks") ? moreRow("Check these", "to confirm", 'data-href="#/checks"', amt(String(checks), "checks"), ["check", "var(--c-utilities)"]) : "",
    ins.length ? moreRow("Worth knowing", "from your data", 'data-sheet="insights"', amt(String(ins.length), "insights"), ["bulb", "var(--c-utilities)"]) : "",
    ch.since ? moreRow("Since last visit", ch.new_count ? meta(`${delta(ch.new_cents, { good: "up", title: "net" })}`, ch.unusual.length ? `<span class="warn">${ch.unusual.length} unusual</span>` : "") : "nothing new", 'data-sheet="changed"', amt(`${ch.new_count} new`, "changed"), ["clock", "var(--c-utilities)"]) : "",
    rd ? moreRow("Receipts", rCheck ? `<span class="warn">${rCheck} to check</span>` : "this month", 'data-href="#/receipts"', amt(String(rMonth), "receipts"), ["receipt", "var(--c-utilities)"]) : "",
    moreRow("Cash", cashDelta == null ? "in your bank accounts" : `${delta(cashDelta, { good: "up", title: "in 30 days" })} 30 days`, 'data-href="#/more"', amt(esc(money0(nw.cash_cents)), "cash"), ["cash", "var(--accent)"]),
    moreRow("This month", m.has_plan ? `${esc(money0(Math.abs(m.left_cents)))} ${m.left_cents >= 0 ? "left in plan" : "over plan"}` : m.typical_cents ? `typical ${esc(money0(m.typical_cents))} · day ${m.day} of ${m.days}` : `day ${m.day} of ${m.days}`,
      'data-nav="spending"', amt(esc(money0(m.spent_cents)), "month"), ["chart", "var(--c-utilities)"]),
  ].filter(Boolean).join("");
  const sy = d.meta.sync || {};
  const attn = d.meta.sync_ok === false || sy.state === "failed" ? `<a class="db-attn" href="#/connections" role="status">${icon("alert")}<span>An account needs attention</span><span class="chev" aria-hidden="true">›</span></a>` : "";
  const cam = receiptsOn() ? rAddBtn("", "band-cam", { aria: "Add receipt" }) : "";
  const html = `${band(esc(`${DAYS[t.getDay()]}, ${MONTHS[t.getMonth()].slice(0, 3)} ${t.getDate()}`), { nav: true, right: cam, extra: attn })}
    ${balanceTile(d.balance, d.meta)}${carousel}${action}${upStrip(rec)}${acctsHtml}${recent}${planCard(pl)}
    ${eyebrowRow("More")}<section class="card list quiet-list db-more">${moreRows}</section>`;
  remember("dashboard", html);
  store.set("mh-opened", new Date().toISOString());
  state.lastHome = d;
  if (q.sheet === "how-safe") setTimeout(() => sheets["how-safe"]().catch(() => {}), 50);
  return html;
}

const ACT = { items: [], next: null, total: 0, months: {}, days: {}, shown: null, filtered: false, q: {} };
const txAmt = (t) => t.amount_cents > 0 ? `<span class="${t.role === "income" ? "pos" : ""}">${esc(fmt.money(t.amount_cents, { cents: true, plus: true }))}</span>` : esc(fmt.money(-t.amount_cents, { cents: true }));
async function activity(q) {
  const params = new URLSearchParams();
  for (const k of ["q", "category", "account", "month", "merchant", "pending", "uncategorized", "unconfirmed", "role", "from", "to", "folder", "tags"]) if (q[k]) params.set(k, q[k]);
  params.set("limit", "100");
  const [d, accts, fl] = await Promise.all([get("/api/transactions?" + params), getAccounts(), q.folder ? getFolders().catch(() => null) : null]);
  Object.assign(ACT, { items: d.items, next: d.next_offset, total: d.total, months: d.months || {}, days: d.days || {}, shown: d.shown, filtered: d.filtered, params, q: { ...q } });
  const chip = (label, on, attrs) => `<button type="button" class="chip${on ? " on" : ""}" ${attrs}>${label}</button>`;
  const acctName = q.account ? (accts.find((a) => a.account_id === q.account) || {}).name : null;
  const fName = q.folder ? ((fl || []).find((f) => f.slug === q.folder) || (state.folder && state.folder.folder.slug === q.folder ? state.folder.folder : { name: q.folder })).name : null;
  const chips = [
    chip(q.tags ? esc(nOf(JSON.parse(q.tags).length, "tag", "tags")) : "Tags", !!q.tags, 'data-pick="tags"'),
    q.folder ? chip(`${esc(fName)} ×`, true, `data-toggle="folder" aria-label="${esc("Folder " + fName + ": remove")}"`) : "",
    chip(q.category ? esc(CATS.label[q.category] || q.category) : "Category", !!q.category, 'data-pick="category"'),
    chip(acctName ? esc(acctName) : "Account", !!q.account, 'data-pick="account"'),
    chip(q.month ? esc(fmt.month(q.month)) : "Month", !!q.month, 'data-pick="month"'),
    chip("Pending", q.pending === "1", 'data-toggle="pending" aria-pressed="' + (q.pending === "1") + '"'),
    chip("Unconfirmed", q.unconfirmed === "1", 'data-toggle="unconfirmed" aria-pressed="' + (q.unconfirmed === "1") + '"'),
    chip("Unsorted", q.uncategorized === "1", 'data-toggle="uncategorized" aria-pressed="' + (q.uncategorized === "1") + '"'),
    q.merchant ? chip("Merchant ×", true, 'data-toggle="merchant" aria-label="Merchant filter: remove"') : "",
    q.role ? chip(`${esc(q.role === "income" ? "Income" : q.role)} ×`, true, 'data-toggle="role" aria-label="Role filter: remove"') : "",
    q.from || q.to ? chip(`${esc(q.from ? fmt.date(q.from, { short: true }) : "…")} – ${esc(q.to ? fmt.date(q.to, { short: true }) : "…")} ×`, true, 'data-toggle="dates" aria-label="Dates filter: remove"') : "",
  ].join("");
  const anyFilter = ["category", "account", "month", "merchant", "pending", "uncategorized", "unconfirmed", "q", "role", "from", "to", "folder", "tags"].some((k) => q[k]);
  if (q.txn) txnOpenT = setTimeout(() => sheets.txn({ dataset: { id: q.txn } }).catch((err) => toast(err.message)), 50);
  const html = `${band("Activity", { flat: true, extra: `
    <div class="search"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><input id="q" type="text" role="searchbox" placeholder="Search" value="${esc(q.q || "")}" autocomplete="off" enterkeyhint="search" aria-label="Search merchants, amounts and notes">${anyFilter ? `<a class="search-clear" href="#/transactions" aria-label="Clear the search and filters">${icon("plus")}</a>` : ""}</div>
    <div class="chips">${chips}</div>` })}
    <div id="txn-list" class="txl">${txnRows(ACT.items)}</div>
    <div id="more">${txnFoot()}</div><div class="btn-row"><a class="btn outline" href="/api/transactions.csv?${esc(params.toString())}" download="transactions.csv" aria-describedby="csv-scope">Export CSV</a><span id="csv-scope" class="cap">All ${esc(nOf(d.total, "match", "matches"))}</span></div>`;
  remember("transactions", html);
  return html;
}
function txnFoot() {
  if (!ACT.items.length) return `<div class="empty">Nothing matches.</div>`;
  const s = ACT.shown || { count: ACT.items.length, spent_cents: 0, income_cents: 0 };
  const lead = ACT.next != null ? `${s.count} newest shown` : s.count === ACT.total && ACT.total > 0 ? `${nOf(s.count, "transaction", "transactions")}` : `${s.count} shown`;
  return `<div class="tfoot" data-foot><span>${lead}</span><b>${esc(fmt.money(s.spent_cents, { cents: true }))} spent${s.income_cents ? ` · <span class="pos">${esc(fmt.money(s.income_cents, { cents: true, plus: true }))}</span> income` : ""}</b></div>
    ${ACT.next != null ? `<div class="more"><button type="button" class="btn outline" data-act="more">Show more</button></div>` : ""}`;
}
const txnState = (t) => meta(t.superseded_by ? "Replaced by posted charge · not counted" : t.pending ? "Pending" : "", !t.confirmed && t.spend ? (t.entry ? "Suggested" : "Unconfirmed") : "", t.split_of ? "Split" : "");
const txnAmt = (t) => esc(fmt.money(t.amount_cents, { cents: true, plus: true }));
function txnList(items, o = {}) {
  return `<div class="card list compact">${items.map((t) => lrow({ attrs: `data-sheet="txn" data-id="${esc(t.id)}" ${teachAttrs("txn", t.id)}`, lead: rowLead(t), eb: esc(CATS.label[t.category] || t.category),
    t: o.byMerchant ? esc(t.merchant) : esc(fmt.date(t.date, { year: t.date.slice(0, 4) !== state.today.slice(0, 4) })),
    s: o.byMerchant ? meta(esc(fmt.date(t.date, { short: true })), txnState(t), t.spend === false ? "not counted" : "") : meta(o.merchant ? "" : esc(t.merchant), txnState(t), t.note ? esc(t.note) : ""), amt: txnAmt(t), amtCls: t.amount_cents > 0 && t.role === "income" ? "pos" : "" })).join("")}</div>`;
}
const txRow = (t, o = {}) => lrow({ cls: "tx", attrs: `data-sheet="txn" data-id="${esc(t.id)}" ${teachAttrs("txn", t.id)}`, lead: rowLead(t), t: esc(t.merchant || "—"),
  s: meta(o.date ? esc(`${MONTHS[+t.date.slice(5, 7) - 1]} ${+t.date.slice(8, 10)}${t.date.slice(0, 4) !== state.today.slice(0, 4) ? ", " + t.date.slice(0, 4) : ""}`) : "",
    esc(CATS.label[t.category] || t.category), txnState(t), t.note ? esc(t.note) : ""), amt: txAmt(t), chev: false });
function txnRows(items) {
  const q = ACT.q || {};
  const link = (o) => "#/transactions?" + new URLSearchParams(Object.fromEntries(Object.entries({ ...q, ...o }).filter(([k, v]) => v && k !== "txn"))).toString();
  let out = "", month = null, day = null;
  for (const t of items) {
    const m = t.date.slice(0, 7), dd = t.date.slice(0, 10);
    if (m !== month) {
      if (day) out += `</div>`;
      month = m; day = null;
      const mt = ACT.months[m] || { spend_cents: 0 };
      const href = ACT.filtered ? link({ month: m, from: "", to: "" }) : `#/spending?month=${m}`;
      out += `<a class="mstrip" href="${esc(href)}" data-month="${m}"><b>${esc(MONTHS[+m.slice(5, 7) - 1])}${m.slice(0, 4) !== state.today.slice(0, 4) ? " " + m.slice(0, 4) : ""}</b><span>${esc(fmt.money(mt.spend_cents, { cents: true }))} ${ACT.filtered ? "spent" : "spent overall"}</span></a>`;
    }
    if (dd !== day) {
      if (day) out += `</div>`;
      day = dd;
      const tot = ACT.days[dd] || 0;
      out += `<a class="dhead" href="${esc(link({ from: dd, to: dd, month: "" }))}" data-day="${dd}"><span>${esc(fmt.rel(dd) === fmt.date(dd, { short: true }) ? fmt.date(dd) : fmt.rel(dd)[0].toUpperCase() + fmt.rel(dd).slice(1))}</span><span>${tot ? esc(fmt.money(tot, { cents: true })) : ""}</span></a><div class="list txl-day">`;
    }
    out += txRow(t);
  }
  if (day) out += `</div>`;
  return out;
}

const PERIODS = [["week", "Week", "This week"], ["month", "Month", "This month"], ["quarter", "Quarter", "This quarter"], ["year", "Year", "This year"], ["all", "All", "All time"]];
const isPeriod = (p) => PERIODS.some(([v]) => v === p);
function getPeriod(q = {}) { if (isPeriod(q.period)) store.set("mh-period", q.period); const p = store.get("mh-period", "month"); return isPeriod(p) ? p : "month"; }
const SORTS = [["big", "Biggest first"], ["due", "Due soonest"], ["over", "Most over typical"], ["az", "A to Z"]];
const getSort = () => { const v = store.get("mh-sort", "big"); return SORTS.some(([k]) => k === v) ? v : "big"; };
function sortRows(rows, cb, label) {
  const k = getSort();
  if (!cb || k === "big" && !rows.length) return rows;
  const f = (r) => cb.nodes[r.id] || {};
  const firstDue = (r) => ((f(r).due || []).map((x) => x.date).sort()[0]) || "9999";
  const over = (r) => f(r).typical_cents != null ? (f(r).projected_cents ?? f(r).spent_cents) - f(r).typical_cents : -1e12;
  const by = { big: (a, b) => ((f(b).projected_cents ?? f(b).spent_cents) || 0) - ((f(a).projected_cents ?? f(a).spent_cents) || 0),
    due: (a, b) => firstDue(a).localeCompare(firstDue(b)), over: (a, b) => over(b) - over(a), az: (a, b) => label(a).localeCompare(label(b)) }[k];
  return [...rows].sort(by);
}
function periodSpan(b) {
  if (b.period === "all") { const f = (b.total && b.total.first) || Object.values(b.nodes).map((n) => n.first).filter(Boolean).sort()[0]; return f ? "since " + fmt.month(f.slice(0, 7), { short: true }) : ""; }
  if (b.period === "year") return b.start.slice(0, 4);
  if (b.period === "quarter") return qtr(b.start);
  if (b.period === "month") return MONTHS[+b.start.slice(5, 7) - 1];
  const a = fmt.date(b.start, { short: true }), z = fmt.date(b.end, { short: true });
  return a.slice(0, 3) === z.slice(0, 3) ? `${a}–${z.slice(4)}` : `${a} – ${z}`;
}
const PERIOD_NOUN = { week: "this week", month: "this month", quarter: "this quarter", year: "this year", all: "all time" };
function cbLegend(b, o = {}) {
  const all = b.period === "all", n = (b.typical_periods || []).length;
  const unit = { week: "wk", month: "mo", quarter: "qtr", year: "yr" }[b.period];
  const lines = all ? [`Total: ${b.basis.spent}.`, `Average a month: ${b.basis.average}.`]
    : [`Spent so far: ${b.basis.spent}.`, `Still due (hatched on the end of the spent bar): ${b.basis.projected}.`, `Typical: ${b.basis.typical}.`,
      "Under each row: what's coming and when. Open a group for the whole list. Each row's longest bar sets its scale."];
  const sw = (cls, label) => `<span class="cbl ${cls}"><i aria-hidden="true"></i>${label}</span>`;
  return `<div class="cb-legend">${all ? sw("spent", "Total") + sw("typ", "Avg a month")
    : sw("spent", "Spent") + sw("proj", "Due") + sw("typ", n ? `Typical · ${n} ${unit}` : "Typical")}${o.info === false ? "" : info("How the bars are figured", lines)}</div>`;
}
const pctW = (v, max) => Math.max(0, Math.min(100, max > 0 ? (100 * v) / max : 0)).toFixed(1);
function cbars(f, color) {
  if (!f) return "";
  const c = `--c:${color}`;
  if (f.average_cents !== undefined) {
    const max = Math.max(f.spent_cents, f.average_cents || 0);
    const avg = f.average_cents != null ? `<span class="cb-t"><i style="width:${pctW(f.average_cents, max)}%"></i></span><span class="cb-n">${esc(money0(f.average_cents))}</span>`
      : `<span class="cb-t"></span><span class="cb-n cb-none">no full month</span>`;
    const label = `${fmt.money(f.spent_cents, { round: true })} in all, ${f.average_cents != null ? `${fmt.money(f.average_cents, { round: true })} a month over ${f.average_n} months` : "no full month yet"}`;
    return `<div class="cbars" role="img" aria-label="${esc(label)}"><div class="cb spent"><span class="cb-t"><i style="width:${pctW(f.spent_cents, max)}%;${c}"></i></span><span class="cb-n">${esc(money0(f.spent_cents))}</span></div>
      <div class="cb typ"${f.average_n ? ` title="${esc(`average of ${f.average_n} months`)}"` : ""}>${avg}</div></div>`;
  }
  const typ = f.typical_cents, max = Math.max(f.spent_cents, f.projected_cents, typ || 0);
  const over = typ != null && f.projected_cents > typ;
  const label = `Spent ${fmt.money(f.spent_cents, { round: true })} so far${f.due_cents ? `; ${fmt.money(f.due_cents, { round: true })} still due, ${fmt.money(f.projected_cents, { round: true })} in all` : ""}; ${typ != null ? `typical ${fmt.money(typ, { round: true })}${over ? ", above typical" : ""}` : "no history yet"}`;
  return `<div class="cbars" role="img" aria-label="${esc(label)}">
    <div class="cb spent${f.due_cents ? " has-due" : ""}${over ? " over" : ""}"><span class="cb-t"><i style="width:${pctW(f.spent_cents, max)}%;${c}"></i>${f.due_cents ? `<i class="due" style="left:${pctW(f.spent_cents, max)}%;width:${pctW(f.due_cents, max)}%;${c}"></i>` : ""}</span><span class="cb-n">${esc(money0(f.spent_cents))}</span></div>
    <div class="cb typ">${typ != null ? `<span class="cb-t"><i style="width:${pctW(typ, max)}%"></i></span><span class="cb-n">${esc(money0(typ))}</span>` : `<span class="cb-t"></span><span class="cb-n cb-none">no history</span>`}</div></div>`;
}
const dueSorted = (f) => [...(f.due || [])].sort((a, z) => a.date.localeCompare(z.date) || a.label.localeCompare(z.label));
function dueLine(f) {
  if (!f || !f.due || !f.due.length) return "";
  const items = dueSorted(f), x = items[0];
  const over = f.typical_cents != null && f.projected_cents > f.typical_cents;
  const est = items.some((i) => i.estimate) ? estMark("a bill from your list the bank has not shown yet") : "";
  return `<p class="cap cb-due">${est}<span class="cb-due-n${over ? " over" : ""}">+${esc(money0(f.due_cents))} due</span> · ${esc(x.label)} ${esc(money0(x.cents))} · ${esc(fmt.date(x.date, { short: true }))}${x.late ? ` <span class="warn">late</span>` : ""}${items.length > 1 ? ` · +${items.length - 1} more` : ""}</p>`;
}
function dueList(f) {
  if (!f || !f.due || !f.due.length) return "";
  return `<ol class="cb-due-list" aria-label="Still due">${dueSorted(f).map((x) => `<li><span class="d">${esc(fmt.date(x.date, { short: true }))}</span><span class="t">${x.estimate ? estMark(x.basis) : ""}${esc(x.label)}${x.late ? ` <span class="warn">late</span>` : ""}</span><span class="n">${esc(money0(x.cents))}</span></li>`).join("")}</ol>`;
}
function folderBars(b) {
  const fs = (b.folders || []).filter((f) => !f.empty);
  if (!fs.length) return "";
  return `<h2 class="section">Folders</h2><div class="card list cbfolders">${fs.map((f) => `<div class="row cbrow" data-href="#/folder?id=${encodeURIComponent(f.slug)}">${tile("tag", "var(--c-personal)")}<div class="main"><div class="t">${esc(f.name)}</div>
    ${cbars(f, "var(--c-personal)")}${dueLine(f)}</div><span class="chev" aria-hidden="true">›</span></div>`).join("")}</div>`;
}
async function getBars(p) { try { return await get("/api/category-bars?period=" + p); } catch (e) { if (e.message === "unauthorized") throw e; return null; } }

const PREV_NOUN = { week: "last week", month: "last month", quarter: "last quarter", year: "last year" };
const BILL_ROLES = ["fixed", "subscription", "debt"];
const isBillCat = (c) => BILL_ROLES.includes(CATS.role[c]);
const billsOn = () => store.get("mh-bills", true) !== false;
const spTab = () => (store.get("mh-sp-tab", "cats") === "folders" ? "folders" : "cats");
const weekByDate = () => store.get("mh-week-sort", "amount") === "date";
const sumLine = (...parts) => `<span class="total">${parts.filter(Boolean).join(" · ")}</span>`;
const eyebrowRow = (title, right = "") => `<div class="eyebrow-row"><h2 class="eyebrow">${title}</h2>${right}</div>`;
const qtr = (iso) => `Q${Math.floor((+iso.slice(5, 7) - 1) / 3) + 1} ${iso.slice(0, 4)}`;
function spCaption(p) {
  if (p.kind === "all") return p.all ? `Total spend since ${esc(fmt.month(p.all.from.slice(0, 7), { short: true }))}` : "Total spend";
  if (p.kind === "week") return p.current ? "Spent so far this week" : `Total spend ${esc(fmt.date(p.start, { short: true }))} – ${esc(fmt.date(p.end, { short: true }))}`;
  const when = { month: () => MONTHS[+p.start.slice(5, 7) - 1] + (p.start.slice(0, 4) !== state.today.slice(0, 4) ? " " + p.start.slice(0, 4) : ""), quarter: () => qtr(p.start), year: () => p.start.slice(0, 4) }[p.kind]();
  return `${p.current ? "Spent so far" : "Total spend"} in ${esc(when)}`;
}
function vsPrev(p) {
  if (!p.prev) return "";
  const d = p.spend_cents - p.prev.to_date_cents;
  return `${d >= 0 ? "▲" : "▼"} ${esc(money0(Math.abs(d)))} vs ${PREV_NOUN[p.kind]}${p.partial && p.prev.to !== p.prev.end ? "\u00a0so\u00a0far" : ""}`;
}
const spRow = (o) => `<${o.href ? `a href="${esc(o.href)}"` : o.btn ? `button type="button" ${o.btn}` : "div"} class="row sp-row${o.cls ? " " + o.cls : ""}"${o.attrs ? " " + o.attrs : ""}>${o.lead || tile(o.ic)}<div class="main"><div class="t">${o.t}</div>${o.s ? `<div class="s">${o.s}</div>` : ""}</div>${o.amt != null ? `<div class="amt">${o.amt}</div>` : ""}${o.end === false ? "" : `<span class="chev" aria-hidden="true">${o.end || "›"}</span>`}</${o.href ? "a" : o.btn ? "button" : "div"}>`;
const spTxn = (t) => spRow({ attrs: `data-sheet="txn" data-id="${esc(t.id)}" ${teachAttrs("txn", t.id)}`, lead: rowLead(t), t: esc(t.merchant || "—"),
  s: `${esc(MONTHS[+t.date.slice(5, 7) - 1])} ${+t.date.slice(8, 10)}${t.pending ? " | Pending" : ""}`, amt: esc(fmt.money(-t.amount_cents, { cents: true })), end: false });
function planCard(pl) {
  if (!pl || !pl.has_plan) return "";
  const avail = pl.planned_cents + (pl.carried_cents || 0), used = avail > 0 ? Math.min(1, Math.max(0, pl.spent_cents / avail)) : 0;
  const rows = pl.rows.filter((r) => r.planned_cents > 0).sort((a, b) => b.planned_cents - a.planned_cents).slice(0, 6);
  const C = window.MHChart && window.MHChart.spending;
  return `${eyebrowRow("Your plan", sumLine(`${esc(money0(pl.spent_cents))} of ${esc(money0(avail))}`))}
  <section class="card list sp-plan">${spRow({ href: "#/spending?view=plan", ic: "receipt", t: `${esc(MONTHS[+pl.month.slice(5, 7) - 1])} plan` })}
    <a class="sp-budget" href="#/spending?view=plan"><div><div class="cap2">Left for spending</div><div class="sp-left${pl.left_cents < 0 ? " neg" : ""}">${esc(money0(pl.left_cents))}</div>
      <div class="pbar" role="img" aria-label="${esc(`${fmt.money(pl.spent_cents, { round: true })} spent of ${fmt.money(avail, { round: true })}`)}"><i style="width:${(used * 100).toFixed(1)}%"></i></div></div>
      ${C ? `<div class="sp-mrings">${rows.map((r) => C.miniRing({ ...r, color: catColor(r.category), icon: icon(catIcon(r.category)), aria: `${r.label}: ${fmt.money(r.spent_cents, { round: true })} of ${fmt.money(r.planned_cents, { round: true })}` })).join("")}</div>` : ""}</a></section>`;
}
async function spend(q) {
  const view = q.view || "truly";
  if (view === "plan") {
    const lensP = getFolders(true).catch(() => null);
    const seg = `<div class="seg">${[["truly", "Truly spend"], ["plan", "Plan"]].map(([v, l]) => `<button class="${view === v ? "on" : ""}" data-nav="spending" data-q-view="${v}">${l}</button>`).join("")}</div>`;
    const [mnav, body] = await planBody(q); const html = band("Spending", { extra: lensRow(await lensP, null) + seg + mnav }) + body; remember("spending", html); return html;
  }
  const kind = q.month ? "month" : getPeriod(q);
  const at = q.month ? q.month + "-01" : (q.at && /^\d{4}-\d{2}-\d{2}$/.test(q.at) ? q.at : "");
  const [p, bars, folders, sp, ck, ins] = await Promise.all([get(`/api/periods?kind=${kind}${at && kind !== "all" ? "&at=" + at : ""}`), getBars(kind), getFolders(false).catch(() => null),
    get("/api/spend").catch(() => null), get("/api/checks").catch(() => null), get("/api/insights").catch(() => [])]);
  const cur = kind === "all" || p.current;
  const pl = kind === "month" && cur ? await get("/api/plan?month=" + p.start.slice(0, 7)).catch(() => null) : null;
  const cb = cur && bars ? bars : null;
  const inclBills = billsOn(), tab = spTab();
  const range = kind === "all" ? { to: p.as_of } : { from: p.start, to: p.end < p.as_of ? p.end : p.as_of };
  const rq = (o = {}) => new URLSearchParams({ ...range, ...o }).toString();
  const chips = `<div class="chips sp-chips" role="group" aria-label="Period">${PERIODS.map(([k, l]) => `<button type="button" class="chip${k === kind ? " on" : ""}" data-act="sp-period" data-period="${k}" aria-pressed="${k === kind}">${l}</button>`).join("")}</div>`;
  const C = window.MHChart && window.MHChart.spending;
  const tiles = C && p.tiles.length ? C.periodTiles(p.tiles, { tap: kind !== "all", label: `${kind === "all" ? "Years" : PERIODS.find(([k]) => k === kind)[1] + "s"}: income and total spend`,
    aria: (t) => `${t.label}: income ${fmt.money(t.income_cents, { round: true })}, spent ${fmt.money(t.spend_cents, { round: true })}${t.partial ? " so far" : ""}` }) : "";
  const legend = `<div class="sp-legend" aria-hidden="true"><span><i></i>Income</span><span><i class="dot"></i>Total spend</span></div>`;
  const head = band("Spending", { nav: true, extra: chips + tiles + (tiles ? legend : "") });
  if (p.empty) { const html = `${head}<div class="card"><div class="empty">No transactions yet. They show here after the first sync.</div></div>`; remember("spending", html); return html; }
  const info2 = info("Net income", [`Income ${MINUS} total spend: ${fmt.money(p.income_cents, { round: true })} ${MINUS} ${fmt.money(p.spend_cents, { round: true })}.`,
    "Income is money you earned (paychecks and the like); transfers between your accounts, card payments and refunds are not income. Refunds net against what they refund."], "How net income is figured");
  const summary = `<section class="card list sp-summary">
    ${spRow({ href: "#/transactions?" + rq({ role: "income" }), ic: "down", t: "Income", amt: `<span class="pos">${esc(money0(p.income_cents))}</span>`, attrs: 'data-k="income"' })}
    ${spRow({ btn: `data-act="sp-open" aria-expanded="false" aria-controls="sp-split"`, ic: "cash", t: "Total spend", s: vsPrev(p), amt: esc(money0(p.spend_cents)), end: "⌄", attrs: 'data-k="spend"' })}
    <div id="sp-split" class="sp-split" hidden>
      ${spRow({ href: "#/recurring", ic: "receipt", t: "Bills", s: "bills, subscriptions and debt payments", amt: esc(money0(p.bills_cents)), cls: "sub", attrs: 'data-k="bills"' })}
      ${spRow({ href: "#/transactions?" + rq(), ic: "bag", t: "Spending", s: "everything else", amt: esc(money0(p.spend_cents - p.bills_cents)), cls: "sub", attrs: 'data-k="rest"' })}
    </div>
    ${kind === "week" ? "" : `<div class="row sp-row" data-k="net">${tile("swap")}<div class="main"><div class="t">Net income</div></div><div class="amt">${esc(fmt.money(p.net_cents, { round: true, plus: true }))}</div>${info2}</div>`}
  </section>`;
  const list = p.buckets.filter((b) => inclBills || !b.bill);
  const tot = list.reduce((a, b) => a + b.cents, 0);
  // Ring segments and their row swatches take the chart ramp by rank (largest first); the rest fold into "Other".
  const ranked = new Map([...list].filter((b) => b.cents > 0).sort((a, b) => b.cents - a.cents).slice(0, 6).map((b, i) => [b.id, `var(--chart-${i + 1})`]));
  const rankColor = (id) => ranked.get(id) || "var(--other)";
  const g = C ? C.ringSegments(list.map((b) => ({ ...b, color: rankColor(b.id) }))) : { folded: [], segs: [] };
  const folded = new Set(g.folded);
  const weekRows = kind === "week" ? p.rows.filter((t) => inclBills || !isBillCat(t.category)) : [];
  const shownCount = kind === "week" ? weekRows.length : list.reduce((a, b) => a + b.count, 0);
  const hero = `<a class="t-hero sp-total" href="#/transactions?${esc(rq())}" aria-label="${esc(`${fmt.money(tot, { round: true })} total spend; open the transactions`)}">${esc(money0(tot))}</a>`;
  const ring = C ? C.breakdownRing(list.map((b) => ({ id: b.id, label: b.label, cents: b.cents, color: rankColor(b.id) })),
    { caption: spCaption(p), hero, sub: kind === "all" && p.avg_month_cents != null ? `${esc(money0(p.avg_month_cents))} a month` : "", label: "Spending by category", stroke: 14 }) : hero;
  const catHref = (b) => kind === "all" ? `#/category?id=${encodeURIComponent(b.id)}&period=all` : cur ? `#/category?id=${encodeURIComponent(b.id)}&period=${kind}`
    : kind === "month" ? `#/category?id=${encodeURIComponent(b.id)}&month=${p.start.slice(0, 7)}` : `#/category?id=${encodeURIComponent(b.id)}&${rq()}`;
  let below;
  if (kind === "week") {
    const byDate = weekByDate(), sorted = byDate ? weekRows : [...weekRows].sort((a, b) => a.amount_cents - b.amount_cents);
    const sum = -sorted.reduce((a, t) => a + t.amount_cents, 0);
    below = `<div class="sp-seg" role="group" aria-label="Order"><button type="button" data-act="sp-week" data-sort="amount" aria-pressed="${!byDate}">By amount</button><button type="button" data-act="sp-week" data-sort="date" aria-pressed="${byDate}">By date</button></div>
      ${sorted.length ? `<div class="list">${sorted.slice(0, 12).map(spTxn).join("")}</div><a class="sp-foot" href="#/transactions?${esc(rq())}"><span>${nOf(sorted.length, "charge", "charges")}${sorted.length > 12 ? " · 12 shown" : ""}${p.row_count > p.rows.length ? ` of ${p.row_count}` : ""}</span><b>${esc(fmt.money(sum, { cents: true }))}</b></a>`
        : `<div class="empty">No charges this week yet</div>`}`;
  } else {
    below = list.length ? `<div class="list">${list.map((b) => {
      const share = tot ? Math.round((b.cents / tot) * 100) : 0;
      return `<a class="row sp-row cat" href="${esc(catHref(b))}" ${teachAttrs("category", b.id)}><span class="sp-ic">${catTile(b.id)}<span class="sw" style="background:${folded.has(b.id) ? "var(--other)" : rankColor(b.id)}" aria-hidden="true"></span></span>
        <div class="main"><div class="t">${esc(b.label)}</div><div class="s">${share}% of spend · ${nOf(b.count, "charge", "charges")}</div></div><div class="amt">${esc(money0(b.cents))}${kind === "all" && b.avg_month_cents != null ? `<small>${esc(money0(b.avg_month_cents))} a month</small>` : ""}</div><span class="chev" aria-hidden="true">›</span></a>`;
    }).join("")}</div>` : `<div class="empty">No spending in this period yet</div>`;
  }
  const fl = (folders || []).filter((f) => !f.hidden);
  const ff = cb ? Object.fromEntries((cb.folders || []).map((f) => [f.slug, f])) : {};
  const folderList = `<div class="list">${fl.map((f) => { const x = ff[f.slug];
    return spRow({ href: `#/folder?id=${encodeURIComponent(f.slug)}${!cur && kind === "month" ? "&month=" + p.start.slice(0, 7) : ""}`, lead: tile("tag", "var(--c-personal)"), t: esc(f.name),
      s: x ? (x.empty ? "no charges yet" : kind === "all" ? (x.average_cents != null ? `${esc(money0(x.average_cents))} a month` : "") : x.due_cents ? `+${esc(money0(x.due_cents))} still due` : "") : "",
      amt: x && !x.empty ? esc(money0(x.spent_cents)) : null }); }).join("")}
    <button type="button" class="row sp-row" data-act="f-new">${tile("plus")}<div class="main"><div class="t">New folder</div></div></button></div>
    ${cur ? "" : `<p class="cap basis sp-note">Folder totals follow the current period; a folder's page has its months.</p>`}`;
  const breakdown = `${eyebrowRow("By category", sumLine(kind === "week" ? nOf(shownCount, "charge", "charges") : nOf(list.length, "category", "categories"), esc(money0(tot))))}
  <section class="card list sp-break">
    <div class="sp-tabs" role="tablist"><button type="button" role="tab" data-act="sp-tab" data-tab="cats" aria-selected="${tab === "cats"}">Categories</button><button type="button" role="tab" data-act="sp-tab" data-tab="folders" aria-selected="${tab === "folders"}">Folders</button></div>
    ${tab === "folders" ? folderList : `<div class="toggle sp-bills"><label for="sp-bills">Count bills</label><input type="checkbox" role="switch" id="sp-bills" data-act="sp-bills" ${inclBills ? "checked" : ""}></div>${ring}${below}`}
  </section>`;
  const freq = kind === "week" || !p.frequent.length ? "" : `${eyebrowRow("Frequent spend", sumLine(`top ${Math.min(5, p.frequent.length)} merchants`, esc(money0(p.frequent.reduce((a, f) => a + f.total_cents, 0)))))}
    <section class="card list">${p.frequent.slice(0, 5).map((f) => spRow({ href: `#/merchant?key=${encodeURIComponent(f.merchant_key || "")}`, lead: `<span class="tile sp-count" aria-hidden="true">${f.count}x</span>`, t: esc(f.merchant || "—"),
      s: `${f.count}x · Average ${esc(fmt.money(f.avg_cents, { cents: true }))}`, amt: esc(money0(f.total_cents)) })).join("")}</section>`;
  const big = (inclBills ? p.largest : p.largest_nobills).slice(0, 3);
  const largest = kind === "week" || !big.length ? "" : `${eyebrowRow("Largest purchases", sumLine(`top ${big.length} of ${shownCount}`, esc(money0(-big.reduce((a, t) => a + t.amount_cents, 0)))))}
    <section class="card list">${big.map(spTxn).join("")}</section>`;
  const checks = ck && ck.count ? `${eyebrowRow("Check these")}<section class="card list">${spRow({ href: "#/checks", ic: "question", t: `${nOf(ck.count, "charge needs", "charges need")} a look`, s: "biggest money first; your answer becomes a rule" })}</section>` : "";
  const byLabel = (n) => n.label || "";
  const kidRow = (n, depth) => { const f = cb.nodes[n.id];
    return (f ? `<div class="row spend-row cbrow d${depth}" data-href="#/category?id=${encodeURIComponent(n.id)}" ${teachAttrs("category", n.id)}><div class="main"><div class="t"><span class="dotc" style="--c:${catColor(n.id)}"></span> ${esc(n.label)}</div>
      ${cbars(f, catColor(n.id))}${dueLine(f)}</div></div>` : "") + sortRows(n.kids, cb, byLabel).map((k) => kidRow(k, depth + 1)).join(""); };
  const due = cb && sp ? `<div class="sp-alltot">${tile("cash")}<div class="main"><div class="t">All spending</div>${cbars(cb.total, "var(--ink)")}</div></div>${cbLegend(cb)}
    <div class="list buckets">${sortRows(sp.buckets.filter((b) => cb.nodes[b.id]), cb, byLabel).map((b) => { const f = cb.nodes[b.id];
      return `<details class="disc bucket cbucket" style="--c:${catColor(b.id)}"><summary class="row" ${teachAttrs("category", b.id)}>${catTile(b.id)}<div class="main"><div class="t">${esc(b.label)}</div>
      ${cbars(f, catColor(b.id))}${dueLine(f)}</div><span class="chev" aria-hidden="true">›</span></summary>
      <div class="disc-body">${dueList(f)}${sortRows(b.kids, cb, byLabel).map((k) => kidRow(k, 1)).join("")}<div class="row open-row" data-href="#/category?id=${encodeURIComponent(b.id)}"><div class="main"><div class="t pos">All of ${esc(b.label)} ›</div></div></div></div></details>`; }).join("")}</div>
    ${folderBars(cb)}<div class="btn-row"><button type="button" class="btn" data-sheet="period">Order: ${esc((SORTS.find(([k]) => k === getSort()) || SORTS[0])[1].toLowerCase())}</button></div>` : "";
  let table = "";
  if (sp) {
    const cols = sp.table.slice(-6), bucketIds = sp.buckets.filter((b) => b.all_time_cents).map((b) => b.id), T = sp.totals;
    table = `<div class="kv" data-k="typical"><span>Typical month</span><span class="k-n">${T.typical_cents ? esc(money0(T.typical_cents)) : "needs 2 full months"}</span></div>
      <div class="kv" data-k="last"><span>Last month</span><span class="k-n">${T.last_full_cents != null ? esc(money0(T.last_full_cents)) : "—"}</span></div>
      <div class="kv" data-k="pace"><span>On pace this month ${estimate(sp.basis.projection)}</span><span><span class="k-n">${T.projection_cents && T.day >= 5 ? esc(money0(T.projection_cents)) : "from day 5"}</span>${T.projection_cents && T.day >= 5 && T.typical_cents ? " " + delta(T.projection_cents - T.typical_cents, { good: "down", title: "vs typical" }) : ""}</span></div>
      ${monthBars(sp.table.map((r) => ({ month: r.month, cents: r.spend_cents })), { typical: T.typical_cents, current: sp.current, selected: kind === "month" ? p.start.slice(0, 7) : null, label: "Spending per month" })}
      <div class="tablewrap"><table class="mtable"><thead><tr><th></th>${cols.map((c) => `<th data-nav="spending" data-q-month="${c.month}">${esc(fmt.month(c.month, { short: true }))}${c.partial ? "*" : ""}</th>`).join("")}</tr></thead>
      <tbody>${bucketIds.map((b) => `<tr><td><span class="dotc" style="--c:${catColor(b)}"></span> ${esc(CATS.label[b] || b)}</td>${cols.map((c) => `<td data-href="#/category?id=${encodeURIComponent(b)}&month=${c.month}">${esc(money0(c.buckets[b] || 0))}</td>`).join("")}</tr>`).join("")}
      <tr class="tot"><td>Spent</td>${cols.map((c) => `<td>${esc(money0(c.spend_cents))}</td>`).join("")}</tr>
      <tr><td>Income</td>${cols.map((c) => `<td class="pos">${esc(money0(c.income_cents))}</td>`).join("")}</tr>
      <tr class="tot"><td>Net</td>${cols.map((c) => `<td class="${c.net_cents < 0 ? "neg" : ""}">${esc(fmt.money(c.net_cents, { round: true, plus: true }))}</td>`).join("")}</tr></tbody></table>
      <p class="cap basis">* partial month. Transfers between your accounts are excluded; refunds net against what they refund. Tap a figure for its transactions.</p></div>`;
  }
  const mover = cur && kind === "month" ? (ins || []).find((i) => i.kind === "mover") : null, mm = mover && mover.text.match(/^(.+?) is (\S+) (above|below) its usual/);
  const moverRow = !mover ? "" : `<div class="row more-row mover" data-href="${esc(mover.link)}">${tile("trend")}<div class="main">${mm ? `<div class="eyebrow">${esc(mm[1])}</div><div class="t"><span class="delta ${mm[3] === "above" ? "bad" : "good"}">${mm[3] === "above" ? "▲" : "▼"} ${esc(mm[2])}</span> vs usual</div>` : `<div class="eyebrow">Worth a look</div><div class="t">${esc(mover.text)}</div>`}</div><span class="chev" aria-hidden="true">›</span></div>`;
  const more = `${eyebrowRow("More")}<section class="card list quiet-list">${moverRow}
    ${due ? disc(cb.period === "all" ? "Average a month by category" : "Typical and still due", cb.period === "all" ? "each category's complete months" : "by category, this period", due, false, ["chart", "var(--c-utilities)"]) : ""}
    ${table ? disc("Month by month", "last 6 months", table, false, ["calendar", "var(--c-utilities)"]) : ""}
    ${sp ? moreRow(sp.reconcile.ok ? "Numbers check out" : "A numbers check failed", "every sync", 'data-sheet="reconcile"', `<span class="${sp.reconcile.ok ? "pos" : "neg"}" aria-hidden="true">${sp.reconcile.ok ? "✓" : "!"}</span>`, ["check", "var(--c-utilities)"]) : ""}
    ${moreRow("Plan and goals", pl && !pl.has_plan ? "start a monthly plan" : "", 'data-href="#/spending?view=plan"', "", ["receipt", "var(--c-utilities)"])}
    ${moreRow("Edit categories", "", 'data-href="#/categories"', "", ["tag", "var(--c-personal)"])}
  </section>`;
  const html = `${head}${summary}${kind === "month" ? planCard(pl) : ""}${breakdown}${freq}${largest}${checks}${more}`;
  remember("spending", html);
  return html;
}
async function planBody(q) {
  const month = q.month || state.today.slice(0, 7);
  const p = await get("/api/plan?month=" + month);
  const pace = p.day ? p.day / p.days : null;
  const rows = (role) => p.rows.filter((r) => r.role === role).map((r) => {
    const avail = r.planned_cents + r.carried_cents;
    return `<div class="plan-row" data-sheet="category" data-cat="${esc(r.category)}" data-month="${esc(month)}">
      <div class="l"><span class="t">${catTile(r.category)}<span>${esc(r.label)}</span>${r.rollover ? `<svg class="roll" viewBox="0 0 24 24" role="img" aria-label="rolls over">${ICONS.repeat}</svg>` : ""}</span>
      <span class="n ${r.left_cents < 0 ? "neg" : ""}">${esc(fmt.money(Math.abs(r.left_cents), { round: true }))} <small>${r.left_cents < 0 ? "over" : "left"}</small></span></div>
      ${meter(r.spent_cents, Math.max(avail, r.spent_cents), { thin: true, ticks: r.spent_cents > avail ? [avail] : [], markV: pace != null ? pace * avail : null, cls: r.left_cents < 0 ? "over" : r.spent_cents > 0.9 * avail ? "warn" : "", color: catColor(r.category), label: `${fmt.money(r.spent_cents, { round: true })} of ${fmt.money(avail, { round: true })}` })}</div>`;
  }).join("");
  let body;
  if (!p.has_plan) {
    body = `<div class="card"><div class="hero-label"><span>Start a plan</span>${info("A plan", ["A plan is a monthly amount per category. Unspent money rolls over; overspending shows up without judgment.", "This suggestion is your last three months, rounded up."])}</div>
      <div class="list">${p.suggested.map((s) => lrow({ lead: catTile(s.category), t: esc(CATS.label[s.category] || s.category), s: s.rollover ? "rolls over" : "fixed", amt: esc(fmt.money(s.amount_cents, { round: true })), chev: false })).join("")}</div>
      <div class="btn-row"><button class="btn primary" data-act="adopt">Use this plan</button><button class="btn" data-sheet="category" data-cat="" data-month="${esc(month)}">Set one myself</button></div></div>`;
  } else {
    const fixed = rows("fixed"), flex = rows("flex"), other = rows("other");
    const avail = p.planned_cents + (p.carried_cents || 0);
    body = `<div class="card hero-card"><div class="hero-label"><span>Left this month</span>${info("How it's figured", [`${fmt.money(p.planned_cents, { round: true })} planned${p.carried_cents ? ` + ${fmt.money(p.carried_cents, { round: true })} carried` : ""} ${MINUS} ${fmt.money(p.spent_cents, { round: true })} spent.`, p.day ? `Day ${p.day} of ${p.days}: the ink marker on the bar.` : ""])}</div><div class="hero${p.left_cents < 0 ? " neg" : ""}">${esc(fmt.money(p.left_cents, { round: true }))}</div>
      ${meter(p.spent_cents, Math.max(avail, p.spent_cents), { markV: pace != null ? pace * avail : null, ticks: p.spent_cents > avail ? [avail] : [], cls: p.left_cents < 0 ? "over" : "", label: `${fmt.money(p.spent_cents, { round: true })} of ${fmt.money(avail, { round: true })}` })}
      <div class="meter-ends"><span><b>${esc(fmt.money(p.spent_cents, { round: true }))}</b> spent</span><span><b>${esc(fmt.money(avail, { round: true }))}</b> planned</span></div></div>
      ${flex ? `<h2 class="section">Flexible</h2><div class="card list">${flex}</div>` : ""}
      ${fixed ? `<h2 class="section">Fixed</h2><div class="card list">${fixed}</div>` : ""}
      ${other ? `<h2 class="section">Other</h2><div class="card list">${other}</div>` : ""}
      ${p.unplanned.length ? `<h2 class="section">Not in the plan</h2><div class="card list">${p.unplanned.map((u) => lrow({ attrs: `data-sheet="category" data-cat="${esc(u.category)}" data-month="${esc(month)}"`, lead: catTile(u.category), t: esc(u.label), amt: esc(fmt.money(u.spent_cents, { round: true })) })).join("")}</div>` : ""}
      <div class="btn-row"><button class="btn" data-sheet="category" data-cat="" data-month="${esc(month)}">Add a category</button></div>`;
  }
  const goals = p.goals.map((g) => `<div class="card tap" data-sheet="goal" data-id="${g.id ?? ""}" data-kind="${esc(g.kind)}"><div class="hero-row"><div><div class="title">${esc(g.name)}</div>
    <div class="sub">${g.current_cents == null ? "Balance unavailable" : esc(fmt.money(g.current_cents, { round: true }))} of ${esc(fmt.money(g.target_cents, { round: true }))}${g.suggested ? " · suggested" : ""}${g.done_at ? " · done" : ""}</div></div>${g.pct == null ? "" : ring(g.pct, Math.round(g.pct) + "%")}</div></div>`).join("");
  const prev = prevMonth(month), next = nextMonth(month);
  return [`<div class="monthnav"><button data-nav="spending" data-q-view="plan" data-q-month="${prev}" aria-label="Previous month">‹</button><span class="m">${esc(fmt.month(month))}</span><button data-nav="spending" data-q-view="plan" data-q-month="${next}" aria-label="Next month" ${next > state.today.slice(0, 7) ? "disabled style='opacity:.3'" : ""}>›</button></div>`,
    `${body}<h2 class="section">Goals</h2>${goals}<div class="btn-row"><button class="btn" data-sheet="goal" data-id="">Add a goal</button></div>`];
}
const prevMonth = (m) => { const y = +m.slice(0, 4), mo = +m.slice(5, 7); return mo === 1 ? `${y - 1}-12` : `${y}-${String(mo - 1).padStart(2, "0")}`; };
const nextMonth = (m) => { const y = +m.slice(0, 4), mo = +m.slice(5, 7); return mo === 12 ? `${y + 1}-01` : `${y}-${String(mo + 1).padStart(2, "0")}`; };

const disc = (title, sub, body, open = false, ic = null) => `<details class="disc"${open ? " open" : ""}><summary class="row more-row">${ic ? tile(ic[0], ic[1]) : ""}<div class="main"><div class="t">${title}</div>${sub ? `<div class="s">${sub}</div>` : ""}</div><span class="chev" aria-hidden="true">›</span></summary><div class="disc-body">${body}</div></details>`;
const CAT_SORT = [["new", "Newest"], ["old", "Oldest"], ["big", "Largest"], ["small", "Smallest"]];
const CAT_AMT = [["all", "All"], ["out", "Charges"], ["in", "Money in"]];
const optSheet = (title, k, opts, cur, clear = "") => openSheet(`${head(esc(title))}<div class="list">${opts.map(([v, l]) => `<button type="button" class="row opt-row${v === cur ? " on" : ""}" data-act="qset" data-k="${k}" data-v="${esc(v)}"${clear ? ` data-clear="${clear}"` : ""} aria-pressed="${v === cur}"><div class="main"><div class="t">${esc(l)}</div></div>${v === cur ? `<span aria-hidden="true">✓</span>` : ""}</button>`).join("")}</div>`);
function catRange(r) {
  if (!r || (!r.month && !r.from && !r.to)) return "All dates";
  const [a, b] = r.month ? [r.month + "-01", lastDay(r.month)] : [r.from, r.to];
  const y = (x) => x && x.slice(0, 4) !== state.today.slice(0, 4);
  return `${a ? fmt.date(a, { short: !y(a), year: y(a) }) : "…"} – ${b ? fmt.date(b, { short: !y(b), year: y(b) }) : "…"}`;
}
const lastDay = (m) => { const d = new Date(+m.slice(0, 4), +m.slice(5, 7), 0); return `${m}-${String(d.getDate()).padStart(2, "0")}`; };
async function category(q) {
  if (!q.id) return `<div class="empty">No category chosen.</div>`;
  const qs = new URLSearchParams(Object.entries(q).filter(([k, v]) => v && ["month", "period", "from", "to", "account", "amount", "sort"].includes(k))).toString();
  const [d, bars] = await Promise.all([get(`/api/category/${encodeURIComponent(q.id)}${qs ? "?" + qs : ""}`), q.month ? null : getBars(getPeriod(q))]);
  state.catPage = d;
  const n = d.node, sel = q.month || null;
  const stats = d.stats;
  const shown = sel ? (d.monthly.find((m) => m.month === sel) || { cents: 0 }).cents : n.this_month_cents;
  const roleLabel = CATS.roles.find((r) => r.id === n.role)?.label || n.role;
  const kb = (k) => bars && bars.nodes[k.id];
  const kids = d.kids.length ? `<div class="list">${bars ? cbLegend(bars, { info: false }) : ""}${d.kids.map((k) => kb(k) ? lrow({ cls: "cbrow", attrs: `data-href="#/category?id=${encodeURIComponent(k.id)}" ${teachAttrs("category", k.id)}`, lead: catTile(k.id), t: esc(k.label), extra: cbars(kb(k), catColor(k.id)) + dueLine(kb(k)), chev: false })
    : lrow({ attrs: `data-href="#/category?id=${encodeURIComponent(k.id)}${sel ? "&month=" + sel : ""}" ${teachAttrs("category", k.id)}`, lead: catTile(k.id), t: esc(k.label), s: k.typical_cents != null ? "typical " + esc(money0(k.typical_cents)) : k.typical_months + " months of data", amt: esc(money0(sel ? k.month_cents : k.all_time_cents)), chev: false })).join("")}${sel && d.own_cents ? lrow({ t: `${esc(n.label)} itself`, s: "not in a subcategory", amt: esc(money0(d.own_cents)), chev: false }) : ""}</div>` : "";
  const top = d.top_merchants.length ? `<div class="list">${d.top_merchants.map((m) => lrow({ attrs: `data-href="#/merchant?key=${encodeURIComponent(m.merchant_key)}" ${teachAttrs("merchant", m.merchant_key)}`, lead: avatar(m.merchant, m.merchant_key, "sm"), eb: esc(CATS.label[m.category] || m.category), t: esc(m.merchant), s: `${m.count}×`, amt: esc(money0(m.cents)) })).join("")}</div>` : "";
  const typ = n.typical_cents;
  const parent = d.ancestors.length > 1 ? d.ancestors[d.ancestors.length - 2] : null;
  const backHref = parent ? `#/category?id=${encodeURIComponent(parent.id)}` : "#/spending";
  const acctName = d.account ? ((d.accounts.find((a) => a.account_id === d.account) || {}).name || "1 account") : "All";
  const cell = (k, label, value, sheet) => `<button type="button" class="fcell" data-act="cat-filter" data-sheet-k="${sheet}" data-k="${k}"><span>${label}</span><b>${esc(value)}</b></button>`;
  const f = d.foot, more = d.transactions_total > d.transactions.length;
  const html = `${band(`${catTile(n.id, "sm")}<span>${esc(n.label)}</span>`, { nav: true, flat: true, cls: "wnav", left: `<a class="nav-back" href="${esc(backHref)}" aria-label="${esc("Back to " + (parent ? parent.label : "Spending"))}">${icon("chev-l")}</a>`,
      extra: `<div class="frow" role="group" aria-label="Filters">${cell("dates", "Dates", catRange(d.range), "dates")}${cell("amount", "Amounts", (CAT_AMT.find(([v]) => v === d.amount) || CAT_AMT[0])[1], "amount")}${cell("account", "Accounts", acctName, "account")}</div>` })}
    ${eyebrowRow("Transactions", `<button type="button" class="sortchip" data-act="cat-filter" data-sheet-k="sort" aria-label="${esc("Sort: " + (CAT_SORT.find(([v]) => v === d.sort) || CAT_SORT[0])[1])}">${esc((CAT_SORT.find(([v]) => v === d.sort) || CAT_SORT[0])[1])}<span aria-hidden="true">⌄</span></button>`)}
    ${d.transactions.length ? `<div class="txl catrows"><div class="list">${d.transactions.map((t) => txRow(t, { date: true })).join("")}</div></div>` : `<div class="empty">Nothing ${d.range && (d.range.month || d.range.from) ? "in these dates" : "here"}.</div>`}
    ${f.count ? `<div class="tfoot" data-foot><span>${nOf(f.count, "transaction", "transactions")}${more ? ` · newest ${d.transactions.length} shown` : ""}</span><b>${esc(fmt.money(f.spent_cents, { cents: true }))}${f.income_cents ? ` · <span class="pos">${esc(fmt.money(f.income_cents, { cents: true, plus: true }))}</span> income` : ""}</b></div>` : ""}
    ${more ? `<div class="more"><a class="btn outline" href="#/transactions?${esc(new URLSearchParams({ category: n.id, ...(d.range.month ? { month: d.range.month } : {}), ...(d.range.from ? { from: d.range.from } : {}), ...(d.range.to ? { to: d.range.to } : {}), ...(d.account ? { account: d.account } : {}) }).toString())}">All ${d.transactions_total}</a></div>` : ""}
    <div class="card list quiet-list cat-more">
      ${disc("Per month", `${sel ? esc(fmt.month(sel)) : "This month"} ${esc(money0(shown))}${typ != null ? " · typical " + esc(money0(typ)) : ""}`, `<div class="hero-card cat-hero"><div class="hero-label"><span>${sel ? esc(fmt.month(sel)) : "This month"}</span>${info("How it's figured", [`${roleLabel}.`, d.basis.typical + "; tap a bar for that month."])}</div>
        <div class="hero">${esc(money0(shown))}</div>
        ${sel ? `<div class="hero-sub"><a class="pos" href="#/category?id=${encodeURIComponent(n.id)}">All months</a></div>` : typ ? meter(shown, Math.max(shown, typ), { ticks: [typ], cls: shown > typ ? "warn" : "", color: catColor(n.id), label: `${fmt.money(shown)} against a typical ${fmt.money(typ)}` }) : ""}
        ${monthBars(d.monthly, { typical: typ, current: state.today.slice(0, 7), selected: sel, label: `${n.label} per month` })}
        ${teachChip("category", n.id)}</div>
        <div class="kpis">
          ${kpi("Typical", typ != null ? esc(money0(typ)) : "—", { k: "typical", sub: typ != null ? "" : "not known yet" })}
          ${kpi("This year", esc(money0(stats.this_year_cents)), { k: "year" })}
          ${kpi("All time", esc(money0(stats.all_time_cents)), { k: "all" })}
          ${kpi("Charges", String(stats.count), { k: "count" })}
        </div>`, !!q.open, ["chart", catColor(n.id)])}
      ${kids ? disc("Split", `${d.kids.length} subcategories${bars ? " · " + PERIOD_NOUN[bars.period] : ""}`, kids, false, ["chart", "var(--c-utilities)"]) : ""}
      ${top ? disc("Top merchants", `${d.top_merchants.length}`, top, false, ["bag", "var(--c-shopping)"]) : ""}
      ${disc("More", "rename, move, plan", `<div class="kv"><span>Last full month</span><span>${n.last_full_cents != null ? esc(money0(n.last_full_cents)) : "—"}</span></div><div class="btn-row"><button class="btn" data-sheet="node-edit" data-id="${esc(n.id)}">Rename or move</button><button class="btn" data-sheet="category" data-cat="${esc(n.id)}" data-month="${state.today.slice(0, 7)}">Plan amount</button></div>`, false, ["tag", "var(--c-personal)"])}
    </div>`;
  remember("category", html);
  return html;
}
function catFilterSheet(k) {
  const d = state.catPage; if (!d) return;
  if (k === "sort") return optSheet("Sort", "sort", CAT_SORT, d.sort);
  if (k === "amount") return optSheet("Amounts", "amount", CAT_AMT, d.amount);
  if (k === "account") return optSheet("Accounts", "account", [["", "All accounts"], ...d.accounts.map((a) => [a.account_id, a.name])], d.account || "");
  const months = d.monthly.filter((m) => m.cents).map((m) => m.month).reverse().slice(0, 12);
  const cur = d.range.month || (d.range.period ? "p:" + d.range.period : d.range.from || d.range.to ? "range" : "");
  const opts = [...(d.range.period ? [["p:" + d.range.period, PERIOD_NOUN[d.range.period][0].toUpperCase() + PERIOD_NOUN[d.range.period].slice(1)]] : []),
    ...(d.range.from && !d.range.period ? [["range", catRange(d.range)]] : []), ...months.map((m) => [m, fmt.month(m)]), ["", "All dates"]];
  return optSheet("Dates", "month", opts, cur, "period,from,to");
}

const FOLDERS = { list: null, at: 0 };
async function getFolders(force) {
  if (!force && FOLDERS.list && Date.now() - FOLDERS.at < 30000) return FOLDERS.list;
  const d = await get("/api/folders");
  FOLDERS.list = d.folders; FOLDERS.at = Date.now();
  return FOLDERS.list;
}
const folderDirty = () => { FOLDERS.list = null; };
function lensRow(folders, active) {
  if (!folders) return "";
  const seg = (href, label, on) => `<a href="${esc(href)}" class="${on ? "on" : ""}"${on ? ' aria-current="page"' : ""}>${esc(label)}</a>`;
  return `<nav class="lens" aria-label="Folders"><div class="lens-in">${seg("#/spending", "All", !active)}${folders.map((f) => seg(`#/folder?id=${encodeURIComponent(f.slug)}`, f.name, f.slug === active)).join("")}<button type="button" class="lens-new" data-act="f-new" aria-label="New folder">+</button></div></nav>`;
}
const FOLDER_KIND = { category: "Category", merchant: "Merchant", series: "Repeating", bill: "Bill", rule: "Rule", txn: "Charge" };
const nOf = (n, one, many) => `${n} ${n === 1 ? one : many}`;
function membersLine(ms) {
  return meta(ms.categories ? nOf(ms.categories, "category", "categories") : "", ms.merchants ? nOf(ms.merchants, "merchant", "merchants") : "",
    ms.series ? nOf(ms.series, "repeating", "repeating") : "", ms.bills ? nOf(ms.bills, "bill", "bills") : "", ms.rules ? nOf(ms.rules, "rule", "rules") : "",
    ms.added ? `${ms.added} added` : "", ms.left_out ? `${ms.left_out} left out` : "") || "nothing yet";
}
function folderInside(d) {
  const f = d.folder, slug = esc(f.slug), ro = f.archived;
  const member = (m) => `<div class="row fmember"><div class="main"><div class="eb">${esc(m.mode === "out" ? "Left out" : FOLDER_KIND[m.kind] || m.kind)}</div><div class="t">${esc(m.label)}</div>
    <div class="s">${esc(m.kind === "txn" ? m.detail : meta(m.detail, nOf(m.matches, "charge", "charges")))}</div></div>${ro ? "" : `<button type="button" class="fx" data-act="f-remove" data-slug="${slug}" data-kind="${esc(m.kind)}" data-ref="${esc(m.ref)}" aria-label="${esc((m.mode === "out" ? "Count again: " : "Remove ") + m.label)}">✕</button>`}</div>`;
  const sugg = (s) => `<div class="row fsugg" role="button" tabindex="0" data-act="f-add" data-slug="${slug}" data-kind="${esc(s.kind)}" data-ref="${esc(s.ref)}" aria-label="${esc("Add " + s.label)}">${monogram(s.label, "sm")}<div class="main"><div class="t">${esc(s.label)}</div>
    <div class="s">${esc(meta(nOf(s.count, "charge", "charges"), money0(s.cents)))}</div></div><span class="fplus" aria-hidden="true">+</span></div>`;
  const body = `<div class="list fmembers">${d.members.map(member).join("")}${ro ? "" : `<div class="row fadd" role="button" tabindex="0" data-act="f-add-cat" data-slug="${slug}">${tile("plus")}<div class="main"><div class="t">Add a category</div></div><span class="chev" aria-hidden="true">›</span></div>`}</div>
    ${!ro && d.suggestions.length ? `<div class="fsub">Suggested</div><div class="list">${d.suggestions.map(sugg).join("")}</div>` : ""}
    ${ro ? "" : `<div class="btn-row"><button type="button" class="btn" data-act="f-rename" data-slug="${slug}" data-name="${esc(f.name)}">Rename</button><button type="button" class="btn" data-act="f-archive" data-slug="${slug}">Archive</button></div>`}`;
  return `<div class="card list quiet-list fin">${disc("What's in it", esc(membersLine(f.members_summary)), body, d.empty === "no-matches", ["tag", "var(--c-personal)"])}</div>`;
}
async function folder(q) {
  if (!q.id) return `<div class="empty">No folder chosen.</div>`;
  const listP = getFolders(true).catch(() => null);
  let d;
  try { d = await get(`/api/folders/${encodeURIComponent(q.id)}${q.month ? "?month=" + encodeURIComponent(q.month) : ""}`); }
  catch (e) {
    if (e.message !== "no such folder") throw e;
    return `${band("Spending", { extra: lensRow(await listP, q.id) })}<div class="card"><div class="empty">No such folder</div></div>`;
  }
  state.folder = d;
  const list = await listP, f = d.folder, slug = f.slug;
  const lens = lensRow(list && list.some((x) => x.slug === slug) ? list : (list || []).concat([f]), slug);
  const sel = d.month, isCur = sel === d.current;
  const acts = `#/transactions?folder=${encodeURIComponent(slug)}&month=${sel}`;
  let body;
  if (d.empty === "no-members" && f.archived) {
    body = `<div class="card"><div class="empty">Archived, nothing in it</div></div>`;
  } else if (d.empty === "no-members") {
    body = actionCard(`data-act="f-add-cat" data-slug="${esc(slug)}"`, f.name, "Add what belongs here", "plus") + folderInside(d);
  } else if (d.empty === "no-matches") {
    body = `<div class="card hero-card"><div class="hero-label"><span>${isCur ? "This month" : esc(fmt.month(sel))}</span></div><div class="hero-none">No charges yet</div></div>${folderInside(d)}`;
  } else {
    const v = d.spend_cents, typ = d.typical_cents, row = d.months.find((m) => m.month === sel) || { count: 0 };
    const asof = `<span class="asof-chip" title="${esc("Bank data as of " + fmt.time(d.as_of))}"><i class="dot" aria-hidden="true"></i>as of ${esc(asofShort(d.as_of))}</span>`;
    const hero = `<div class="card hero-card fhero"><div class="hero-label"><span>${isCur ? "This month" : esc(fmt.month(sel))}</span>${asof}${info("How it's figured", [d.basis + ".", typ != null ? `Typical: ${d.typical_basis}.` : "Typical: needs two full months.", "Folders can share a charge, so they are never added together.", "Tap the figure for its charges."])}</div>
      <div class="hero-row"><a class="hero" href="${esc(acts)}" aria-label="${esc(fmt.money(v) + ": its charges")}">${esc(money0(v))}</a>${delta(d.delta_cents, { good: "down", title: "vs typical" })}</div>
      ${typ != null ? meter(v, Math.max(v, typ), { ticks: [typ], cls: v > typ ? "warn" : "", label: `${fmt.money(v)} against a typical ${fmt.money(typ)}` }) : ""}
      <div class="meter-ends"><span><b>${row.count}</b> ${row.count === 1 ? "charge" : "charges"}</span>${typ != null ? `<span>typical <b>${esc(money0(typ))}</b></span>` : ""}</div>
      ${!isCur ? `<div class="hero-sub"><a class="pos" href="#/folder?id=${encodeURIComponent(slug)}">This month</a></div>` : ""}</div>`;
    const bars = `<div class="card fbars"><div class="hero-label"><span>By month</span></div>${monthBars(d.months, { typical: typ, current: d.current, selected: q.month ? sel : null, label: `${f.name} per month` })}</div>`;
    const top = d.top_merchants.length ? `<h2 class="section">Top merchants</h2><div class="card list">${d.top_merchants.map((m) => lrow({ attrs: `data-href="#/merchant?key=${encodeURIComponent(m.merchant_key)}" ${teachAttrs("merchant", m.merchant_key)}`,
      lead: monogram(m.label, "sm"), eb: esc(m.eyebrow || ""), t: esc(m.label), s: nOf(m.count, "charge", "charges"), amt: esc(money0(m.cents)) })).join("")}</div>` : "";
    const nc = d.not_counted || { count: 0, kinds: {} };
    const kinds = Object.keys(nc.kinds || {}).map((k) => (k === "transfer" ? "transfers" : k)).join(", ");
    const notes = [nc.count ? `${nc.count} not counted${kinds ? ` (${kinds})` : ""}` : "", d.in_other_folders ? `${d.in_other_folders} also in other folders` : ""].filter(Boolean);
    const charges = `<h2 class="section">Charges${d.charges_total ? ` <a class="sec-link" href="${esc(acts)}">All ›</a>` : ""}</h2>
      ${d.charges.length ? txnList(d.charges.slice(0, 5), { byMerchant: true }) : `<div class="empty">Nothing in ${esc(fmt.month(sel))}.</div>`}
      ${notes.length ? `<p class="cap fnote">${esc(notes.join(" · "))}</p>` : ""}`;
    body = hero + bars + top + charges + folderInside(d);
  }
  const html = band("Spending", { extra: lens }) + body;
  remember("folder-" + slug, html);
  return html;
}
async function folderFb(body) {
  const r = await api("POST", "/api/feedback", { target: "folder", ...body });
  folderDirty();
  if (r.error && r.id == null) { toast(r.error); return null; }
  closeSheet();
  toast(r.summary || "Saved", { undo: r.id });
  return r;
}
const FOLDER_RECENT = store.get("mh-folder-recent", []);
function folderCsList(q, o) {
  const fs = o.folders, row = (f, hl) => `<button type="button" role="option" data-cat="${esc(f.slug)}" class="cs-row f-row"><span class="cs-txt"><span class="cs-l1"><span class="cs-t">${MHCatSearch.highlight(f.name, hl || [], esc)}</span></span></span></button>`;
  const bySlug = new Map(fs.map((f) => [f.slug, f]));
  if (!q.trim()) {
    const recent = FOLDER_RECENT.filter((s) => bySlug.has(s)).slice(0, 4);
    const size = (f) => Object.values(f.members_summary || {}).reduce((a, n) => a + n, 0);
    const most = fs.filter((f) => !recent.includes(f.slug)).sort((a, b) => size(b) - size(a) || a.sort - b.sort).slice(0, 6 - Math.min(recent.length, 2));
    const rest = fs.filter((f) => !recent.includes(f.slug) && !most.includes(f));
    let html = "";
    if (recent.length) html += csHead("Recent") + recent.map((s) => row(bySlug.get(s))).join("");
    if (most.length) html += csHead("Most used") + most.map((f) => row(f)).join("");
    if (rest.length) html += csHead("All") + rest.map((f) => row(f)).join("");
    return { html: html || `<div class="cs-none">No folders yet</div>`, first: null };
  }
  const ix = MHCatSearch.build(fs.map((f) => ({ id: f.slug, label: f.name, parent_id: null, depth: 0 })), {});
  const res = MHCatSearch.search(ix, q, { limit: 40 });
  const typed = q.trim().replace(/\s+/g, " ").slice(0, 40);
  const create = !res.exact && /[\p{L}\p{N}]/u.test(typed) ? `<button type="button" class="cs-row cs-new" data-cs-create><span class="cs-t">Create “${esc(typed)}”</span></button>` : "";
  if (res.results.length) return { html: res.results.map((r) => row(bySlug.get(r.id), r.hl)).join("") + create, first: res.results[0].id };
  return { html: `<div class="cs-none">No match</div>${create}`, first: null };
}
async function openFolderPicker(o) {
  const folders = FOLDERS.list || await getFolders(true);
  openSheet(`${head("Add to folder", o.sub ? esc(o.sub) : "")}`);
  const sheet = $("#sheet-root .sheet"); sheet.classList.add("picker");
  fitToViewport(sheet);
  const add = async (slug) => { const r = await folderFb({ action: "add", slug, kind: o.kind, ref: o.ref }); if (r) await route(); };
  mountCatSearch(sheet, { what: "folders", folders, list: folderCsList, create: true,
    remember: (slug) => { FOLDER_RECENT.splice(0, FOLDER_RECENT.length, slug, ...FOLDER_RECENT.filter((x) => x !== slug).slice(0, 5)); store.set("mh-folder-recent", FOLDER_RECENT); },
    onPick: add,
    onCreate: async (name) => {
      const r = await api("POST", "/api/feedback", { target: "folder", action: "create", name });
      folderDirty();
      if (r.error && r.id == null) { toast(r.error); return; }
      FOLDER_RECENT.unshift(r.folder.slug); store.set("mh-folder-recent", FOLDER_RECENT.slice(0, 6));
      await add(r.folder.slug);
    } });
}
function openFolderAdd(slug, name) {
  const have = new Set(state.folder && state.folder.folder.slug === slug ? state.folder.members.filter((m) => m.kind === "category").map((m) => m.ref) : []);
  openCatPicker({ title: `Add to ${name}`, sub: "a category and all under it", allow: (id) => !have.has(id),
    onPick: async (cat) => { const r = await folderFb({ action: "add", slug, kind: "category", ref: cat }); if (r) await route(); } });
}
function newFolderSheet() {
  openSheet(`${head("New folder")}<form id="f-new-form">${field("name", "Name", "", 'maxlength="40" required autocapitalize="words" enterkeyhint="next"')}
    <div class="btn-row"><button class="btn primary" type="submit">Next</button></div></form>`, (root) => {
    const inp = $("input[name=name]", root); inp.focus();
    $("#f-new-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = inp.value.trim(); if (!name) return;
      try {
        const r = await folderFb({ action: "create", name });
        if (!r) return;
        state.folder = null;
        location.hash = `#/folder?id=${encodeURIComponent(r.folder.slug)}`;
        openFolderAdd(r.folder.slug, r.folder.name);
      } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
    });
  });
}
function renameFolderSheet(slug, name) {
  openSheet(`${head("Rename")}<form id="f-rename-form">${field("name", "Name", name, 'maxlength="40" required autocapitalize="words"')}
    <div class="btn-row"><button class="btn primary" type="submit">Save</button></div></form>`, (root) => {
    $("#f-rename-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      const v = $("input[name=name]", root).value.trim(); if (!v) return;
      try { if (await folderFb({ action: "rename", slug, name: v })) await route(); } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
    });
  });
}

const ordinal = (n) => `${n}${["st", "nd", "rd"][((n + 90) % 100 - 10) % 10 - 1] || "th"}`;
async function merchant(q) {
  if (!q.key) return `<div class="empty">No merchant chosen.</div>`;
  const d = await get(`/api/merchant/${encodeURIComponent(q.key)}`);
  const s = d.series, b = d.bill, st = d.stats;
  const kindLabel = s ? ({ bill: "Bill", subscription: "Subscription", debt_payment: "Debt payment", income: "Income" }[s.kind] || "Recurring") : "Merchant";
  const sel = q.month || null;
  const list = sel ? d.transactions.filter((t) => t.date.startsWith(sel)) : d.transactions;
  const statusWord = s && s.status ? ({ keep: "keep", cancel: "cancel candidate", cancelled: "cancelled", notbill: "not a bill" }[s.status] || "") : "";
  const charts = [["monthly", "Monthly", monthBars(d.monthly, { typical: s ? s.typical_cents : null, current: state.today.slice(0, 7), selected: sel, label: `${d.merchant} per month` })]];
  const charges = d.charges.filter((c) => !c.pending).map((c) => ({ date: c.date, cents: Math.abs(c.amount_cents) }));
  if (charges.length >= 2) charts.push(["charge", "Per charge", dateLine(charges, { zero: true, dots: true, guides: s ? [{ value: s.typical_cents, label: "typical" }] : [], label: "Amount per charge" })]);
  if (d.on_time.length) {
    const n = (k) => d.on_time.filter((r) => r.status === k).length;
    charts.push(["ontime", "On time", `${onTimeChart(d.on_time)}<div class="legend week-legend"><span style="--c:var(--accent)"><b>${n("on time")}</b> on time</span><span style="--c:var(--amber)"><b>${n("late")}</b> late</span><span style="--c:var(--ink3)"><b>${n("early")}</b> early</span></div>`]);
  }
  const chartSeg = charts.length > 1 ? `<div class="seg small" role="tablist">${charts.map(([k, l], i) => `<button type="button" role="tab" class="${i ? "" : "on"}" data-act="chart-tab" data-k="${k}">${l}</button>`).join("")}</div>` : "";
  const chartPanes = charts.map(([k, , h], i) => `<div class="chart-pane" data-pane="${k}"${i ? " hidden" : ""}>${h}</div>`).join("");
  const isSeries = s && s.kind !== "income";
  const unconfirmed = !d.confirmed;
  const cadence = s ? meta(s.cadence, s.variable ? "amount varies" : "fixed amount", s.due_day ? `due around the ${ordinal(s.due_day)}` : "") : "";
  const next = s && s.next_expected && !["cancelled", "notbill"].includes(s.status) ? fmt.rel(s.next_expected) : "";
  const pc = s && s.price_change;
  const html = `${band(esc(d.meta.label || d.merchant), { back: back(isSeries ? "#/recurring" : "#/transactions", isSeries ? "Bills" : "Activity"), eyebrow: esc(kindLabel) })}
    <div class="card hero-card"><div class="hero-label">${pill(d.category, { path: true })}${statusWord ? `<span>· ${esc(statusWord)}</span>` : ""}${info("About " + (d.meta.label || d.merchant), [d.meta.what ? "Most likely: " + d.meta.what + "." : "", cadence ? cadence + "." : "", pc ? `Price changed: ${fmt.money(pc.from_cents)} → ${fmt.money(pc.to_cents)}.` : "", unconfirmed ? "Its category is a guess you haven't confirmed yet." : "", st.basis])}</div>
      ${s ? `<div class="hero">${esc(fmt.money(s.kind === "income" ? s.typical_cents : -s.typical_cents, { plus: true }))}<span class="unit"> typical</span></div>` : `<div class="hero">${esc(money0(st.all_time_cents))}<span class="unit"> all time</span></div>`}
      ${s ? `<div class="hero-sub">${esc(s.cadence)}${next ? ` · next ${esc(next)}` : ""}${s.late ? ` · <span class="warn">late</span>` : ""}${pc ? delta(pc.to_cents - pc.from_cents, { good: "down", exact: true, title: `price was ${fmt.money(pc.from_cents)}` }) : ""}</div>` : ""}
      ${chartSeg}${chartPanes}
      ${teachChip(isSeries ? "series" : "merchant", isSeries ? s.series_key : d.merchant_key, unconfirmed ? { confirm: `Yes, ${CATS.label[d.category] || d.category}`, confirmTarget: "merchant", confirmId: d.merchant_key } : {})}</div>
    <div class="kpis">
      ${kpi("This year", esc(money0(st.this_year_cents)), { k: "year" })}
      ${kpi("All time", esc(money0(st.all_time_cents)), { k: "all" })}
      ${kpi("Average", esc(fmt.money(st.avg_cents)), { k: "avg" })}
      ${kpi("Charges", String(st.count), { k: "count" })}
    </div>
    <div class="card list quiet-list">
      ${disc("Stats and basis", "min, max, bank text", `<div class="kv"><span>Min · max</span><span>${esc(fmt.money(st.min_cents))} · ${esc(fmt.money(st.max_cents))}</span></div>${cadence ? `<div class="kv"><span>Pattern</span><span>${esc(cadence)}</span></div>` : ""}${pc ? `<div class="kv"><span>Price changed</span><span>${esc(fmt.money(pc.from_cents))} → ${esc(fmt.money(pc.to_cents))}</span></div>` : ""}${b ? `<div class="kv"><span>On your list as</span><span>${esc(b.label)}</span></div>${b.amount_cents ? `<div class="kv"><span>List amount</span><span>${esc(pricedAmount(b.amount_cents))}${b.due_day ? ` · day ${b.due_day}` : ""}</span></div>` : ""}${b.note_auto ? `<p class="cap basis">${esc(b.note_auto)}</p>` : ""}` : ""}${basisLine(st.basis)}${basisLine(d.basis.monthly)}${d.raw_names && d.raw_names.length ? `<p class="cap basis">Bank text: ${d.raw_names.map(esc).join(" · ")}</p>` : ""}`, false, ["info", "var(--c-utilities)"])}
      ${disc("Rename or re-file", "", `<div class="btn-row"><button class="btn" data-sheet="merchant-edit" data-key="${esc(d.merchant_key)}">Rename / re-file</button>${s && (s.kind === "subscription" || s.kind === "bill") ? `<button class="btn" data-sheet="series" data-key="${esc(s.series_key)}">Keep / cancel</button>` : ""}</div>`, false, ["tag", "var(--c-personal)"])}
    </div>
    <h2 class="section">Transactions${sel ? ` <a class="pos sec-link" href="#/merchant?key=${encodeURIComponent(d.merchant_key)}">All ›</a>` : ""}</h2>
    ${list.length ? txnList(list, { merchant: true }) : `<div class="empty">Nothing in ${esc(fmt.month(sel))}.</div>`}
    ${d.transactions_total > d.transactions.length ? `<div class="more"><a class="btn" href="#/transactions?merchant=${encodeURIComponent(d.merchant_key)}">All ${d.transactions_total}</a></div>` : ""}`;
  remember("merchant", html);
  return html;
}

async function bills(q) {
  if (q.view === "paychecks") return paychecksView(q);
  if (q.view === "calendar") return recurringCalendar(q);
  const view = ["list", "cancel"].includes(q.view) ? q.view : q.view === "all" || q.view === "subs" ? "all" : "upcoming";
  const d = await get("/api/recurring");
  const S = d.series, sum = d.summary;
  const statusWord = (r) => ({ keep: "keep", cancel: "cancel candidate", cancelled: "cancelled", notbill: "not a bill" }[r.status] || "");
  const joinedDate = (date, options = {}) => fmt.date(date, options).replaceAll(" ", "\u00a0");
  const trialNote = (n) => n ? `<span class="trial-note">${esc(n.trial_ends_on ? n.note.replace(fmt.date(n.trial_ends_on), joinedDate(n.trial_ends_on)) : n.note)}</span>` : "";
  const trialNext = (trial, next) => !next ? "" : trial?.trial_ends_on > state.today
    ? (next === trial.trial_ends_on ? "" : `first charge ${joinedDate(next, { short: true })}`)
    : fmt.rel(next).replaceAll(" ", "\u00a0");
  const row = (r) => lrow({ attrs: `data-href="#/merchant?key=${encodeURIComponent(r.merchant_key)}" ${teachAttrs("series", r.series_key)}`, lead: avatar(r.merchant, r.merchant_key, "sm"), eb: esc(CATS.label[r.category] || r.category), t: esc(r.merchant),
    s: meta(trialNote(r.keyed_bill_id && (d.trial_notes || {})[r.keyed_bill_id]), r.late ? `<span class="warn">late</span>` : "", esc(r.next_expected && !["cancelled", "notbill"].includes(r.status) ? trialNext((d.trial_notes || {})[r.keyed_bill_id], r.next_expected) : "last " + fmt.date(r.last_seen, { short: true })), r.kind === "subscription" ? `${esc(money0(r.yearly_cents))}/yr` : esc(r.cadence), r.variable && !r.keyed_bill_id ? "varies" : "", statusWord(r),
      r.ends_on && !r.ended ? `ends ${esc(fmt.date(r.ends_on, { short: true }))}` : "", r.keyed_bill_id ? "keyed" : ""),
    amt: (() => { const txt = `${r.variable ? estMark("amount varies") : ""}${esc(fmt.money(r.kind === "income" ? r.typical_cents : -r.typical_cents, { plus: true }))}`;
      return forecast(r) && r.next_orig_date ? editIn({ key: r.series_key, label: r.merchant, date: r.next_expected, orig_date: r.next_orig_date, amount_cents: r.next_cents ?? r.typical_cents, uncertain: r.uncertain }, txt) : txt; })(),
    amtCls: r.kind === "income" ? "pos" : "" });
  const keyedRow = (k) => {
    const hasPrice = d.bills.find((b) => b.id === k.bill_id)?.amount_cents != null;
    return lrow({ attrs: `data-sheet="bill-edit" data-id="${k.bill_id}" ${teachAttrs("bill", k.bill_id)}`, lead: avatar(k.merchant, k.merchant_key, "sm"),
    eb: meta("Added by you"), t: esc(k.merchant),
    s: meta(trialNote(k.trial), k.late ? `<span class="warn">late</span>` : "", k.next_expected ? esc(trialNext(k.trial, k.next_expected)) : k.ended ? "ended" : "", k.kind === "subscription" && hasPrice ? `${esc(money0(k.yearly_cents))}/yr` : esc(k.cadence),
      k.ends_on && !k.ended ? `ends ${esc(fmt.date(k.ends_on, { short: true }))}` : ""),
    amt: hasPrice ? `${k.estimate ? estMark(k.basis) : ""}${esc(fmt.money(-k.typical_cents))}` : 'Unavailable', amtCls: hasPrice ? "" : "unavailable" });
  };
  const sug = d.suggested || [];
  const csubRow = (r) => `<div class="row csub" data-csub="${r.id}"><div class="main"><div class="eb">${meta(esc(r.cadence))}</div><div class="t">${esc(r.label)}</div>
      ${r.trial ? `<div class="s"><span class="trial-note">${r.trial_converted ? "Free trial, converted" : "Free trial"}</span></div>` : ""}
      <div class="s">${meta(r.next_date ? "next " + esc(fmt.date(r.next_date, { short: true })) : "", r.ends_on ? "ends " + esc(fmt.date(r.ends_on, { short: true })) : "", r.category ? esc(CATS.label[r.category] || "") : "")}</div>
      ${r.basis ? `<div class="s cap">${esc(r.basis)}${r.price_source ? " · price " + esc(r.price_source) : ""}</div>` : ""}
      ${r.trial ? `<label class="csub-tend"><span>${r.trial_converted ? "Trial ended" : "Trial ends"}</span><input type="date" data-tend value="${esc(r.trial_ends_on || "")}" aria-label="${esc(r.label)}: the day the free trial ends"></label>` : ""}
      <div class="csub-ctl"><label class="csub-amt"><span aria-hidden="true">$</span><input type="text" inputmode="decimal" data-amt value="${r.amount_cents ? esc((r.amount_cents / 100).toFixed(2)) : ""}" placeholder="type it" aria-label="${esc(r.label)}: amount"></label>
      <button type="button" class="yn ok" data-yn="1" aria-pressed="false" aria-label="${esc(r.label)}: yes, I pay it">✓</button><button type="button" class="yn no" data-yn="0" aria-pressed="false" aria-label="${esc(r.label)}: no">✗</button></div></div></div>`;
  const confirmCard = sug.length ? `<div class="card confirm-subs" data-confirm-subs><div class="hero-label"><span>Confirm subscriptions</span>${info("Confirm subscriptions", ["Proposed from your bank charges, receipts and what you've told me. Nothing here counts until you ✓ it.", "✓ the plans you pay (fix the amount if it's off), ✗ the ones that aren't yours. Rows you leave stay here for later.", "A confirmed plan feeds the bills calendar, safe to spend, Spend's bars and Ron's data; a cancelled one stops after its end date."])}</div>
      <p class="cap">${sug.length} suggested · ✓ or ✗ each, then Save</p><div class="list">${sug.map(csubRow).join("")}</div>
      <div class="btn-row"><button type="button" class="btn primary" data-act="subs-save">Save</button><button type="button" class="btn" data-act="subs-all">✓ all</button></div></div>` : "";
  const forecast = (r) => r.active && r.next_expected && !["cancelled", "notbill"].includes(r.status);
  const days = (iso) => Math.round((new Date(iso.slice(0, 10) + "T12:00:00") - new Date(state.today + "T12:00:00")) / 86400000);
  const sumOf = (xs) => xs.reduce((a, u) => a + u.amount_cents, 0);
  const notes = d.trial_notes || {}, running = (t) => t && t.trial_ends_on > state.today;
  const pend = [...(d.keyed || []).filter((k) => k.kind === "subscription" && !k.ended && running(k.trial)),
    ...S.filter((r) => r.kind === "subscription" && r.active && r.counted && r.keyed_bill_id && running(notes[r.keyed_bill_id]))];
  const pendYr = pend.reduce((a, r) => a + r.yearly_cents, 0);
  const unknownSubs = Math.max(0, (sum.unknown_subs_count || 0) - pend.filter(r => r.yearly_cents == null).length);
  const subsYr = sum.subs_yearly_cents - pendYr, subsMo = Math.floor(subsYr / 12), subsN = sum.subs_count - pend.length;
  const trialLine = pend.length ? `+${esc(knownTotal(Math.round(pendYr / 12), pend.filter(r => r.yearly_cents == null).length))} a month if ${pend.length} trial${pend.length > 1 ? "s convert" : " converts"}` : "";
  if (view === "cancel") {
    const candidates = S.filter((r) => (r.status === "cancel" || r.cancel_intent) && !["cancelled", "notbill", "dismiss"].includes(r.status) && r.active && r.counted && r.kind === "subscription" && !r.ended);
    const manual = (d.keyed || []).filter((r) => r.cancel_intent && r.kind === "subscription" && !r.ended);
    const candidateRow = (r, manual) => lrow({ attrs: `data-sheet="cancel-detail" data-key="${esc(manual ? "" : r.series_key)}" data-id="${manual ? r.bill_id : ""}"`, lead: avatar(r.merchant, r.merchant_key, "sm"), t: esc(r.merchant), s: `<span class="candidate-date">${r.trial?.trial_ends_on ? "Trial ends " + esc(fmt.date(r.trial.trial_ends_on, { short: true })) : r.next_expected ? "Charges " + esc(fmt.date(r.next_expected, { short: true })) : "No next date"}</span>${r.yearly_cents == null ? "" : " · " + esc(money0(r.yearly_cents)) + "/yr"}`, amt: esc(r.typical_cents == null ? "Unavailable" : pricedAmount(r.typical_cents)), amtCls: r.typical_cents == null ? "unavailable" : "" });
    const yearly = [...candidates, ...manual].reduce((sum, r) => sum + r.yearly_cents, 0);
    return band("Cancel candidates", { back: back("#/recurring?view=all", "Bills"), flat: true }) + `<section class="cancel-intro"><p class="cap">Cancel with the provider, then record it here.</p><p class="cap">Estimated annual cost · ${esc(knownTotal(yearly, [...candidates, ...manual].filter(r => r.yearly_cents == null).length))}</p></section><section class="card list">${candidates.length || manual.length ? candidates.map(r => candidateRow(r, false)).join("") + manual.map(r => candidateRow(r, true)).join("") : '<div class="empty">No cancel candidates<p class="cap">Flag a subscription from Recurring to keep it on this list.</p><a class="btn" href="#/recurring?view=all">View all recurring</a></div>'}</section>`;
  }
  let body;
  if (view === "upcoming") {
    const ups = (d.upcoming || []).filter((u) => u.date >= state.today || u.late);
    const soon = ups.filter((u) => u.late || days(u.date) <= 7).sort((a, b) => (b.late ? 1 : 0) - (a.late ? 1 : 0) || a.date.localeCompare(b.date));
    const wk = soon.filter((u) => !u.late);
    const laterAll = ups.filter((u) => !u.late && days(u.date) > 7), later = q.more ? laterAll : laterAll.slice(0, 6);
    const cut = laterAll.length ? (() => { const x = new Date(laterAll[0].date.slice(0, 7) + "-01T12:00:00"); x.setMonth(x.getMonth() + 1); x.setDate(0); return `${laterAll[0].date.slice(0, 7)}-${String(x.getDate()).padStart(2, "0")}`; })() : null;
    const inDays = (n) => n === 0 ? "today" : n === 1 ? "tomorrow" : `in\u00a0${n}\u00a0days`;
    const agoDays = (n) => n === 0 ? "today" : n === 1 ? "yesterday" : `${n} days ago`;
    const upRow = (u) => `<div class="row rec-row" ${u.series_key ? `data-href="#/merchant?key=${encodeURIComponent(u.merchant_key)}" ${teachAttrs("series", u.series_key)}` : `data-sheet="bill-edit" data-id="${u.bill_id}" ${teachAttrs("bill", u.bill_id)}`}>${avatar(u.merchant, u.merchant_key, "sm")}
      <div class="main"><div class="t">${esc(u.merchant)}</div><div class="s">${meta(trialNote(u.trial), u.late ? `<span class="warn">late</span>` : esc(u.trial?.trial_ends_on && u.trial.trial_ends_on !== u.date ? `first charge ${joinedDate(u.date, { short: true })} (${inDays(days(u.date))})` : inDays(days(u.date))))}</div></div>
      ${editAmt({ ...u, label: u.merchant }, `${u.amount_cents != null && (u.estimate || u.variable) ? estMark(u.basis || "amount varies") : ""}${esc(u.amount_cents == null ? "Unavailable" : pricedAmount(u.amount_cents))}`)}${kebab(u.series_key ? "series" : "bill", u.series_key || u.bill_id, u.merchant)}</div>`;
    const pay = d.paydays && d.paydays.next;
    // A 7-day agenda: each day that has a charge, then its bills (the Calendar tab keeps the calendar).
    const byDay = []; for (const u of soon) { const k = u.late ? "late" : u.date; const g = byDay.find((x) => x.k === k); g ? g.list.push(u) : byDay.push({ k, list: [u] }); }
    const dayName = (k) => k === "late" ? "Late" : `${days(k) === 0 ? "Today · " : days(k) === 1 ? "Tomorrow · " : ""}${fmt.date(k)}`;
    const agenda = byDay.length ? byDay.map((g) => `<h3 class="ag-day" data-day="${g.k}">${esc(dayName(g.k))}${g.k === pay ? ' <span class="ag-pay">payday</span>' : ""}</h3>${g.list.map(upRow).join("")}`).join("")
      : '<div class="empty">Nothing in the next 7 days</div>';
    const coming = `<section class="card coming" data-k="coming"><h2 class="t-headline">Next 7 days</h2>
      <p class="coming-sub" data-k="coming-line">${wk.length} recurring charge${wk.length === 1 ? "" : "s"} for ${esc(scheduledTotal(wk))} in the next 7 days</p>
      <div class="list agenda" data-k="soon">${agenda}</div>
      <button type="button" class="coming-pay" data-sheet="paydays" data-k="payday">${pay ? `${d.paydays.source === "calendar" ? estMark(d.paydays.basis) : ""}Payday <b>${esc(fmt.date(pay))}</b>` : "Payday not found yet"}</button></section>`;
    const addedBills = d.bills.filter(b => !b.matched && b.active !== false && !b.ended && b.kind !== "subscription");
    const billsGap = addedBills.length ? `<p class="stats-foot t-caption" data-k="bills-gap">Bank bills and subscriptions only: ${addedBills.length} bill${addedBills.length === 1 ? " you added isn't" : "s you added aren't"} counted${sum.unknown_bills_count ? ` · ${sum.unknown_bills_count} without an amount` : ""}</p>` : "";
    const stat = (k, label, mo, yr, extra = "", unknown = 0) => `<button type="button" class="stat" data-nav="recurring" data-q-view="all" data-k="${k}"><span class="t-caption">${label}</span><b class="stat-mo">${mo == null ? "Unavailable" : esc(fmt.money(mo, { cents: true })) + (unknown ? " known" : "")}</b><span class="t-caption">${unknown ? `${unknown} amount${unknown === 1 ? "" : "s"} unavailable · ` : ""}${yr == null ? "Yearly total unavailable" : esc(fmt.money(yr, { cents: true })) + (unknown ? " known" : "") + " a year"}</span>${extra}</button>`;
    const eachTotal = unknownSubs ? "" : sumLine(`<span data-k="each-month">${esc(fmt.money(sum.bills_monthly_cents + subsMo, { cents: true }))} a month</span>`, `<span data-k="each-year">${esc(fmt.money(sum.bills_yearly_cents + subsYr, { cents: true }))} a year</span>`);
    const each = `${eyebrowRow("Each month", eachTotal)}
      <section class="card stats">${stat("bills-month", "Bills seen in bank", sum.bills_monthly_cents, sum.bills_yearly_cents)}${stat("subs", `Subscriptions · ${subsN}`, subsMo, subsYr, trialLine ? `<span class="t-caption trial-plus" data-k="trial-plus">${trialLine}</span>` : "", unknownSubs)}${billsGap}</section>`;
    const recent = d.recent_charges || [];
    body = `${coming}${each}
      ${laterAll.length ? `${eyebrowRow("Coming later", sumLine(`<span data-k="later-total">${esc(scheduledTotal(laterAll.filter((u) => u.date <= cut)))} more by ${esc(fmt.date(cut, { short: true }))}</span>`))}
      <section class="card list" data-k="later">${later.map(upRow).join("")}${laterAll.length > later.length ? `<button type="button" class="btn outline see-more" data-nav="recurring" data-q-more="1">See more</button>` : ""}</section>` : ""}
      ${recent.length ? `${eyebrowRow("Recent charges", sumLine(`<span data-k="recent-total">${esc(money0(sumOf(recent)))} last 7 days</span>`))}
      <section class="card list" data-k="recent">${recent.map((x) => `<div class="row rec-row" data-sheet="txn" data-id="${esc(x.txn_id)}" ${teachAttrs("txn", x.txn_id)}>${avatar(x.merchant, x.merchant_key, "sm")}
        <div class="main"><div class="t">${esc(x.merchant)}</div><div class="s">${esc(agoDays(-days(x.date)))}</div></div><div class="amt">${esc(fmt.money(x.amount_cents, { cents: true }))}</div>${kebab("txn", x.txn_id, x.merchant)}</div>`).join("")}</section>` : ""}`;
  } else if (view === "list") {
    const rows = d.bills.map((b) => {
      const amount = b.matched ? b.real_amount_cents : b.amount_cents;
      const differs = b.matched && b.amount_cents && Math.abs(b.amount_cents - b.real_amount_cents) > 300;
      const note = b.note_auto || "", moved = /^moved/.test(note);
      const dayMoved = b.matched && b.due_day && b.real_due_day && /your list says day/.test(note);
      const day = dayMoved ? `<span class="warn" title="${esc(note)}">day ${b.due_day} → ${b.real_due_day}</span>` : `day ${b.real_due_day ?? "?"}`;
      const stmt = b.statement_line ? esc(b.statement_line) : "";
      return lrow({ attrs: `${b.matched ? `data-href="#/merchant?key=${encodeURIComponent(b.merchant_key)}"` : `data-sheet="bill-edit" data-id="${b.id}"`} ${b.matched ? teachAttrs("series", b.series_key) : teachAttrs("bill", b.id)}`,
        lead: b.matched ? monogram(b.label, "sm") : tile("receipt", "var(--amber)"), eb: b.matched ? esc(b.merchant) : "not seen",
        t: esc(b.label), s: b.matched ? meta(moved ? `<span class="warn" title="${esc(note)}">moved</span>` : "", differs ? `<span class="${/amount differs/.test(note) ? "warn" : ""}">list ${esc(pricedAmount(b.amount_cents))}</span>` : "", day, b.real_variable ? "varies" : "", stmt) : meta("estimate", b.due_day ? "day " + b.due_day : "no day", stmt),
        amt: amount == null ? '<span class="cap">Amount unavailable</span>' : `${!b.matched && b.amount_cents ? estMark(b.basis) : ""}${esc(fmt.money(-amount))}` });
    }).join("");
    body = `<div class="card hero-card"><div class="hero-label"><span>Found in the bank</span>${info("Your list vs the bank", ["Each bill on your list is matched to the bank's recurring charges: the real due day and amount, and any difference.", "A bill the bank data doesn't show is an estimate (hatched).", "Recurring charges that aren't on your list wait under Check these."])}</div>
      <div class="hero">${sum.matched}<span class="unit"> of ${sum.listed}</span></div>
      <div class="split" role="img" aria-label="${sum.matched} found, ${sum.manual} not seen"><i class="c1" style="flex:${sum.matched} 1 0"></i>${sum.manual ? `<i class="bills-est" style="flex:${sum.manual} 1 0"></i>` : ""}</div>
      <div class="legend" data-legend="list"><span style="--c:var(--accent)"><b>${sum.matched}</b> found</span><span class="hatch" style="--c:var(--amber)"><b>${sum.manual}</b> not seen</span>${sum.unlisted ? `<span style="--c:var(--ink3)"><b>${sum.unlisted}</b> not listed</span>` : ""}</div></div>
      <div class="card list billlist">${rows || '<div class="row"><div class="sub">No list yet. Add the bills you pay here.</div></div>'}</div>
      ${sum.unlisted ? `<div class="card list quiet-list">${disc("Not on your list", `${sum.unlisted} to confirm`, `<div class="list">${S.filter((r) => r.active && r.kind !== "income" && !d.bills.some((b) => b.series_key === r.series_key)).map(row).join("")}</div>`)}</div>` : ""}
      <div class="btn-row"><button class="btn" data-sheet="bill-edit" data-id="">Add a bill</button><a class="btn" href="#/checks">Check these</a></div>`;
  } else {
    const ks = (d.keyed || []).filter((k) => k.kind === "subscription");
    const anyRow = (r) => r.keyed ? keyedRow(r) : row(r);
    const live = (r) => r.active && !["cancelled", "notbill"].includes(r.status) && !r.ended;
    const subs = [...S.filter((r) => r.kind === "subscription" && live(r)), ...ks.filter((k) => !k.ended)].sort((a, b) => b.yearly_cents - a.yearly_cents);
    const gone = [...S.filter((r) => !live(r)), ...ks.filter((k) => k.ended)];
    const moOf = (xs) => Math.floor(xs.reduce((a, r) => a + r.yearly_cents, 0) / 12);
    const subsInfo = info("Subscriptions", ["Active recurring charges with a steady amount, grouped by merchant, and the plans you keyed in.", "A free trial still running isn't counted until it converts.", "Long-press one (or ⋮) to mark it keep, a cancel candidate or cancelled. Cancelling happens at the merchant; this app only keeps the list."]);
    const subsHead = eyebrowRow("Subscriptions", `<span class="eb-r">${sumLine(`<span data-k="subs-count">${subsN}${pend.length ? ` + ${pend.length} trial${pend.length > 1 ? "s" : ""}` : ""}</span>`, `<span data-k="subs-month">${esc(knownTotal(subsMo, unknownSubs))} a month</span>`)}${subsInfo}</span>`);
    const cancelRow = spRow({ href: "#/recurring?view=cancel", attrs: 'data-k="subs-cancel"', cls: "cancel-entry", ic: "scissors", t: "Cancel candidates", s: `${sum.cancel_count} flagged${sum.unknown_cancel_count ? ` · ${sum.unknown_cancel_count} amount${sum.unknown_cancel_count === 1 ? "" : "s"} unavailable` : ""}`, amt: `${esc(sum.cancel_count === sum.unknown_cancel_count && sum.cancel_count ? "Unavailable" : fmt.money(sum.cancel_yearly_cents, { cents: true }))}<small>a year</small>` });
    const kinds = [["bill", "Bills"], ["debt_payment", "Debt payments"], ["income", "Income"]].map(([k, l]) => {
      const items = S.filter((r) => r.kind === k && live(r));
      return items.length ? `${eyebrowRow(l, sumLine(`${items.length}`, `<span data-k="${k}-month">${k === "income" ? "+" : ""}${esc(money0(moOf(items)))} a month</span>`))}<section class="card list" data-k="${k}">${items.map(row).join("")}</section>` : "";
    }).join("");
    body = `${confirmCard}
      ${subsHead}<section class="card list" data-k="subscriptions">${subs.length ? subs.map(anyRow).join("") : '<div class="empty">No subscriptions found yet</div>'}${cancelRow}</section>
      ${kinds}
      ${eyebrowRow("Your list")}<section class="card list">${spRow({ href: "#/recurring?view=list", ic: "receipt", t: "Your list", s: meta(`${sum.matched} of ${sum.listed} found in the bank`, sum.unlisted ? `${sum.unlisted} not on it` : ""), attrs: 'data-k="your-list"' })}
        ${gone.length ? disc("Stopped, cancelled or hidden", `${gone.length}`, `<div class="list">${gone.map(anyRow).join("")}</div>`) : ""}</section>
      <div class="btn-row"><button class="btn" data-sheet="bill-edit" data-id="">Add a bill</button><button class="btn" data-sheet="bill-edit" data-id="" data-kind="subscription">Add a subscription</button><button class="btn" data-sheet="bill-edit" data-id="" data-trial="1">Track a free trial</button></div>`;
  }
  const tabs = recTabs(view);
  const add = `<button type="button" data-sheet="bill-edit" data-id="" aria-label="Add a bill">${icon("plus")}</button>`;
  const html = (view === "list"
    ? band("Your list", { back: back("#/recurring?view=all", "Bills"), flat: true })
    : band("Bills", { nav: true, right: add, extra: tabs + (view === "upcoming" ? trialBanner(d.trial_banner) + (state.trialNotice ? `<div class="trial-notice" role="status"><span>${esc(state.trialNotice.text)}</span><button class="toast-undo" data-act="trial-undo" data-id="${state.trialNotice.id}">Undo</button></div>` : "") : ""), flat: view === "all" && !confirmCard })) + body;
  remember("recurring", html);
  return html;
}
async function recurringCalendar(q) {
  const d = await get("/api/recurring"), c = d.calendar;
  const cellMoney = cents => cents !== 0 && Math.abs(cents) < 100 ? (cents < 0 ? "−<$1" : "<$1") : Math.abs(cents) < 100000 ? money0(cents) : new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1 }).format(cents / 100);
  const month = /^\d{4}-(0[1-9]|1[0-2])$/.test(q.month || "") ? q.month : state.today.slice(0, 7);
  const first = new Date(month + "-01T12:00:00"), count = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
  let cells = DAYS.map((x) => `<div class="dh">${esc(x.slice(0, 3))}</div>`).join("");
  const trailing = (7 - (first.getDay() + count) % 7) % 7;
  for (let day = 1 - first.getDay(); day <= count + trailing; day++) {
    const value = new Date(first); value.setDate(day);
    const date = `${String(value.getFullYear()).padStart(4, "0")}-${String(value.getMonth() + 1).padStart(2, "0")}-${String(value.getDate()).padStart(2, "0")}`, total = c.days[date];
    const rows = c.occurrences.filter((r) => r.date === date);
    const covered = date >= (c.history_from || c.as_of) && date <= c.horizon;
    cells += `<button type="button" class="cal-day${day < 1 || day > count ? " cal-other" : ""}${date === state.today ? " today" : ""}" data-sheet="calendar-day" data-date="${date}" aria-label="${esc(fmt.date(date))}${total ? `, ${total.count} items` : ""}"><span>${value.getDate()}</span>
      <span class="cal-marks">${rows.slice(0, 1).map((r) => `<i aria-hidden="true">${icon(r.kind === "pay" ? "down" : "receipt")}</i>`).join("")}${rows.length > 1 ? `<small>+${rows.length - 1}</small>` : ""}</span>
      <span class="cal-total">${total ? total.charges_cents == null ? "—" : total.charges_cents ? esc(cellMoney(total.charges_cents)) : total.pay_cents ? "+" + esc(cellMoney(total.pay_cents)) : "" : ""}</span></button>`;
  }
  const navigation = `<button data-nav="recurring" data-q-view="calendar" data-q-month="${prevMonth(month)}" aria-label="Previous month">‹</button><button data-nav="recurring" data-q-view="calendar" data-q-month="${nextMonth(month)}" aria-label="Next month">›</button>`;
  const available = month >= (c.history_from || c.as_of).slice(0, 7) && month <= c.horizon.slice(0, 7);
  const summary = available ? [["bill", "Bills"], ["subscription", "Subscriptions"], ["pay", "Pay"]].map(([kind, label]) => {
    const rows = c.occurrences.filter(r => r.date.startsWith(month) && (kind === "bill" ? ["bill", "debt_payment"].includes(r.kind) : r.kind === kind));
    const amount = rows.some(r => r.amount_cents == null) ? "Unavailable" : fmt.money(rows.reduce((sum, r) => sum + r.amount_cents, 0), { cents: true });
    return `<div data-month-kind="${kind}" data-count="${rows.length}"><span>${label} · ${rows.length}</span><b>${esc(amount)}</b></div>`;
  }).join("") : '<p class="cap">Not available for this month</p>';
  return band(esc(fmt.month(month)), { nav: true, cls: "rec-calendar-band", left: `<a href="#/recurring" aria-label="Back to Recurring">${icon("chev-l")}</a>`, right: navigation, flat: true }) + `<section class="rec-calendar">
    <div class="month-grid">${cells}</div><div class="month-summary">${summary}</div><p class="cap">History and estimates · ${esc(fmt.date(c.history_from || c.as_of, { year: true }))}–${esc(fmt.date(c.horizon, { year: true }))}</p></section>`;
}
const PLAN = { data: null, last: [], drag: null };
async function planner() { PLAN.data = await get("/api/planner"); return PLAN.data; }
const unsure = (r) => (r.uncertain || []).filter(Boolean);
const cue = (r, text) => r.amount_cents != null && unsure(r).length ? `<span class="unsure" title="${esc(unsure(r).join(", "))}">${text}</span>` : text;
const editAttrs = (r) => `data-sheet="edit" data-key="${esc(r.key)}" data-orig="${esc(r.orig_date || r.date)}" data-date="${esc(r.date)}" data-amt="${r.amount_cents == null ? "" : r.amount_cents}" data-label="${esc(r.label || r.merchant || "")}" data-unsure="${esc(unsure(r).join(","))}" data-cad="${esc(r.cadence || "")}"`;
const editIn = (r, text) => r.key ? `<button type="button" class="amt-edit" ${editAttrs(r)} aria-label="${esc(`${r.label || r.merchant}: ${pricedAmount(r.amount_cents)} on ${fmt.date(r.date, { short: true })}. Edit`)}">${cue(r, text)}</button>` : text;
const editAmt = (r, text, cls = "") => r.key ? `<button type="button" class="amt amt-edit${r.amount_cents == null ? " unavailable" : ""}${cls ? " " + cls : ""}" ${editAttrs(r)} aria-label="${esc(`${r.label || r.merchant}: ${pricedAmount(r.amount_cents)} on ${fmt.date(r.date, { short: true })}. Edit`)}">${cue(r, text)}</button>` : `<div class="amt${r.amount_cents == null ? " unavailable" : ""}">${text}</div>`;
const pstate = (c) => c.complete === false ? `<span class="pstate" data-k="state">Incomplete</span>` : c.state === "short" ? `<span class="pstate short" data-k="state">Short ${esc(roundedMoney(c.short_cents || -c.left_cents || -c.safe_cents))}</span>`
  : `<span class="pstate" data-k="state">${c.state === "tight" ? "Tight" : "Covered"}</span>`;
const driftOf = (key) => ((PLAN.data && PLAN.data.drift) || []).find((x) => x.key === key);
const driftChip = (key) => { const x = driftOf(key); return x ? `<button type="button" class="drift" data-act="drift" data-key="${esc(key)}">Use ${esc(fmt.money(x.charged_cents))} from now on?</button>` : ""; };
async function rerender() {
  const cols = $(".pcols"), x = cols ? cols.scrollLeft : 0;
  await route();
  const c = $(".pcols"); if (c) c.scrollLeft = x;
}
async function postRule(body) {
  const r = await api("POST", "/api/series-rules", body);
  return r.rule.id;
}
async function undoRules(ids) { for (const id of [...ids].reverse()) await api("POST", `/api/series-rules/${id}/undo`, {}); }
function ruleToast(msg, ids) { PLAN.last = ids; toast(msg, { undo: ids.join(","), undoAct: "rule-undo" }); }

const prow = (r, col) => `<div class="row prow${r.paid_early ? " paid" : ""}" data-key="${esc(r.key)}" data-orig="${esc(r.orig_date)}" data-col="${esc(col)}">
  <button type="button" class="grip" data-grip aria-label="${esc(`Move ${r.label}: drag it, or press Space and use the arrow keys`)}" aria-describedby="drag-live">${icon("grip")}</button>
  <div class="main"><div class="t">${esc(r.label)}</div><div class="s">${meta(r.late ? `<span class="warn">late</span>` : esc(fmt.date(r.date, { short: true })), r.paid_early ? "paid early" : "", r.paycheck && !r.paid_early ? "moved" : "")}</div>${driftChip(r.key)}</div>
  ${editAmt(r, `${r.amount_cents != null && r.estimate ? estMark(r.basis || "estimate") : ""}${esc(r.amount_cents == null ? "Unavailable" : pricedAmount(r.amount_cents))}`)}</div>`;
function pcol(c, i) {
  const day = fmt.date(c.payday, { short: true });
  const payTxt = c.pay_known ? `${c.estimate ? estMark("an estimate is in this paycheck") : ""}${esc(money0(c.pay_cents))}` : "pay unknown";
  const pk = (c.pay_series || []).length === 1 ? c.pay_series[0] : null, ps = pk && ((PLAN.data && PLAN.data.pay) || []).find((x) => x.key === pk);
  const pay = pk && c.pay_known ? editIn({ key: pk, label: (ps && ps.label) || "Paycheck", date: c.payday, orig_date: (ps && (ps.orig_by_payday || {})[c.payday]) || c.payday, amount_cents: c.pay_cents,
    cadence: ps && ((ps.cadence_by_payday || {})[c.payday] || ps.cadence_in_force), uncertain: c.estimate ? ["estimate"] : [] }, payTxt) : payTxt;
  return `<section class="card pcol${c.state === "short" ? " short" : ""}" role="listitem" data-col="${i}" data-payday="${esc(c.payday)}" data-k="col"
    aria-label="${esc(`Paycheck ${day}: ${c.pay_known ? money0(c.pay_cents) : "pay unknown"}, bills ${scheduledTotal(c.bills)}, left ${c.complete === false ? "unavailable" : roundedMoney(c.left_cents)}, ${c.state}`)}">
    <div class="pcol-head"><div><div class="pcol-day">${esc(day)}</div><div class="pcol-pay">${pay}</div></div>${pstate(c)}</div>
    <div class="pcol-math"><div><span>Bills</span><b data-k="bills">${esc(fmt.money(c.bills_cents, { cents: true }) + (c.unknown_bills_count ? " known" : ""))}</b>${c.unknown_bills_count ? `<span>${c.unknown_bills_count} amount${c.unknown_bills_count === 1 ? "" : "s"} unavailable</span>` : ""}</div><div><span>Left after bills</span><b data-k="left">${c.complete === false ? "Unavailable" : esc(roundedMoney(c.left_cents))}</b></div>${c.carry_in_cents || c.carry_complete === false ? `<div><span>Carried in</span><b data-k="carry">${c.carry_complete === false ? "Unavailable" : esc(roundedMoney(c.carry_in_cents))}</b></div>` : ""}</div>
    <div class="list prows">${c.bills.map((r) => prow(r, i)).join("") || `<div class="empty">No bills</div>`}</div></section>`;
}
const PAY_CAD = [["biweekly", "Every 2 weeks"], ["weekly", "Weekly"], ["semimonthly", "15th and last"], ["monthly", "Monthly"]];
const addPayForm = () => `<form class="addpay" data-addpay>
  <div class="field"><label for="ap-date">Next payday</label><input id="ap-date" name="date" type="date" required min="${esc(state.today)}"></div>
  <div class="field"><label for="ap-amt">Take-home pay</label><input id="ap-amt" name="amt" inputmode="decimal" autocomplete="off" placeholder="$0.00" required></div>
  <div class="seg pcad" role="radiogroup" aria-label="How often">${PAY_CAD.map(([v, l], i) => `<button type="button" role="radio" aria-checked="${!i}" class="${i ? "" : "on"}" data-cad="${v}">${l}</button>`).join("")}</div>
  <button type="submit" class="btn primary block">Add paycheck</button></form>`;
const addPayCard = () => `<section class="card" data-k="add-pay"><h2 class="t-title">Add your paycheck</h2>${addPayForm()}</section>`;
async function savePay(form) {
  const cents = Math.round(parseFloat((form.amt.value || "").replace(/[$,\s]/g, "")) * 100);
  const cad = (form.querySelector("[data-cad][aria-checked=true]") || {}).dataset.cad || "biweekly";
  if (!form.date.value || !(cents > 0)) { toast("A date and an amount"); return; }
  const body = { label: "Paycheck", cadence: cad, amount_cents: cents };
  if (cad === "semimonthly") body.days = [15, 31]; else body.anchor_date = form.date.value;
  await api("POST", "/api/pay-series", body);
  closeSheet(); toast("Paycheck added"); await rerender();
}

async function paychecksView(q) {
  const p = await planner(), cur = p.current;
  let body = "";
  if (p.needs_pay) body = addPayCard();
  if (p.columns.length) {
    const s = { complete: cur.complete, excluded_account_ids: cur.excluded_account_ids, unknown_bills_count: cur.unknown_bills_count, available_cents: cur.now_cents, bills_cents: cur.bills_cents, safe_cents: cur.safe_cents, bills: cur.bills, bills_count: cur.bills.length,
      until: cur.until, payday_known: true, payday_source: (p.pay.find((x) => x.active) || {}).source === "calendar" ? "calendar" : "deposits" };
    const sug = p.suggestion ? `<button type="button" class="psugg" data-act="psugg">Move ${esc(p.suggestion.label)} to ${esc(fmt.date(p.suggestion.to_payday, { short: true }))}?</button>` : "";
    body += `<section class="card pnow" data-k="this-paycheck" data-col="current" data-payday="${esc(cur.from || "")}">
      <div class="pcol-head"><div><h2 class="t-title">This paycheck</h2><div class="pcol-pay">${esc(fmt.date(cur.from, { short: true }))} → ${esc(fmt.date(cur.until, { short: true }))}</div></div>${pstate(cur)}</div>
      <div class="db-safe">${safeSplit(s)}</div>
      <div class="list prows">${cur.bills.map((r) => prow(r, "current")).join("") || `<div class="empty">No bills before payday</div>`}</div></section>
      ${eyebrowRow("Next paychecks", sumLine(`${p.columns.length}`))}${sug}
      <div class="pcols" role="list" aria-label="Next paychecks">${p.columns.map(pcol).join("")}</div>
      <p class="visually-hidden" id="drag-live" aria-live="assertive"></p>`;
  }
  const adjust = `<button type="button" data-sheet="adjust" aria-label="Adjust paychecks">${icon("sliders")}</button>`;
  const html = band("Bills", { nav: true, right: adjust, extra: recTabs("paychecks") }) + body;
  remember("recurring", html);
  return html;
}
const recTabs = (view) => `<div class="band-tabs" role="tablist">${[["upcoming", "Upcoming"], ["calendar", "Calendar"], ["paychecks", "Paychecks"], ["all", "All"]].map(([v, l]) => `<button type="button" role="tab" aria-selected="${view === v}" data-nav="recurring" data-q-view="${v}">${l}</button>`).join("")}</div>`;

const shortChip = (p) => p && p.short ? `<a class="pshort" href="#/recurring?view=paychecks" data-k="short-chip">${esc(p.short.payday ? `${fmt.date(p.short.payday, { short: true })} short` : "Short")} ${esc(roundedMoney(p.short.short_cents))}</a>` : "";

const REPEAT_BILL = [["weekly", "Weekly"], ["biweekly", "Every 2 weeks"], ["monthly", "Monthly"], ["quarterly", "Every 3 months"], ["yearly", "Yearly"]];
const REPEAT_PAY = [["weekly", "Weekly"], ["biweekly", "Every 2 weeks"], ["semimonthly:15,31", "15th and last"], ["monthly", "Monthly"]];
async function editSheet(t) {
  await planner().catch(() => null);
  const d = t.dataset, key = d.key, orig = d.orig, label = d.label, cents = d.amt === "" ? null : +d.amt, why = (d.unsure || "").split(",").filter(Boolean);
  const x = driftOf(key), p = PLAN.data;
  state.editFrom = { key, orig, label };
  const isPay = !!(p && p.pay.some((x) => x.key === key));
  const days = p && !isPay ? [...(p.current.from ? [[p.current.from, `This paycheck · ${fmt.date(p.current.from, { short: true })}`]] : []), ...p.columns.map((c) => [c.payday, fmt.date(c.payday, { short: true })])] : [];
  const cads = isPay ? REPEAT_PAY : REPEAT_BILL, now = (d.cad || "").split(":")[0], nowCad = cads.find(([v]) => v.split(":")[0] === now);
  const lo = [state.today, d.date, orig].filter(Boolean).sort()[0], hi = (p && p.horizon) || "";
  const ps = isPay ? p.pay.find((x) => x.key === key) : null;
  const payFrom = ps ? Object.entries(ps.orig_by_payday || {}).filter(([, o]) => o >= orig).sort((a, b) => (a[1] < b[1] ? -1 : 1))
    .map(([shown, o]) => [o, fmt.date(shown, { short: true })]) : [];
  if (isPay && !payFrom.some(([v]) => v === orig)) payFrom.unshift([orig, fmt.date(d.date, { short: true })]);
  const main = `${head(esc(label), esc(meta(fmt.date(d.date), ...why)))}
    <form class="esheet" data-edit-form>
      <label class="big-amt"><span aria-hidden="true">$</span><input name="amt" inputmode="decimal" autocomplete="off" value="${cents == null ? "" : esc((cents / 100).toFixed(2))}" aria-label="${esc(label)}: amount"></label>
      ${x ? `<button type="button" class="drift block" data-act="drift" data-key="${esc(key)}">Use ${esc(fmt.money(x.charged_cents))} from now on?</button>` : ""}
      <div class="seg escope" role="radiogroup" aria-label="Apply to"><button type="button" role="radio" aria-checked="true" class="on" data-scope="one">This one</button><button type="button" role="radio" aria-checked="false" data-scope="forward">From now on</button></div>
      <div class="field"><label for="e-date">Date</label><input id="e-date" name="date" type="date" value="${esc(d.date)}" min="${esc(lo)}"${hi ? ` max="${esc(hi)}"` : ""}></div>
      <div class="field" data-from hidden><label for="e-from">From</label>${isPay ? `<select id="e-from" name="from" data-k="from">${payFrom.map(([v, l]) => `<option value="${esc(v)}"${v === orig ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>` : `<input id="e-from" name="from" type="date" value="${esc(orig)}" min="${esc(orig)}"${hi ? ` max="${esc(hi)}"` : ""}>`}</div>
      <div class="field"><label for="e-cad">Repeats</label><select id="e-cad" name="cad" data-k="repeats"><option value="">${esc(nowCad ? `${nowCad[1]} (as now)` : "As now")}</option>${cads.filter((c) => c !== nowCad).map(([v, l]) => `<option value="${esc(v)}">${esc(l)}, from this one on</option>`).join("")}</select></div>
      <div class="btn-row"><button type="submit" class="btn primary" data-k="save">Save</button></div>
      <div class="btn-row"><button type="button" class="btn" data-act="e-skip" data-k="skip">Skip this one</button></div>
      ${days.length ? `<div class="btn-row"><button type="button" class="btn" data-act="e-move" aria-expanded="false">Move to…</button><button type="button" class="btn" data-act="e-paid">Paid early</button></div>
      <div class="list emove" hidden>${days.map(([v, l]) => `<button type="button" class="row opt-row" data-act="e-move-to" data-v="${esc(v)}"><div class="main"><div class="t">${esc(l)}</div></div></button>`).join("")}</div>` : ""}
    </form>`;
  openSheet(main, (root) => {
    const form = $("[data-edit-form]", root);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const scope = $("[data-scope][aria-checked=true]", form).dataset.scope;
      const from = scope === "forward" ? (form.from.value || orig) : orig;
      const v = Math.round(parseFloat((form.amt.value || "").replace(/[$,\s]/g, "")) * 100), ids = [];
      try {
        if (Number.isFinite(v) && v >= 0 && v !== cents) ids.push(await postRule({ series_key: key, field: "amount", scope, from_date: from, value: v }));
        if (form.cad.value) ids.push(await postRule({ series_key: key, field: "cadence", scope: "forward", from_date: from, value: form.cad.value }));
        if (form.date.value && form.date.value !== d.date) ids.push(await postRule({ series_key: key, field: "day", scope, from_date: orig, value: form.date.value }));
      } catch (err) { if (ids.length) await undoRules(ids); toast(err.message); return; }
      if (!ids.length) { closeSheet(); return; }
      await saved(ids);
    });
    const saved = async (ids) => {
      PLAN.last = ids;
      $(".btn-row", form).innerHTML = `<button type="button" class="btn primary" data-act="close">Done</button><button type="button" class="btn" data-act="rule-undo" data-id="${ids.join(",")}" data-k="undo">Undo last edit</button>`;
      const sk = $("[data-k=skip]", form); if (sk) sk.closest(".btn-row").hidden = true;
      $(".btn-row button", form).focus();
      await rerender();
    };
    form.addEventListener("click", async (e) => {
      if (e.target.closest("[data-act=e-skip]")) {
        e.target.closest("button").disabled = true;
        try { await saved([await postRule({ series_key: key, field: "skip", scope: "one", from_date: orig })]); } catch (err) { e.target.closest("button").disabled = false; toast(err.message); }
        return;
      }
      const s = e.target.closest("[data-scope]");
      if (!s) return;
      form.querySelectorAll("[data-scope]").forEach((b) => { const on = b === s; b.setAttribute("aria-checked", String(on)); b.classList.toggle("on", on); });
      $("[data-from]", form).hidden = s.dataset.scope !== "forward";
    });
    const amt = form.amt; amt.focus(); amt.select();
  });
}
async function movePaycheck(key, orig, value, msg) {
  const id = await postRule({ series_key: key, field: "paycheck", scope: "one", from_date: orig, value });
  closeSheet(); ruleToast(msg, [id]); await rerender();
}

const dropTargets = () => [...document.querySelectorAll(".pnow[data-payday], .pcol[data-payday]")];
const colName = (el) => el.classList.contains("pnow") ? "this paycheck" : fmt.date(el.dataset.payday, { short: true });
function dragLive(msg) { const l = $("#drag-live"); if (l) l.textContent = msg; }
function markTarget(el) { dropTargets().forEach((c) => c.classList.toggle("drop", c === el)); }
async function dropOn(row, target) {
  markTarget(null);
  if (!target || target === row.closest("[data-payday]")) { dragLive("Not moved"); return; }
  const lbl = $(".t", row).textContent;
  await movePaycheck(row.dataset.key, row.dataset.orig, target.dataset.payday, `${lbl} moved to ${colName(target)}`);
  dragLive(`${lbl} moved to ${colName(target)}`);
}
document.addEventListener("pointerdown", (e) => {
  const g = e.target.closest("[data-grip]");
  if (!g || e.button !== 0) return;
  const row = g.closest(".prow"), r = row.getBoundingClientRect();
  e.preventDefault();
  const ghost = row.cloneNode(true); ghost.classList.add("ghost"); ghost.setAttribute("aria-hidden", "true");
  ghost.style.width = r.width + "px"; ghost.style.left = r.left + "px"; ghost.style.top = r.top + "px";
  document.body.appendChild(ghost); row.classList.add("lifted");
  PLAN.drag = { row, ghost, dx: e.clientX - r.left, dy: e.clientY - r.top, target: null };
});
document.addEventListener("pointermove", (e) => {
  const D = PLAN.drag; if (!D) return;
  D.ghost.style.left = (e.clientX - D.dx) + "px"; D.ghost.style.top = (e.clientY - D.dy) + "px";
  const under = document.elementFromPoint(e.clientX, e.clientY);
  D.target = under && under.closest(".pnow[data-payday], .pcol[data-payday]"); markTarget(D.target);
  const cols = $(".pcols");
  if (cols) { const b = cols.getBoundingClientRect(); if (e.clientY > b.top && e.clientY < b.bottom) cols.scrollLeft += e.clientX > b.right - 40 ? 12 : e.clientX < b.left + 40 ? -12 : 0; }
});
const endDrag = async (e, cancel) => {
  const D = PLAN.drag; if (!D) return;
  PLAN.drag = null; D.ghost.remove(); D.row.classList.remove("lifted");
  if (!cancel) { try { await dropOn(D.row, D.target); } catch (err) { toast(err.message); } } else markTarget(null);
};
document.addEventListener("pointerup", (e) => endDrag(e, false));
document.addEventListener("click", (e) => {
  const c = e.target.closest("[data-cad]"); if (!c) return;
  c.parentElement.querySelectorAll("[data-cad]").forEach((b) => { const on = b === c; b.setAttribute("aria-checked", String(on)); b.classList.toggle("on", on); });
});
document.addEventListener("submit", (e) => { const f = e.target.closest("[data-addpay]"); if (!f) return; e.preventDefault(); savePay(f).catch((err) => toast(err.message)); });
document.addEventListener("pointercancel", (e) => endDrag(e, true));
document.addEventListener("keydown", async (e) => {
  const g = e.target.closest && e.target.closest("[data-grip]");
  if (!g) return;
  const row = g.closest(".prow"), all = dropTargets(), K = PLAN.key;
  if (e.key === " " || e.key === "Enter") {
    e.preventDefault();
    if (!K || K.row !== row) { PLAN.key = { row, i: all.indexOf(row.closest("[data-payday]")) }; row.classList.add("lifted"); g.setAttribute("aria-pressed", "true"); markTarget(all[PLAN.key.i]); dragLive(`${$(".t", row).textContent} picked up. Left and right choose a paycheck.`); return; }
    PLAN.key = null; row.classList.remove("lifted"); g.setAttribute("aria-pressed", "false");
    try { await dropOn(row, all[K.i]); } catch (err) { toast(err.message); }
  } else if (K && K.row === row && (e.key === "ArrowRight" || e.key === "ArrowLeft")) {
    e.preventDefault();
    K.i = Math.max(0, Math.min(all.length - 1, K.i + (e.key === "ArrowRight" ? 1 : -1)));
    markTarget(all[K.i]); all[K.i].scrollIntoView({ block: "nearest", inline: "nearest" }); dragLive(colName(all[K.i]));
  } else if (K && K.row === row && e.key === "Escape") {
    e.preventDefault(); e.stopPropagation(); PLAN.key = null; row.classList.remove("lifted"); g.setAttribute("aria-pressed", "false"); markTarget(null); dragLive("Not moved");
  }
}, true);

document.addEventListener("keydown", (e) => {
  if (e.key !== "Tab") return;
  const box = $("#layer-root .sheet") || $("#sheet-root .sheet");
  if (!box) return;
  const f = [...box.querySelectorAll("a[href], button:not([disabled]), input:not([type=hidden]):not([disabled]), select, textarea, [tabindex]:not([tabindex='-1'])")].filter((x) => x.getClientRects().length && !x.closest("[hidden]"));
  if (!f.length) return;
  const i = f.indexOf(document.activeElement);
  if (e.shiftKey && (i <= 0)) { e.preventDefault(); f[f.length - 1].focus(); }
  else if (!e.shiftKey && (i === -1 || i === f.length - 1)) { e.preventDefault(); f[0].focus(); }
});
let accountsCache = null;
async function getAccounts() { if (!accountsCache) accountsCache = (await get("/api/accounts")).accounts; return accountsCache; }
const ACCENTS = ["blue", "indigo", "raspberry", "orange", "gold", "green", "teal", "slate", "plum"];
const monogram = (name, cls = "") => {
  const words = String(name || "?").replace(/[^A-Za-z0-9 ]/g, " ").split(/\s+/).filter((w) => w && !/^(the|of|and|bank|credit|union|na|fsb)$/i.test(w));
  const letters = (words.length ? words : [String(name || "?")]).slice(0, 2).map((w) => w[0].toUpperCase()).join("");
  let hsh = 0; for (const ch of String(name || "")) hsh = (hsh * 31 + ch.charCodeAt(0)) >>> 0;
  const acc = ACCENTS[hsh % ACCENTS.length];
  return `<span class="mono ${cls}" style="--mc:var(--c-${acc});--mcb:var(--c-${acc}-bg)" aria-hidden="true">${esc(letters)}</span>`;
};
let LOGOS = {};
async function loadLogos() {
  try {
    const r = await fetch("/api/logos", { credentials: "same-origin" });
    LOGOS = r.ok ? (await r.json()).logos || {} : r.status === 401 ? {} : store.get("mh-last-logos", {});
    if (r.ok) store.set("mh-last-logos", LOGOS);
  } catch { LOGOS = signedIn() ? store.get("mh-last-logos", {}) : {}; }
}
const logoImg = (key, cls, fb) => `<span class="mono logo ${cls}" ${fb} aria-hidden="true"><img src="${esc(LOGOS[key])}" alt="" loading="lazy" decoding="async"></span>`;
const avatar = (name, key, cls = "") => key && LOGOS[key] ? logoImg(key, cls, `data-name="${esc(name || "")}"`) : monogram(name, cls);
const rowLead = (t) => t.merchant_key && LOGOS[t.merchant_key] ? logoImg(t.merchant_key, "", `data-cat="${esc(t.category || "")}"`) : catTile(t.category);
function fitSummary(c = $(".db-carousel")) {
  if (!c || !c.firstElementChild) return;
  const i = Math.round(c.scrollLeft / (c.firstElementChild.offsetWidth + 8));
  const card = c.children[Math.min(i, c.children.length - 1)];
  c.style.height = `${card.offsetHeight + parseFloat(getComputedStyle(c).paddingBottom)}px`;
}
document.addEventListener("scroll", (e) => {
  const c = e.target;
  if (!c.classList || !c.classList.contains("db-carousel")) return;
  const w = c.firstElementChild ? c.firstElementChild.offsetWidth + 8 : 1, i = Math.round(c.scrollLeft / w);
  c.nextElementSibling.querySelectorAll("i").forEach((d, k) => d.classList.toggle("on", k === i));
  fitSummary(c);
}, true);
document.addEventListener("error", (e) => {
  const box = e.target && e.target.tagName === "IMG" && e.target.parentElement;
  if (!box || !box.classList.contains("logo")) return;
  box.outerHTML = box.dataset.cat != null ? catTile(box.dataset.cat) : monogram(box.dataset.name, box.classList.contains("sm") ? "sm" : "");
}, true);
const acctColor = (a) => a.type === "credit" ? "var(--c-debt)" : a.type === "loan" ? "var(--c-rent)" : "var(--accent)";
const valuationRow = (t, s, btn, amt = "") => spRow({ t, s, btn, amt, ic: "chart" });
async function accounts(q = {}) {
  const d = await get("/api/accounts");
  accountsCache = d.accounts;
  const nw = d.net_worth;
  const period = ["1m", "3m", "6m", "1y", "all"].includes(q.period) ? q.period : "1m";
  // One page: the figure and chart, then Assets, then Debt (no Summary / Assets / Debt tabs).
  const link = (p) => `#/more?period=${p}`;
  const field = "total_cents";
  const excludedHere = d.accounts.filter(a => {
    const bucket = a.valuation_bucket || (["depository", "investment"].includes(a.type) ? "asset" : ["credit", "loan"].includes(a.type) ? "liability" : "unclassified");
    return a.current_cents == null || bucket === "unclassified";
  });
  const cutoff = new Date(state.today + "T00:00:00Z");
  cutoff.setUTCMonth(cutoff.getUTCMonth() - ({"1m": 1, "3m": 3, "6m": 6, "1y": 12}[period] || 1200));
  const saved = d.valuation_snapshots.filter(s => period === "all" || s.date >= cutoff.toISOString().slice(0, 10)).sort((a, b) => a.date.localeCompare(b.date));
  const earlier = saved.filter(s => s.date < state.today);
  const history = saved.filter(s => s.date < state.today).map(s => ({date: s.date, cents: s.valuation.net_worth[field]}));
  history.push({date: state.today, cents: nw[field]});
  const delta = earlier.length ? nw[field] - earlier[0].valuation.net_worth[field] : null;
  const change = delta == null ? "" : `${Math.round(Math.abs(delta) / 100) === 0 ? "No change" : `${delta < 0 ? "↓" : "↑"} ${esc(money0(Math.abs(delta)))}`} since ${esc(fmt.date(earlier[0].date, {short: true}))}`;
  const compactMoney = c => new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", notation: "compact", maximumFractionDigits: 1}).format(c / 100);
  const periods = `<nav class="chips nw-periods" aria-label="Valuation period">${[["1m", "1 mo"], ["3m", "3 mo"], ["6m", "6 mo"], ["1y", "1 yr"], ["all", "All"]].map(([key, label]) => `<a class="chip${period === key ? " on" : ""}" href="${link(key)}"${period === key ? ' aria-current="page"' : ""}>${label}</a>`).join("")}</nav>`;
  const row = (a) => {
    const credit = a.type === "credit";
    const pct = credit && a.current_cents != null && a.limit_cents ? (100 * a.current_cents / a.limit_cents) : null;
    if (credit) return `<a href="#/account?id=${encodeURIComponent(a.account_id)}" class="row nw-credit">${tile(ACCOUNT_ICON(a), acctColor(a))}<div class="main"><div class="nw-credit-head"><div class="t">${esc(a.name)}</div><div class="amt">${esc(money0(a.current_cents))}</div></div>${pct != null ? `${meter(Math.min(pct, 100), 100, {label: `${Math.round(pct)}% of card limit used`})}<div class="s">${pct > 100 ? `⚠ Over limit by ${esc(fmt.money(a.current_cents - a.limit_cents, { cents: true }))} · ` : ""}${Math.round(pct)}% used</div>` : `<div class="s">${a.current_cents == null ? "Balance unavailable · Not counted" : "Limit unavailable"}</div>`}</div></a>`;
    return spRow({ href: `#/account?id=${encodeURIComponent(a.account_id)}`, lead: tile(ACCOUNT_ICON(a), acctColor(a)), t: esc(a.name),
      s: a.current_cents == null ? "Balance unavailable · Review account" : !["depository", "investment", "credit", "loan"].includes(a.type) ? "Unclassified · Not counted" : meta(esc(a.subtype || a.type), a.mask ? `·· ${esc(a.mask)}` : "", a.available_cents != null && a.available_cents !== a.current_cents ? `${esc(money0(a.available_cents))} available` : ""),
      amt: esc(money0(a.current_cents)), cls: a.current_cents == null ? "nw-needs-balance" : "" });
  };
  const groups = [["Cash", (a) => a.type === "depository"], ["Investments", (a) => a.type === "investment"], ["Credit cards", (a) => a.type === "credit"], ["Loans", (a) => a.type === "loan"], ["Needs classification", (a) => !["depository", "investment", "credit", "loan"].includes(a.type)]]
    .map(([label, f]) => [label, d.accounts.filter(f)]).filter(([, list]) => list.length);
  const nwInfo = `<button type="button" class="info" data-sheet="valuation-history" aria-label="Saved values and history">${icon("info")}</button>`;
  const isDebt = (label) => ["Credit cards", "Loans"].includes(label);
  const shownGroups = groups.map(([label, list]) => [label, [...list]]);
  // Manual assets and debts never share a group, so a group's total never mixes the two.
  const side = ([label, list]) => { const manual = list.find((a) => a.kind); return manual ? manual.kind : isDebt(label) ? "debt" : "asset"; };
  for (const [kind, items] of [["asset", d.manual_assets], ["debt", d.manual_debts]]) {
    for (const a of items) {
      const label = kind === "debt" && (a.category === "Loan" || a.category === "Debt") ? "Loans" : a.category;
      const group = shownGroups.find((g) => g[0] === label && label !== "Needs classification" && side(g) === kind);
      if (group) group[1].push({kind, ...a}); else shownGroups.push([label, [{kind, ...a}]]);
    }
  }
  const groupHtml = ([label, list]) => `${eyebrowRow(esc(label), list.every(a => !a.kind && a.valuation_bucket === "unclassified") ? "Not counted" : sumLine(esc(money0(list.reduce((t, a) => t + (a.counted === false ? 0 : a.current_cents ?? a.balance_cents ?? 0), 0))) + (list.some(a => !a.kind && a.current_cents == null) ? " known" : "")))}
      <section class="card list mo-accts nw-manual" data-group="${esc(label)}">${list.map(groupRow).join("")}</section>`;
  const section = (key, title, cents, list) => `<div class="nw-sec" data-k="${key}"><h2 class="t-headline">${title}</h2><span class="t-amount">${esc(money0(cents))}</span></div>${list.map(groupHtml).join("")}`;
  const counted = (g) => g[0] !== "Needs classification";
  const assetGroups = shownGroups.filter((g) => counted(g) && side(g) === "asset"), debtGroups = shownGroups.filter((g) => counted(g) && side(g) === "debt");
  const otherGroups = shownGroups.filter(([label]) => label === "Needs classification");
  const groupRow = a => a.kind ? valuationRow(esc(a.name), a.counted === false ? `Manual ${esc(money0(a.balance_cents))} · counted in ${esc(a.linked_account_name)}` : `Manual · ${esc(fmt.date(a.balance_as_of))}`, `data-sheet="manual-edit" data-kind="${a.kind}" data-id="${a.id}"`, esc(money0(a.counted === false ? 0 : a.balance_cents))) : row(a);
  const html = `${band("Net worth", { nav: true, left: `<button class="info" data-sheet="settings" aria-label="Settings">${icon("settings")}</button>`, right: `<button class="info" data-sheet="valuation-add" aria-label="Add asset or debt">${icon("plus")}</button>` })}<div class="card hero-card nw-hero"><div class="hero-label"><span>Net worth</span><span class="nw-history-label">${change}</span>${nwInfo}</div><div class="hero">${esc(money0(nw[field]))}</div>${periods}
      ${excludedHere.length ? '<p class="cap nw-incomplete" data-k="valuation-incomplete">Incomplete · known total</p>' : ""}${history.length > 1 ? dateLine(history, {label: "Saved valuations and current total; no backfill", format: money0, formatAxis: compactMoney, height: 100, axisLeft: true, compact: true, endpoint: true}) : `<div class="nw-history-empty">${saved.length ? "One saved valuation in this period" : "No saved valuations in this period"}</div>`}</div>
    ${shownGroups.length ? `${section("nw-assets", "Assets", nw.assets_cents, assetGroups)}${section("nw-debt", "Debt", nw.liabilities_cents, debtGroups)}
    ${d.utilization.pct != null ? `<section class="card nw-utilization">${eyebrowRow("Credit utilization", sumLine(`${d.utilization.pct}%`))}${meter(d.utilization.pct, 100, {label: "Aggregate credit utilization", ticks: [10,30]})}<p class="cap">Targets 10% / 30% · excludes cards with unknown balances or limits</p><p class="nw-paydown">Pay ${esc(fmt.money(Math.max(0, d.utilization.balance_cents - Math.floor(d.utilization.limit_cents * .3))))} to reach 30%</p></section>` : ""}
    ${otherGroups.map(groupHtml).join("")}` : `${eyebrowRow("Accounts", `<a href="#/connections">Add account</a>`)}<section class="card"><div class="empty">No accounts yet</div></section>`}
    <section class="card">${exclusionNote(nw, false)}${d.accounts.filter(a => a.valuation_bucket === "unclassified").map(a => `<button class="btn block" data-sheet="account-classification" data-id="${esc(a.account_id)}">Classify ${esc(a.name)}</button>`).join("")}</section>`;
  remember("more", html);
  return html;
}
async function accountPage(q) {
  const a = await get("/api/accounts/" + encodeURIComponent(q.id));
  const credit = a.type === "credit";
  const reconstruct = ["depository", "credit"].includes(a.type);
  const owed = ["credit", "loan"].includes(a.type);
  const guides = credit && a.limit_cents ? [{ value: a.limit_cents * 0.3, label: "30%" }, { value: a.limit_cents * 0.1, label: "10%" }] : [];
  const html = `${band(esc(a.name), { back: back("#/more", "Accounts"), eyebrow: `${esc(a.official_name || a.subtype || "")}${a.mask ? ` ·· ${esc(a.mask)}` : ""}` })}
    <div class="card hero-card"><div class="hero-label"><span>${owed ? "Balance owed" : "Balance"}</span>${info("How it's figured", [`The balance is the bank's reported figure (fetched ${fmt.time(a.fetched_at)}).`, reconstruct ? "The line is reconstructed from posted transactions, not saved bank balances." : "Historical valuations are not available for this linked account."])}</div>
      <div class="hero">${esc(fmt.money(a.current_cents))}${owed ? '<span class="unit"> owed</span>' : ""}</div>
      ${a.current_cents == null ? '<p class="cap" data-balance-unavailable>Balance unavailable from your bank · not counted in totals</p>' : reconstruct ? dateLine(a.history, { guides, zero: !credit, label: "Reconstructed balance history from posted transactions" }) : ""}</div>
    <section class="card account-review"><p class="cap">Classification: ${esc(a.subtype || a.type || "Unknown")}${a.classification_source === "user_override" ? " · Your override" : ""}. Source type: ${esc(a.source_type || "Not supplied")}.</p><button class="btn" data-sheet="account-classification" data-id="${esc(a.account_id)}">Classify account</button>${a.current_cents == null ? `<a class="btn" href="#/connections?account=${encodeURIComponent(a.account_id)}">Review connection</a>` : ""}</section>
    <div class="kpis">
      ${kpi(credit ? "Available credit" : "Available", esc(money0(a.available_cents)), { k: "available", cls: credit ? "" : "" })}
      ${credit ? kpi("Limit", esc(money0(a.limit_cents)), { k: "limit" }) : ""}
      ${kpi("Transactions", String(a.txn_count), { k: "count", cls: credit ? "wide" : "" })}
    </div>
    <div class="card list quiet-list">${disc("Spending from this account", "per month", monthBars(a.monthly, { current: state.today.slice(0, 7), label: "Spending from this account per month", onSelect: (m) => nav("transactions", { account: a.account_id, month: m }) }), false, ["chart", "var(--c-utilities)"])}</div>
    <h2 class="section">Transactions <span class="sec-note">${a.txn_count}</span></h2>${txnList(a.transactions)}
    ${a.txn_count > a.transactions.length ? `<div class="more"><a class="btn" href="#/transactions?account=${encodeURIComponent(a.account_id)}">All ${a.txn_count}</a></div>` : ""}`;
  remember("account", html);
  return html;
}

function viewsLabel(row) {
  const u = row && row.untrusted ? row.untrusted : {};
  return u.merchant || u.name || u.label || (row && row.label) || (row && row.path) || (row && row.category) || "";
}

function viewsSub(row) {
  if (!row) return "";
  if (row.next_date) return "due " + fmt.rel(row.next_date);
  if (row.next_expected) return "next " + fmt.rel(row.next_expected);
  if (row.date) return fmt.date(row.date, { short: true });
  if (row.mask) return (row.type || "") + " · " + row.mask;
  if (row.cadence) return row.cadence;
  if (row.category_path) return row.category_path;
  return "";
}

function viewsAmount(row) {
  if (!row) return "";
  if (row.yearly_cents != null) return fmt.money(row.yearly_cents, { round: true }) + "/yr";
  if (row.current_cents != null) return fmt.money(row.current_cents);
  if (row.amount_cents != null) return fmt.money(row.amount_cents);
  if (row.value != null) return fmt.money(row.value);
  return "";
}

function viewsValue(row) {
  if (!row) return 0;
  if (row.amount_cents != null) return row.amount_cents;
  if (row.current_cents != null) return row.current_cents;
  if (row.yearly_cents != null) return row.yearly_cents;
  if (row.typical_cents != null) return row.typical_cents;
  if (row.value != null) return row.value;
  return 0;
}

function viewsGroupLabel(key, group) {
  const text = String(key == null ? "" : key);
  if (group === "day" || group === "week") return fmt.date(text, { short: true });
  if (group === "month") return fmt.month(text, { short: true });
  if (group === "category") return CATS.label[text] || text;
  return text;
}

function viewsPoints(data) {
  const groups = Array.isArray(data.groups) ? data.groups : [];
  const points = groups.map((g) => ({ key: String(g.key == null ? "" : g.key), label: viewsGroupLabel(g.key, data.group), value: g.value || 0 }));
  if (points.length) return points;
  const rows = Array.isArray(data.rows) ? data.rows : [];
  return rows.slice(0, 24).map((row, i) => ({ key: String(i), label: viewsLabel(row), value: viewsValue(row) }));
}

function viewsListRow(row) {
  return lrow({ t: esc(viewsLabel(row)), s: esc(viewsSub(row)), amt: esc(viewsAmount(row)), chev: false });
}

function viewsTableRow(row) {
  return `<tr><td>${esc(viewsLabel(row))}</td><td>${esc(viewsSub(row))}</td><td class="amt">${esc(viewsAmount(row))}</td></tr>`;
}

function viewsTable(card) {
  const rows = card.data && Array.isArray(card.data.rows) ? card.data.rows : [];
  const head = `<thead><tr><th>${esc("Item")}</th><th>${esc("When")}</th><th>${esc("Amount")}</th></tr></thead>`;
  return '<div class="tablewrap"><table class="mtable">' + head + '<tbody>' + rows.map(viewsTableRow).join("") + '</tbody></table></div>';
}

function viewsStat(card) {
  const data = card.data || {};
  const value = data.metric === "count" ? String(data.value == null ? 0 : data.value) : fmt.money(data.value, { round: true });
  const sub = data.metric === "count" ? "records" : (data.source || "");
  return `<div class="hero">${esc(value)}</div><p class="cap">${esc(sub)}</p>${data.net_worth && data.metric !== "count" ? exclusionNote(data.net_worth) : ""}`;
}

function viewsChart(card) {
  const data = card.data || {};
  const points = viewsPoints(data);
  if (!points.length) return '<div class="empty">No data yet.</div>';
  const money = data.metric !== "count";
  const opts = { points, format: money ? money0 : (v) => String(v), formatAxis: money ? money0 : (v) => String(v), height: 200, ariaLabel: card.title || "View chart", zoom: points.length > 8 };
  return chartSlot(card.widget === "bar" ? "bars" : "line", opts, '<div class="empty">Chart unavailable.</div>', "view-chart");
}

function viewsCalendar(data) {
  const rows = (Array.isArray(data.rows) ? data.rows : []).filter((r) => r && r.next_date);
  const month = String(rows.length ? rows[0].next_date : state.today).slice(0, 7);
  const inMonth = rows.filter((r) => String(r.next_date).startsWith(month));
  const byDay = {};
  for (const r of inMonth) {
    const day = +String(r.next_date).slice(8, 10);
    if (!byDay[day]) byDay[day] = [];
    byDay[day].push(r);
  }
  const y = +month.slice(0, 4), m = +month.slice(5, 7);
  const first = new Date(y, m - 1, 1), days = new Date(y, m, 0).getDate();
  let cells = DAYS.map((d) => `<div class="h">${esc(d[0])}</div>`).join("");
  for (let i = 0; i < first.getDay(); i++) cells += '<div class="d pad"></div>';
  const today = +state.today.slice(8, 10), sameMonth = state.today.startsWith(month);
  for (let d = 1; d <= days; d++) {
    const has = byDay[d] != null;
    const names = has ? byDay[d].map(viewsLabel).join(", ") : "";
    let cls = "d";
    if (sameMonth && d === today) cls += " today";
    if (has) cls += " has";
    cells += `<div class="${esc(cls)}" title="${esc(names)}">${esc(d)}</div>`;
  }
  const list = inMonth.length ? '<div class="list">' + inMonth.map(viewsListRow).join("") + '</div>' : '<div class="empty">No bills due this month.</div>';
  return `<p class="cap">${esc(fmt.month(month))}</p><div class="cal">` + cells + '</div>' + list;
}

function viewsCard(card) {
  const data = card.data || {};
  if (data.error) return `<section class="card view-card"><div class="eyebrow">${esc(card.title)}</div><div class="empty">${esc(data.error)}</div></section>`;
  const rows = Array.isArray(data.rows) ? data.rows : [];
  let body = "";
  if (card.widget === "stat") body = viewsStat(card);
  else if (card.widget === "list") body = rows.length ? '<div class="list">' + rows.map(viewsListRow).join("") + '</div>' : '<div class="empty">No data yet.</div>';
  else if (card.widget === "table") body = viewsTable(card);
  else if (card.widget === "bar" || card.widget === "line") body = viewsChart(card);
  else if (card.widget === "calendar") body = viewsCalendar(data);
  else if (card.widget === "note") body = `<p class="view-note">${esc(data.text)}</p>`;
  if (!body) body = '<div class="empty">Nothing to show.</div>';
  const cut = data.truncated ? '<p class="cap">partial list</p>' : "";
  return `<section class="card view-card"><div class="eyebrow">${esc(card.title)}</div>` + body + cut + '</section>';
}

function viewsPageSection(page) {
  const cards = Array.isArray(page.cards) ? page.cards : [];
  const body = cards.length ? cards.map(viewsCard).join("") : '<div class="empty">This page has no cards.</div>';
  return `<h2 class="section">${esc(page.title)}</h2>` + body;
}

function viewsRevisionLine(list) {
  const rows = Array.isArray(list) ? list : [];
  const latest = rows.length ? rows[rows.length - 1] : null;
  if (!latest) return "";
  if (latest.token_id != null) return "changed by agent token #" + latest.token_id + " at " + fmt.time(latest.at);
  return "changed by " + (latest.by || "owner") + " at " + fmt.time(latest.at);
}

async function viewsPage(q) {
  const raw = String(q.id || "home");
  const id = /^[a-z0-9-]{1,40}$/.test(raw) ? raw : "home";
  const base = "/api/views/" + encodeURIComponent(id);
  const [view, data, revs] = await Promise.all([get(base), get(base + "/data"), get(base + "/revisions")]);
  const pages = Array.isArray(data.pages) ? data.pages : [];
  const name = view.name || (pages[0] && pages[0].title) || "View";
  const body = pages.length ? pages.map(viewsPageSection).join("") : '<div class="empty">This view has no pages.</div>';
  const line = viewsRevisionLine(revs.revisions);
  const revision = line ? `<p class="cap">${esc(line)}</p>` : "";
  const undo = `<button class="btn" type="button" data-act="view-undo" data-id="${esc(id)}">Undo</button>`;
  const reset = id === "home" ? `<button class="btn quiet" type="button" data-act="view-reset" data-id="${esc(id)}">Reset</button>` : "";
  const actions = '<div class="btn-row">' + undo + reset + '</div>';
  const html = band(esc(name), { back: back("#/more", "More"), eyebrow: esc("Custom view") }) + revision + actions + body;
  remember("views/" + id, html);
  return html;
}

const QUEUE = { items: [], skipped: new Set() };
const CHECK_KIND = { merchant: "Category", series: "Repeats", bill: "On your list", receipt: "Receipt", match: "Receipt", statement: "Statement" };
async function checks() {
  const d = await get("/api/checks");
  QUEUE.items = d.items;
  const p = d.progress || { done_cents: 0, total_cents: 0, pct: 0, done_count: 0 };
  const pending = d.items.filter((c) => !QUEUE.skipped.has(c.key)).concat(d.items.filter((c) => QUEUE.skipped.has(c.key)));
  const cur = pending[0];
  const head = `<div class="card hero-card queue-head"><div class="hero-label"><span>Confirmed</span>${info("Check these", ["Biggest money first. Your answer becomes a rule for every past and future charge.", "New guesses show up here after a sync."])}</div>
    ${p.total_cents ? `<div class="hero">${esc(money0(p.done_cents))}</div>
    ${meter(p.done_cents, p.total_cents, { cls: "good", label: `${fmt.money(p.done_cents, { round: true })} of ${fmt.money(p.total_cents, { round: true })} confirmed` })}
    <div class="meter-ends"><span>${d.count ? `<b>${d.count}</b> to go` : "all done"}</span><span>of <b>${esc(money0(p.total_cents))}</b></span></div>` : `<div class="hero">${d.count ? d.count : "✓"}</div><div class="hero-sub">${d.count ? "to confirm" : "nothing to confirm"}</div>`}</div>`;
  let card = "";
  if (cur) {
    const g = cur.guess || (cur.category ? { category: cur.category, label: CATS.label[cur.category] || cur.category, confidence: cur.confidence } : null);
    const opts = (cur.options || []).slice(0, 3);
    const optBtn = (o, i) => `<button class="btn${i === 0 ? " primary" : ""}" data-act="q-answer" data-key="${esc(cur.key)}" data-action="${esc(o.action)}"${o.category ? ` data-category="${esc(o.category)}"` : ""}${o.bill_id ? ` data-bill="${esc(String(o.bill_id))}"` : ""}>${esc(o.label)}</button>`;
    const fallback = cur.kind === "merchant"
      ? [{ action: "confirm", label: g ? `Yes, ${g.label}` : "Looks right" }]
      : cur.kind === "series" ? [{ action: "bill", label: "Track as a bill" }, { action: "subscription", label: "Subscription" }, { action: "not_bill", label: "Not a bill" }]
        : [{ action: "card", label: "Paid by card" }, { action: "elsewhere", label: "Paid elsewhere" }, { action: "remove", label: "Remove" }];
    const buttons = (opts.length ? opts : fallback).map(optBtn).join("");
    const conf = g && g.confidence != null ? Math.round(g.confidence * 100) : null;
    card = `<div class="card qcard" data-check="${esc(cur.key)}">
      <div class="hero-label"><span class="eyebrow">${esc(CHECK_KIND[cur.kind] || "Check")} · ${esc(money0(cur.impact_cents ?? cur.cents))}</span>${info("Why this question", [cur.impact_basis, cur.what ? "Most likely: " + cur.what + "." : "", cur.reason, g && cur.kind === "merchant" ? `Best guess: ${CATS.path[g.category] || g.label}.` : ""], "Why this question")}</div>
      <div class="qtitle">${esc(cur.question)}</div>
      <div class="qmeta">${cur.merchant_key ? `<a class="pos" href="#/merchant?key=${encodeURIComponent(cur.merchant_key)}">${esc(cur.merchant)}</a>` : ""}${cur.count ? `<span>${cur.count}×</span>` : ""}${cur.cadence ? `<span>${esc(cur.cadence)}</span>` : ""}${conf != null ? `${meter(conf, 100, { thin: true, label: `${conf}% sure` })}<span>${conf}%</span>` : ""}</div>
      <div class="qbtns">${buttons}</div>
      ${cur.kind === "statement" && cur.more && cur.more.length ? disc("Another bill", "", `<div class="qbtns">${cur.more.map((o) => optBtn(o, 1)).join("")}</div>`) : ""}
      <div class="btn-row">${cur.kind === "merchant" ? `<button class="btn" data-act="q-other" data-key="${esc(cur.key)}" data-cat="${esc(g ? g.category : "")}">Something else</button>` : ""}<button class="btn quiet" data-act="q-skip" data-key="${esc(cur.key)}">Skip for now</button></div></div>`;
  }
  if (cur && receiptsOn() && (cur.kind === "receipt" || cur.kind === "match")) {
    const foot = `<div class="btn-row"><a class="btn" href="#/receipt?id=${esc(cur.receipt_id)}">Open receipt</a><button class="btn quiet" data-act="q-skip" data-key="${esc(cur.key)}">Skip for now</button></div>`;
    card = cur.kind === "receipt" ? receiptLinesCard(cur, foot) : matchCard(cur, { check: true, eyebrow: "Receipt", foot });
  }
  const rest = pending.slice(1);
  const html = `${band("Check these", { back: back("#/dashboard", "Home") })}${head}${card}
    ${rest.length ? `<div class="card list quiet-list">${disc("Up next", meta(String(rest.length), esc(money0(rest.reduce((a, c) => a + (c.impact_cents ?? c.cents ?? 0), 0)))), `<div class="list">${rest.slice(0, 30).map((c) => lrow({ lead: monogram(c.merchant, "sm"), eb: esc(CHECK_KIND[c.kind] || "Check"), t: esc(c.merchant), amt: esc(money0(c.impact_cents ?? c.cents)), chev: false })).join("")}</div>`, false, ["clock", "var(--amber)"])}</div>` : ""}
    <div class="card list quiet-list">${moreRow("What you've taught it", "with undo", 'data-sheet="taught"', "", ["check", "var(--accent)"])}</div>`;
  remember("checks", html);
  return html;
}

const LINK_ACTIVE = ["requested", "preparing", "ready", "exchanging", "syncing"];
let connPoll = null;
async function connections(q = {}) {
  clearTimeout(connPoll);
  const d = await get("/api/connections");
  const targetBytes = q.account && globalThis.crypto?.subtle ? await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`mh:${q.account}`)) : null;
  const targetId = targetBytes ? `a_${Array.from(new Uint8Array(targetBytes), b => b.toString(16).padStart(2, "0")).join("").slice(0, 8)}` : q.account;
  const L = d.link || { state: "idle" };
  const active = LINK_ACTIVE.includes(L.state);
  const pillFor = (inst) => {
    if (active && L.institution === inst.id) return `<span class="spill busy">${esc(L.state === "ready" ? "waiting for Plaid" : L.state === "syncing" ? "syncing" : "connecting")}</span>`;
    return inst.status === "ok" ? `<span class="spill ok">${esc(inst.status_text || "synced")}</span>` : inst.status === "syncing" ? `<span class="spill busy">syncing</span>` : `<span class="spill warn">${esc(inst.status_text || "needs attention")}</span>`;
  };
  const acct = (a) => lrow({ attrs: `data-href="#/account?id=${encodeURIComponent(a.id === targetId ? q.account : a.id)}"${a.id === targetId && a.balance_cents == null ? ' tabindex="-1"' : ""}`, cls: a.balance_cents == null ? `conn-missing${a.id === targetId ? " connection-review" : ""}` : "", lead: tile(ACCOUNT_ICON(a), acctColor(a)), eb: esc(a.subtype || a.type), t: esc(a.name),
    s: a.balance_cents == null ? "Balance not reported by your bank · not counted in totals" : meta(a.mask ? `·· ${esc(a.mask)}` : "", a.type === "credit" ? "owed" : a.available_cents != null && a.available_cents !== a.balance_cents ? `${esc(money0(a.available_cents))} available` : ""),
    extra: a.balance_cents == null && a.id === targetId ? '<p class="cap connection-help">Try refreshing later. This connection has not provided a balance.</p>' : "", amt: esc(money0(a.balance_cents)) });
  const inst = (i) => `<div class="card bank" data-inst="${esc(i.id)}"><div class="bank-head">${monogram(i.name)}<div class="main"><div class="t">${esc(i.name)}</div><div class="s">${i.accounts.length} account${i.accounts.length === 1 ? "" : "s"}</div></div>${pillFor(i)}</div>
    <div class="list">${i.accounts.map(acct).join("") || `<div class="sub">No accounts shared yet.</div>`}</div>
    <div class="btn-row">${(i.actions || []).includes("reconnect") ? `<button class="btn primary" data-act="link" data-mode="reconnect" data-inst="${esc(i.id)}" ${active ? "disabled" : ""}>Reconnect</button>` : ""}${(i.actions || []).includes("add_accounts") ? `<button class="btn" data-act="link" data-mode="add_accounts" data-inst="${esc(i.id)}" ${active ? "disabled" : ""}>Add accounts</button>` : ""}</div></div>`;
  const helperOff = d.helper && d.helper.installed === false;
  const bankCost = (d.cost && d.cost.add_bank) || {};
  const status = active ? `<div class="banner info link-status" role="status"><span>${esc(L.message || ({ requested: "Asking for a secure Plaid session…", preparing: "Preparing Plaid…", ready: "Plaid is ready.", exchanging: "Saving the connection…", syncing: "Bringing in the new accounts…" }[L.state]))}</span>${L.state === "ready" ? `<a class="btn" href="/connect?id=${encodeURIComponent(L.id)}">Open Plaid</a>` : `<span class="spinner" aria-hidden="true"></span>`}</div>`
    : L.state === "done" && L.result ? `<div class="banner info" role="status">${esc(L.result.new_accounts ? `${L.result.new_accounts} account${L.result.new_accounts === 1 ? "" : "s"} added` : "Connection updated")}${L.result.transactions_added ? ` · ${L.result.transactions_added} transactions` : ""}.</div>`
      : ["failed", "expired"].includes(L.state) ? `<div class="banner" role="status">${esc(L.error || (L.state === "expired" ? "The Plaid session timed out." : "That didn't finish."))} Nothing changed.</div>` : "";
  const body = d.institutions.length ? d.institutions.map(inst).join("")
    : `<div class="card empty-state">${monogram("+")}<div class="title">No banks yet</div><p class="sub">You choose which accounts Plaid shares.</p></div>`;
  const html = `${band("Connections", { back: back("#/more", "Accounts"), flat: true, info: info("Accounts & connections", ["Balances are each bank's reported figures.", "Plaid's sign-in happens in Plaid's own window; this app never sees your bank password, and the server never holds a Plaid key."], "How connections work") })}
    ${helperOff ? `<div class="banner">Not set up on the server yet: adding is off</div>` : ""}
    ${status}${body}
    <div class="card add-bank tap" data-sheet="add-bank" ${helperOff || active || !bankCost.available ? 'aria-disabled="true"' : ""}><span class="mono plus" aria-hidden="true">+</span><div class="main"><div class="t">Add a bank</div><div class="s">${esc(bankCost.label || "Cost not confirmed yet")}</div></div><span class="chev" aria-hidden="true">›</span></div>`;
  state.conn = d;
  if (active) connPoll = setTimeout(() => { if (state.route.tab === "connections") route(); }, L.state === "ready" ? 5000 : 1500);
  return html;
}
async function startLink(mode, inst, extra = {}) {
  const r = await api("POST", "/api/connections/link", { mode, ...(inst ? { institution: inst } : {}), ...extra });
  const L = r.link || r;
  if (r.error && !L.id) { toast(r.error); return false; }
  if (L.state && !LINK_ACTIVE.includes(L.state) && L.state !== "requested") { toast(L.error || "Could not start"); return route(); }
  location.href = "/connect?id=" + encodeURIComponent(L.id);
}

async function categories() {
  const d = await get("/api/taxonomy");
  const rows = d.nodes.filter((n) => !n.archived).map((n) => `<div class="row node d${n.depth}" data-sheet="node-edit" data-id="${esc(n.id)}"><span class="dotc" style="--c:${catColor(n.id)}"></span><div class="main">${n.depth === 0 ? `<div class="eb">${esc(CATS.roles.find((r) => r.id === n.role)?.label || n.role)}</div>` : ""}<div class="t">${esc(n.label)}</div></div><span class="cap">${n.txn_count}</span><span class="chev" aria-hidden="true">›</span></div>`).join("");
  const html = `${band("Categories", { back: back("#/spending", "Spending"), info: info("Categories", ["Tap one to rename, move or merge it.", "The tree is yours; the app only proposed what the data showed."], "About categories") })}
    <div class="card list">${rows}</div><div class="btn-row"><button class="btn" data-sheet="node-edit" data-id="">Add a category</button></div>`;
  remember("categories", html);
  return html;
}

const receiptsOn = () => !!(state.meta && state.meta.receipts);
const R_SESSION_MS = 170 * 1000;
const R_STATE = { received: "saved, not read", needs_look: "needs a look", linked: "matched", pending_hint: "waiting for the bank", decoded: "waiting for the bank", asked: "asked", unmatched: "no match", duplicate: "duplicate", deleted: "deleted" };
const R_COUNTING = ["decoded", "linked", "pending_hint", "asked", "unmatched"];
const R_SRC = { line: "your edit", upc: "your rule", store_name: "your rule", name: "your rule", seed: "built-in", flag: "tax letter", store_default: "store default" };
const R_CHECKS = { items_subtotal: "items = subtotal", subtotal_tax_total: "subtotal + tax = total", tax_rates: "tax on the taxed lines", items_sold: "item count", tenders: "payment = total", upc: "barcodes" };
const R_MAX_BYTES = 15 * 1024 * 1024;
const R_ERR = { offline: "Offline: not sent", 0: "No connection: not sent", 409: "Too many photos for one receipt", 413: "Too big: 15 MB at most",
  415: "Not a receipt: a photo or PDF", 429: "Too many today: try tomorrow", 507: "Server storage nearly full" };
const R_LINKED = "Matched to a bank charge: tap “Not this charge” first";
const rErr = (code) => R_ERR[code] || `Not saved (error ${code})`;
const rStore = (s) => !s || s === "generic" ? "Receipt" : s.split(/\s+/).map((w) => w.slice(0, 1).toUpperCase() + w.slice(1).toLowerCase()).join(" ");
const rStatus = (r) => r.status;
const rState = (st, o = {}) => `${st === "linked" ? `<span class="${o.band ? "" : "pos"}" aria-hidden="true">✓ </span>` : ""}<span class="${!o.band && (st === "needs_look" || st === "asked") ? "warn" : ""}">${esc(R_STATE[st] || st)}</span>`;
const plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
const rCents = (it) => (it.line_cents || 0) - (it.discount_cents || 0) + (it.tax_cents || 0);

const R_ACCEPT = "image/jpeg,image/png,image/heic,image/heif,application/pdf,.jpg,.jpeg,.png,.heic,.heif,.pdf";
const R_EXT = { jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", heic: "image/heic", heif: "image/heic", pdf: "application/pdf" };
const rMime = (f) => { const t = (f.type || "").toLowerCase(); return t === "image/heif" || t === "image/jpg" ? R_EXT[t.slice(6)] : t || R_EXT[(f.name || "").split(".").pop().toLowerCase()] || "application/octet-stream"; };
const UP = { busy: false, fresh: false, session: null, last: 0, queue: [], code: null };
function rInput() {
  let inp = $("#receipt-file");
  if (inp) return inp;
  inp = document.createElement("input");
  Object.assign(inp, { type: "file", id: "receipt-file", accept: R_ACCEPT, multiple: true, className: "file-hidden", tabIndex: -1 });
  inp.setAttribute("aria-hidden", "true");
  inp.addEventListener("change", () => { const files = [...inp.files]; inp.value = ""; if (files.length) uploadReceipts(files); });
  $("#app").appendChild(inp);
  return inp;
}
const rAddBtn = (label, cls, o = {}) => { rInput(); return `<label class="${cls} radd-btn" for="receipt-file" role="button" tabindex="0" data-radd="${o.fresh ? "fresh" : "1"}"${UP.busy ? ' aria-disabled="true"' : ""}${o.aria ? ` aria-label="${esc(o.aria)}"` : ""}>${icon("receipt")}${label ? `<span>${esc(label)}</span>` : ""}</label>`; };
function rBusy(on) {
  const inp = $("#receipt-file"); if (inp) inp.disabled = on;
  document.querySelectorAll("[data-radd]").forEach((l) => { if (on) l.setAttribute("aria-disabled", "true"); else l.removeAttribute("aria-disabled"); });
}
const rId = () => { const a = new Uint8Array(12); crypto.getRandomValues(a); return Array.from(a, (b) => b.toString(16).padStart(2, "0")).join(""); };
function rSession(fresh) {
  let s = UP.session ? { id: UP.session, at: UP.last } : store.get("mh-receipt-session", null);
  if (fresh || !s || !s.id || Date.now() - (s.at || 0) > R_SESSION_MS) s = { id: rId(), at: 0 };
  UP.session = s.id; UP.last = s.at;
  return s.id;
}
async function uploadReceipts(files, o = {}) {
  if (UP.busy || !files.length) return;
  UP.busy = true; rBusy(true);
  const session = rSession(o.fresh ?? UP.fresh); UP.fresh = false;
  const total = files.length;
  let sent = 0, res = null, code = null;
  try {
    for (const f of files) {
      rSheet({ phase: "sending", n: sent, total });
      if (f.size > R_MAX_BYTES) { code = 413; break; }
      if (navigator.onLine === false) { code = "offline"; break; }
      let r;
      try {
        r = await window.mhSessionFetch("/api/receipts/upload?session=" + encodeURIComponent(session), { method: "POST", body: f, headers: { "Content-Type": rMime(f) }, credentials: "same-origin" });
      } catch { code = 0; break; }
      if (r.status === 401) { purgeLocal(); closeSheet(); showLogin(); return; }
      const data = await r.json().catch(() => ({}));
      if (r.status !== 201) { code = r.status; break; }
      res = data; sent += 1; UP.last = Date.now();
      store.set("mh-receipt-session", { id: session, at: UP.last });
    }
  } finally { UP.busy = false; rBusy(false); }
  UP.queue = code === null ? [] : files.slice(sent); UP.code = code;
  rSheet(code === null ? { phase: "done", res } : { phase: "error", code, sent, total, res });
  if (["receipts", "receipt", "dashboard"].includes(state.route.tab)) route();
}
function rSheet(s) {
  let body;
  if (s.phase === "sending") {
    body = `${head("Sending")}${meter(s.n + 0.5, s.total, { label: `photo ${s.n + 1} of ${s.total}` }).replace('class="meter"', 'class="meter rprog"')}
      <div class="meter-ends"><span>photo <b>${s.n + 1}</b> of <b>${s.total}</b></span></div>`;
  } else if (s.phase === "done") {
    const r = s.res;
    body = `${head(`Receipt #${esc(r.id)}`)}${meter(r.photos, r.photos, { cls: "good", label: `${plural(r.photos, "photo")} saved` })}
      <div class="meter-ends" data-upload-done="${esc(r.id)}"><span><b>${esc(r.photos)}</b> ${r.photos === 1 ? "photo" : "photos"}</span><span class="pos">✓ saved</span></div>
      <p class="cap" data-upload-note>Saved. Reading receipts is not set up yet.</p>
      <div class="btn-row">${rAddBtn("Another photo", "btn")}<a class="btn primary" href="#/receipt?id=${esc(r.id)}" data-act="close">Open</a></div>
      <div class="btn-row">${rAddBtn("New receipt", "btn quiet", { fresh: true })}</div>`;
  } else {
    const c = s.code, again = c === "offline" || c === 0 || c === 429 || c === 507;
    body = `${head(s.sent ? "Partly sent" : "Not sent", s.sent ? esc(`${s.sent} of ${s.total} on receipt #${s.res.id}`) : "")}
      <div class="banner" role="alert" data-upload-error="${esc(String(c))}">${esc(rErr(c))}</div>
      <div class="btn-row">${c === 409 ? `<button class="btn primary" data-act="r-retry" data-fresh="1">New receipt</button>`
        : again ? `<button class="btn primary" data-act="r-retry">Try again</button>` : c === 413 || c === 415 ? rAddBtn("Try another", "btn primary") : ""}<button class="btn" data-act="close">Close</button></div>`;
  }
  const open = $("#sheet-root .sheet[data-upload]");
  if (open) { open.innerHTML = `<div class="grab"></div>${body}`; return; }
  openSheet(body);
  $("#sheet-root .sheet").dataset.upload = "1";
}

function itemRow(rid, it, o = {}) {
  const id = `${rid}:${it.line}`, cat = it.category;
  const attrs = o.teach ? `data-sheet="item" data-id="${esc(id)}" ${teachAttrs("item", id)}` : "";
  return lrow({ cls: "ritem", attrs, lead: cat ? catTile(cat) : tile("question", "var(--ink3)"), eb: esc(cat ? CATS.label[cat] || cat : "no category"),
    t: `${esc(it.description || it.raw_text || "Item")}${it.qty > 1 ? ` ×${esc(it.qty)}` : ""}`,
    s: meta(esc(R_SRC[it.cat_source] || "not filed"), it.confidence === "unconfirmed" ? `<span class="warn">unconfirmed</span>` : ""),
    amt: esc(fmt.money(o.cents ?? rCents(it), { cents: true })), chev: !!o.teach });
}
const chargeRow = (t, attrs = "", o = {}) => lrow({ cls: "rcharge", attrs, lead: avatar(t.merchant, t.merchant_key), eb: t.pending ? "pending" : esc(o.eb || "posted"),
  t: esc(t.merchant), s: meta(esc(fmt.date(t.date, { short: true })), t.account ? esc(t.account) : ""), amt: esc(fmt.money(t.amount_cents, { cents: true })), chev: o.chev !== false });
const R_PART_COLORS = ["var(--c-groceries)", "var(--c-shopping)", "var(--c-utilities)", "var(--c-dining)", "var(--c-personal)", "var(--c-transport)", "var(--c-fun)", "var(--c-health)",
  "var(--c-rent)", "var(--c-subscriptions)", "var(--c-insurance)", "var(--c-debt)", "var(--c-fees)", "var(--c-income)"];
const R_ASK = { amount: "Posted at another amount", user_split: "Use the receipt's split?", user_category: "Use the receipt's category?", lines: "Net the return?" };
const R_HOW = ["A receipt matches a bank charge of the same amount from the same store, from a day before the purchase to five days after.",
  "A charge splits only once it posts; while it is pending the receipt waits.", "Every answer can be undone."];
function matchCard(c, o = {}) {
  const own = c.reason === "user_split" || c.reason === "user_category";
  const links = c.options.filter((x) => x.action === "link" && x.transaction_id && !own);
  const title = R_ASK[c.reason] || (links.length ? "Which charge?" : "Charge left the bank");
  const rows = (own ? c.options.filter((x) => x.action === "link").slice(0, 1) : links).map((x) =>
    chargeRow({ merchant: x.merchant, date: x.date, pending: x.pending, amount_cents: x.amount_cents, account: (x.label || "").split(" · ")[2] },
      own ? "" : `role="button" tabindex="0" data-act="r-answer" data-action="link" data-id="${esc(x.id)}"${o.check ? ` data-key="${esc(c.key)}"` : ""}`, { chev: !own })).join("");
  const btns = c.options.filter((x) => !(x.action === "link" && !own)).map((x) => x.action === "later"
    ? `<button class="btn" data-act="r-later" data-key="${esc(c.key)}">${esc(x.label)}</button>`
    : `<button class="btn${own && x.action === "link" ? " primary" : ""}" data-act="r-answer" data-action="${esc(x.action)}" data-id="${esc(x.id)}"${o.check ? ` data-key="${esc(c.key)}"` : ""}>${esc(x.label)}</button>`).join("");
  return `<div class="card qcard rmatch" data-match="${esc(c.key)}" data-reason="${esc(c.reason || "")}">
    <div class="hero-label"><span class="eyebrow">${esc(o.eyebrow || "Bank charge")}${o.check ? ` · ${esc(fmt.money(c.total_cents, { cents: true }))}` : ""}</span>${info("How it's matched", [c.question, ...R_HOW], "How it's matched")}</div>
    <div class="qtitle">${esc(title)}</div>${c.later ? `<div class="qmeta rwait"><svg viewBox="0 0 24 24" role="img" aria-label="waiting">${ICONS.clock}</svg><span>kept waiting</span></div>` : ""}
    ${rows ? `<div class="list rcands">${rows}</div>` : ""}<div class="qbtns">${btns}</div>${o.foot || ""}</div>`;
}
function receiptLinesCard(c, foot = "") {
  return `<div class="card qcard rlines" data-check="${esc(c.key)}">
    <div class="hero-label"><span class="eyebrow">Receipt · ${esc(money0(c.impact_cents))}</span>${info("Why this question", [c.question, c.impact_basis], "Why this question")}</div>
    <div class="qtitle">${esc(c.merchant === "the store" ? "Receipt" : c.merchant)}</div>
    <div class="list ritems">${c.lines.map((ln) => itemRow(c.receipt_id, ln, { teach: true, cents: ln.cents })).join("")}</div>${foot}</div>`;
}

async function receiptsView() {
  const d = await get("/api/receipts");
  const add = `<div class="card radd">${rAddBtn("Add receipt", "btn primary block")}</div>`;
  if (!d.items.length) {
    const html = `${band("Receipts", { back: back("#/dashboard", "Home") })}<div class="card radd" data-empty="receipts"><div class="empty">No receipts yet</div>${rAddBtn("Add receipt", "btn primary block")}</div>`;
    remember("receipts", html);
    return html;
  }
  const month = state.today.slice(0, 7);
  const toCheck = d.items.filter((r) => r.status === "asked" || r.status === "needs_look").length;
  const mine = d.items.filter((r) => R_COUNTING.includes(r.status) && (r.purchased_at || "").slice(0, 7) === month);
  const sum = mine.reduce((a, r) => a + (r.total_cents || 0), 0);
  const tiles = `<div class="kpis">${kpi("To check", toCheck ? `<span class="warn">${toCheck}</span>` : "0", { k: "r-check" })}
    ${kpi("This month", esc(fmt.money(sum)), { k: "r-month", sub: plural(mine.length, "receipt") })}</div>`;
  const row = (r) => {
    const st = rStatus(r);
    const when = fmt.date(r.purchased_at || r.created_at, { short: true });
    return lrow({ attrs: `data-href="#/receipt?id=${r.id}" data-receipt="${r.id}" data-state="${esc(st)}"`, lead: r.store ? monogram(rStore(r.store)) : tile("receipt", "var(--ink3)"),
      eb: rState(st), t: esc(rStore(r.store)),
      s: meta(esc(when), r.total_cents != null ? esc(fmt.money(r.total_cents, { cents: true })) : "", r.item_count ? plural(r.item_count, "item") : plural(r.photos, "photo")) });
  };
  const how = info("Receipts", ["To check: receipts that wait for your answer, or whose numbers don't add up yet.", "This month: the totals of this month's receipts, by purchase date. A duplicate, or a receipt that doesn't add up yet, doesn't count."]);
  const html = `${band("Receipts", { back: back("#/dashboard", "Home"), info: how })}${add}${tiles}<div class="card list" id="receipt-list">${d.items.map(row).join("")}</div>`;
  remember("receipts", html);
  return html;
}

async function receiptPage(q) {
  const r = await get(`/api/receipts/${encodeURIComponent(q.id || "")}`);
  const st = rStatus(r), store = rStore(r.store), backLink = back("#/receipts", "Receipts");
  if (r.status === "deleted") return `${band(esc(store), { back: backLink, eyebrow: rState("deleted", { band: true }) })}<div class="card"><div class="empty">Deleted</div></div>`;
  const proven = R_COUNTING.includes(r.status);
  const checks = Object.entries((r.checks && r.checks.checks) || {}).filter(([, v]) => v != null).map(([k, v]) => `${v ? "✓" : "✕"} ${R_CHECKS[k] || k}`);
  const read = r.total_cents != null;
  const why = (r.checks && r.checks.reason) || "";
  const bad = (r.status === "needs_look" && !read) || why.startsWith("file refused");
  const whyText = why.replace(/^file refused:? ?/, "") || "nothing could be read";
  const heroInfo = bad ? info("Why", [`${whyText[0].toUpperCase()}${whyText.slice(1)}.`, "Nothing from it counts."], "Why")
    : info("How it adds up", read ? [`Subtotal ${fmt.money(r.subtotal_cents, { cents: true })} · tax ${fmt.money(r.tax_cents, { cents: true })} · total ${fmt.money(r.total_cents, { cents: true })}`, ...checks,
    proven ? "The numbers add up, so this receipt counts." : r.checks && r.checks.reason ? `Doesn't add up yet: ${r.checks.reason}.` : st === "duplicate" ? "A second copy of another receipt: it doesn't count." : "Doesn't add up yet: nothing from it counts."]
    : ["Photos sent within 3 minutes join one receipt.", "Saved. Reading receipts is not set up yet."], "How it adds up");
  const hero = `<div class="card hero-card rhead" data-receipt="${r.id}" data-state="${esc(st)}">
      <div class="hero-label"><span>${read ? "Total" : bad ? "File" : "Photos"}</span>${heroInfo}</div>
      ${bad ? `<div class="rbad" data-refused>${tile("alert", "var(--amber)")}<span>Can't read this file</span></div>`
        : `<div class="hero" data-n="total">${read ? esc(fmt.money(r.total_cents, { cents: true })) : esc(String(r.files.length))}</div>`}
      <div class="hero-sub">${read ? meta(esc(fmt.date(r.purchased_at, { short: true })), plural(r.items.length, "item"), proven || st === "duplicate" ? "" : `<span class="warn">unconfirmed</span>`) : `sent ${esc(fmt.time(r.created_at))}`}</div></div>`;
  const ch = r.charge;
  let action = r.match ? matchCard(r.match) : "";
  if (!action && ch && ch.state === "pending_hint" && ch.found) {
    action = `<div class="card qcard rmatch" data-match="pending:${r.id}">
      <div class="hero-label"><span class="eyebrow">Likely match</span>${info("How it's matched", R_HOW, "How it's matched")}</div>
      <div class="qtitle">Waiting to post</div><div class="list rcands">${chargeRow(ch, "", { chev: false })}</div>
      <div class="qbtns"><button class="btn" data-act="r-answer" data-action="unlink" data-id="${r.id}">Not this charge</button></div></div>`;
  }
  if (!action && st === "duplicate" && r.duplicate_of) action = actionCard(`data-href="#/receipt?id=${esc(r.duplicate_of)}"`, "Duplicate", `Same as receipt #${esc(r.duplicate_of)}`, "receipt");
  let split = "";
  if (ch && ch.state === "linked") {
    const parts = (ch.parts || []).length ? ch.parts.map((p) => ({ category: p.category, cents: Math.abs(p.amount_cents) }))
      : ch.category ? [{ category: ch.category, cents: Math.abs(ch.amount_cents || 0) }] : [];
    const sum = parts.reduce((a, p) => a + p.cents, 0);
    const used = new Set();
    for (const p of parts) { p.c = [catColor(p.category), ...R_PART_COLORS].find((c) => !used.has(c)) || catColor(p.category); used.add(p.c); }
    const label = ch.split_by === "user" ? "Your split" : (ch.parts || []).length ? "Split" : ch.category_source === "receipt" ? "Category" : "Your category";
    split = `<div class="card rsplit" data-sum="${sum}"><div class="hero-label"><span>${label}</span>${info("On the bank charge", [
        ch.split_by === "user" ? "You split this charge yourself; your split stays." : (ch.parts || []).length ? "The receipt's lines by category, tax shared over the taxed lines. The parts add up to the charge." : "",
        ch.category_source && ch.category_source !== "receipt" && !(ch.parts || []).length ? "Your own category on this charge wins over the receipt's." : ""], "About the split")}</div>
      ${parts.length ? `<div class="split" role="img" aria-label="${esc(parts.map((p) => `${CATS.label[p.category] || p.category} ${fmt.money(p.cents, { cents: true })}`).join(", "))}">${parts.map((p) => `<i style="flex:${p.cents} 1 0;background:${p.c}"></i>`).join("")}</div>
      <div class="legend" data-legend="split">${parts.map((p) => `<span style="--c:${p.c}" data-cents="${p.cents}"><b>${esc(fmt.money(p.cents, { cents: true }))}</b> ${esc(CATS.label[p.category] || p.category)}</span>`).join("")}</div>` : ""}
      <div class="list rcands">${ch.found ? chargeRow(ch, `data-href="#/transactions?merchant=${encodeURIComponent(ch.merchant_key)}&txn=${encodeURIComponent(ch.transaction_id)}" data-charge="${esc(ch.transaction_id)}"`, { eb: "bank charge" })
        : lrow({ lead: tile("clock", "var(--ink3)"), eb: "bank charge", t: "Not in the bank's list", chev: false })}</div>
      <div class="btn-row"><button class="btn quiet" data-act="r-answer" data-action="unlink" data-id="${r.id}">Not this charge</button></div></div>`;
  }
  const items = r.items.length ? `<h2 class="section">Items <span class="sec-note">${r.items.length}</span></h2><div class="card list ritems">${r.items.map((it) => itemRow(r.id, it, { teach: proven })).join("")}</div>` : "";
  const wait = bad ? `<div class="rphoto-wait bad" data-photo-bad>${icon("alert")}<span>unreadable</span></div>`
    : `<div class="rphoto-wait" data-photo-wait>${icon("receipt")}<span>not read yet</span></div>`;
  const photoUrl = (f) => `/api/receipts/${r.id}/photo?seq=${f.seq}`;
  const photos = r.files.length ? `<h2 class="section">${r.files.length > 1 ? "Photos" : "Photo"}</h2><div class="card rphotos">${r.files.map((f) => f.photo
    ? `<button type="button" class="rphoto" data-act="r-photo" data-src="${esc(photoUrl(f))}" aria-label="Open photo ${f.seq}"><img src="${esc(photoUrl(f))}" alt="Receipt photo ${f.seq}"></button>` : wait).join("")}</div>` : "";
  const linked = r.links.some((l) => l.state === "linked");
  const del = `<div class="btn-row rdel">${bad ? rAddBtn("Try another", "btn primary", { fresh: true }) : ""}<button class="btn quiet" data-act="r-delete" data-id="${r.id}" data-linked="${linked ? 1 : 0}">Delete receipt</button></div>`;
  const html = `${band(esc(store), { back: backLink, eyebrow: rState(st, { band: true }) })}${hero}${action}${split}${items}${photos}${del}`;
  remember("receipt", html);
  return html;
}

function rDeleteSheet(id, linked) {
  openSheet(`${head("Delete receipt?")}${linked ? `<div class="banner" data-delete-refused>${esc(R_LINKED)}</div>` : ""}
    <p class="sheet-p rdel-q">Delete this receipt and its photo? This can't be undone.</p>
    <div class="btn-row"><button class="btn${linked ? "" : " primary"}" data-act="r-delete-go" data-id="${esc(id)}">Delete</button><button class="btn${linked ? " primary" : ""}" data-act="close">Cancel</button></div>`);
}
async function rDelete(t) {
  t.disabled = true;
  const r = await api("POST", `/api/receipts/${encodeURIComponent(t.dataset.id)}/delete`);
  if (r && r.status === "deleted") { closeSheet(); toast("Deleted"); location.hash = "#/receipts"; return; }
  if (!$(".sheet [data-delete-refused]")) $(".sheet .rdel-q").insertAdjacentHTML("beforebegin", `<div class="banner" data-delete-refused>${esc(R_LINKED)}</div>`);
  toast(R_LINKED); t.disabled = false;
}
async function teachItem(id) {
  const [rid, line] = String(id).split(":");
  const r = await get(`/api/receipts/${encodeURIComponent(rid)}`);
  const it = r.items.find((x) => String(x.line) === line);
  if (!it) return toast("Not found");
  const cat = it.category;
  state.itemScope = state.itemScope || "everywhere";
  const scopes = [["everywhere", "Everywhere"], ["store", "This store"], ["this", "This line"]];
  openSheet(`${head(esc(it.description || it.raw_text || "Item"), esc(meta(rStore(r.store), fmt.money(rCents(it), { cents: true }))))}
    <div class="cat-line">${cat ? pill(cat, { path: true }) : ""}<span class="cap">${esc(meta(R_SRC[it.cat_source] || "not filed", it.confidence === "unconfirmed" ? "unconfirmed" : ""))}</span></div>
    <div class="seg rscope" role="group" aria-label="Apply to">${scopes.map(([k, l]) => `<button type="button" data-act="i-scope" data-scope="${k}" class="${state.itemScope === k ? "on" : ""}" aria-pressed="${state.itemScope === k}">${l}</button>`).join("")}</div>
    <div class="tgrid">${cat && it.confidence === "unconfirmed" ? tbtn(`✓ Yes, ${esc(CATS.label[cat] || cat)}`, `data-act="i-yes" data-id="${esc(id)}" data-cat="${esc(cat)}"`, "ok") : ""}${tbtn(cat ? "Wrong category" : "Pick a category", `data-act="i-pick" data-id="${esc(id)}" data-cat="${esc(cat || "")}"`)}</div>`);
}
document.addEventListener("keydown", (e) => {
  const l = e.target.closest && e.target.closest("[data-radd]");
  if (l && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); l.click(); }
});
document.addEventListener("click", (e) => {
  const l = e.target.closest("[data-radd]"); if (!l) return;
  if (UP.busy) { e.preventDefault(); return; }
  UP.fresh = l.dataset.radd === "fresh";
});
document.addEventListener("error", (e) => {
  const img = e.target;
  if (img && img.tagName === "IMG" && img.closest(".rphoto")) img.closest(".rphoto").outerHTML = `<div class="rphoto-wait" data-photo-wait>${icon("receipt")}<span>not read yet</span></div>`;
}, true);

function openSheet(html, onOpen, layer = false) {
  clearToast();
  const from = document.activeElement && !document.activeElement.closest("#sheet-root, #layer-root") ? document.activeElement : state.sheetBack;
  if (layer) closeLayer(); else closeSheet();
  let root = $("#sheet-root");
  if (layer) {
    state.layerBack = document.activeElement;
    root = document.createElement("div"); root.id = "layer-root"; $("#app").appendChild(root);
    $("#sheet-root").inert = true;
    root.addEventListener("click", (e) => { if (e.target.closest("[data-layer-close]")) closeLayer(); });
  } else state.sheetBack = from;
  const titleId = layer ? "layer-title" : "sheet-title", close = layer ? "data-layer-close" : 'data-act="close"';
  if (layer) html = html.replaceAll('data-act="close"', close);
  root.innerHTML = `<div class="sheet-back${layer ? " layer" : ""}" ${close}></div><div class="sheet${layer ? " layer" : ""}" tabindex="-1" role="dialog" aria-modal="true"${/class="title"/.test(html) ? ` aria-labelledby="${titleId}"` : ""}><div class="grab"></div>${html.replace('class="title"', `class="title" id="${titleId}"`)}</div>`;
  document.body.style.overflow = "hidden";
  if (onOpen) onOpen(root);
  if (!root.contains(document.activeElement)) $(".sheet", root).focus({ preventScroll: true });
}
function closeSheet() {
  closeLayer(); const root = $("#sheet-root"), had = !!root.innerHTML; root.innerHTML = ""; document.body.style.overflow = "";
  const back = state.sheetBack; state.sheetBack = null;
  if (had && back && back.isConnected && back.focus) back.focus({ preventScroll: true });
}
async function dismissSheet() {
  if ($("#layer-root")) return closeLayer();
  const txn = $("#sheet-root .sheet")?.dataset.returnTxn;
  const day = $("#sheet-root .sheet")?.dataset.returnDay;
  closeSheet();
  if (day) return sheets["calendar-day"]({ dataset: { date: day } });
  if (txn) await teach("txn", txn);
}
const head = (title, sub) => `<div class="sheet-head"><div><div class="title">${title}</div>${sub ? `<div class="sub">${sub}</div>` : ""}</div><button class="close" data-act="close" aria-label="Close">×</button></div>`;
const CATIX = { ix: null, hints: null, at: 0, local: [] };
function loadCatHints(force) {
  if (!force && CATIX.hints && Date.now() - CATIX.at < 60000) return Promise.resolve(CATIX.hints);
  return get("/api/category-hints").then((h) => { CATIX.hints = h; CATIX.at = Date.now(); CATIX.ix = null; return h; }).catch(() => CATIX.hints);
}
function catIndex() {
  if (!CATIX.ix) CATIX.ix = MHCatSearch.build(CATS.list, CATIX.hints || {});
  return CATIX.ix;
}
const SEARCH_SVG = `<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6.5" fill="none" stroke="currentColor" stroke-width="2.2"/><path d="m16 16 4.5 4.5" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></svg>`;
const catParent = (id) => { const p = CATS.parent[id]; return p ? CATS.label[p] || "" : ""; };
const catName = (id) => id ? `${CATS.label[id] || id}${catParent(id) ? " · " + catParent(id) : ""}` : "";
function csRow(r, current) {
  const hi = (t, rs) => MHCatSearch.highlight(t, rs, esc);
  return `<button type="button" role="option" data-cat="${esc(r.id)}" class="cs-row${r.id === current ? " on" : ""}" style="--c:${catColor(r.id)}" aria-selected="${r.id === current}">`
    + `<span class="cs-txt"><span class="cs-l1"><span class="cs-t">${hi(r.label, r.hl)}</span>${r.parent ? `<span class="cs-p">${hi(r.parent, r.phl)}</span>` : ""}</span>`
    + `${r.alias ? `<span class="cs-a">${hi(r.alias.text, r.alias.hl)}</span>` : ""}</span></button>`;
}
const csHead = (t) => `<div class="cs-h">${esc(t)}</div>`;
const plain = (id) => ({ id, label: CATS.label[id] || id, parent: catParent(id), hl: [], phl: [] });
function csList(q, o) {
  const ok = (id) => CATS.byId[id] && !CATS.byId[id].archived && o.allow(id);
  if (!q.trim()) {
    const h = CATIX.hints || {};
    const recent = [...new Set([...CATIX.local, ...(h.recent || [])])].filter(ok).slice(0, 4);
    const top = (h.top || []).filter((id) => ok(id) && !recent.includes(id)).slice(0, 6 - Math.min(recent.length, 2));
    let html = "";
    if (recent.length) html += csHead("Recent") + recent.map((id) => csRow(plain(id), o.current)).join("");
    if (top.length) html += csHead("Most used") + top.map((id) => csRow(plain(id), o.current)).join("");
    const tree = CATS.list.filter((c) => ok(c.id));
    html += (recent.length || top.length ? csHead("All") : "") + tree.map((c) => `<button type="button" role="option" data-cat="${esc(c.id)}" class="cs-row tree d${c.depth}${c.id === o.current ? " on" : ""}" style="--c:${catColor(c.id)}"><span class="cs-t">${esc(c.label)}</span></button>`).join("");
    return { html, first: null };
  }
  const res = MHCatSearch.search(catIndex(), q, { filter: ok, limit: 40 });
  const typed = q.trim().replace(/\s+/g, " ").slice(0, 40);
  const create = o.create && !res.exact && typed.length >= 2
    ? `<button type="button" class="cs-row cs-new" data-cs-create><span class="cs-t">Create “${esc(typed)}”</span></button>` : "";
  if (res.results.length) return { html: res.results.map((r) => csRow(r, o.current)).join("") + create, first: res.results[0].id };
  const near = res.closest.length ? csHead("Closest") + res.closest.map((r) => csRow(r, o.current)).join("")
    : csHead("Most used") + ((CATIX.hints || {}).top || []).filter(ok).slice(0, 3).map((id) => csRow(plain(id), o.current)).join("");
  return { html: `<div class="cs-none">No match</div>${near}${create}`, first: null };
}
function mountCatSearch(host, o) {
  const allow = o.allow || (() => true);
  const opts = { ...o, allow };
  const what = o.what || "categories";
  host.insertAdjacentHTML("beforeend", `<div class="cs" data-picker${o.list ? ` data-picker-kind="${esc(what)}"` : ""}>
    <label class="cs-box">${SEARCH_SVG}<input type="search" class="cs-q" placeholder="Search ${esc(what)}" aria-label="Search ${esc(what)}" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="go"></label>
    <div class="cs-list" role="listbox" aria-label="${esc(what[0].toUpperCase() + what.slice(1))}"></div>${o.foot ? `<div class="cs-foot">${o.foot}</div>` : ""}</div>`);
  const cs = host.querySelector(".cs"), input = $(".cs-q", cs), list = $(".cs-list", cs);
  let first = null;
  const render = () => {
    const t0 = performance.now();
    const r = (o.list || csList)(input.value, opts); first = r.first;
    list.innerHTML = r.html; list.scrollTop = 0;
    CATSEARCH_STATS.push(performance.now() - t0);
    if (CATSEARCH_STATS.length > 400) CATSEARCH_STATS.splice(0, 200);
  };
  input.addEventListener("input", render);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); if (first) pick(first); } });
  const pick = async (id) => {
    if (o.remember) o.remember(id);
    else { CATIX.local = [id, ...CATIX.local.filter((x) => x !== id)].slice(0, 4); CATIX.at = 0; }
    input.blur();
    try { await o.onPick(id); } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
  };
  list.addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.hasAttribute("data-cs-create")) {
      const typed = input.value.trim().replace(/\s+/g, " ").slice(0, 40);
      if (o.onCreate) { input.blur(); o.onCreate(typed).catch((err) => { if (err.message !== "unauthorized") toast(err.message); }); }
      else createCategory(host, typed, o);
      return;
    }
    pick(b.dataset.cat);
  });
  render();
  input.focus({ preventScroll: true });
  if (!o.list && (!CATIX.hints || Date.now() - CATIX.at > 60000)) {
    const had = !!CATIX.hints;
    loadCatHints().then(() => { if (!had && !input.value && document.body.contains(input)) render(); });
  }
  return cs;
}
function createCategory(host, label, o) {
  const allow = o.allow || (() => true);
  const parents = new Set(CATS.list.filter((c) => !c.archived && c.depth <= 1 && (allow(c.id) || CATS.list.some((x) => x.parent_id === c.id && allow(x.id)))).map((c) => c.id));
  const sheet = host.closest(".sheet") || host;
  const title = sheet.querySelector(".sheet-head .title"), sub = sheet.querySelector(".sheet-head .sub");
  if (title) title.textContent = `Put “${label}” under`;
  if (sub) sub.textContent = "";
  host.querySelector(".cs").remove();
  mountCatSearch(host, { current: "", allow: (id) => parents.has(id), onPick: async (parent) => {
    try {
      const n = await api("POST", "/api/taxonomy", { label, parent_id: parent });
      if (!n.id) { toast(n.error || "Not added"); return; }
      await refreshMeta(); CATIX.ix = null;
      await o.onPick(n.id);
    } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
  } });
}
const CATSEARCH_STATS = [];
window.MH_CATSEARCH_STATS = CATSEARCH_STATS;
function fitToViewport(sheet) {
  const vv = window.visualViewport;
  const fit = () => {
    if (!document.body.contains(sheet)) { if (vv) { vv.removeEventListener("resize", fit); vv.removeEventListener("scroll", fit); } return; }
    const full = document.documentElement.clientHeight, h = vv ? vv.height : full, top = vv ? vv.offsetTop : 0;
    sheet.style.height = Math.round(Math.max(240, h - Math.min(56, h * 0.08))) + "px";
    sheet.style.bottom = Math.max(0, Math.round(full - h - top)) + "px";
  };
  fit();
  if (vv) { vv.addEventListener("resize", fit); vv.addEventListener("scroll", fit); }
}
function openCatPicker(o) {
  const html = `${head(esc(o.title || "Which category?"), o.sub ? esc(o.sub) : "")}${o.pre || ""}`;
  let sheet;
  openSheet(html, (root) => { sheet = $(".sheet", root); sheet.classList.add("picker"); }, !!o.layer);
  fitToViewport(sheet);
  return mountCatSearch(sheet, o);
}
function closeLayer() {
  const l = $("#layer-root"); if (l) l.remove();
  $("#sheet-root").inert = false;
  const back = state.layerBack; state.layerBack = null;
  if (back && back.isConnected) back.focus({ preventScroll: true });
}
const catField = (name, value, label = "Category", empty = "Choose") => `<div class="field"><label>${esc(label)}</label><button type="button" class="cs-field" data-cat-field="${esc(name)}" style="--c:${value ? catColor(value) : "transparent"}"><span class="cs-ft">${esc(value ? catName(value) : empty)}</span><span class="chev" aria-hidden="true">›</span></button><input type="hidden" name="${esc(name)}" value="${esc(value || "")}"></div>`;
function bindCatFields(root, specs) {
  const host = root.querySelector(".sheet") || root;
  host.addEventListener("click", (e) => {
    const b = e.target.closest("[data-cat-field]"); if (!b) return;
    const hidden = b.parentElement.querySelector(`input[name="${b.dataset.catField}"]`);
    const spec = specs[b.dataset.catField] || {};
    const set = (id) => {
      hidden.value = id; b.style.setProperty("--c", id ? catColor(id) : "transparent");
      $(".cs-ft", b).textContent = id ? catName(id) : spec.empty || "Choose";
      hidden.dispatchEvent(new Event("change", { bubbles: true }));
      closeLayer();
    };
    openCatPicker({ layer: true, title: spec.title || "Which category?", current: hidden.value, allow: spec.allow, create: spec.create,
      foot: spec.none ? `<button type="button" class="btn" data-cs-none>${esc(spec.none)}</button>` : "", onPick: set });
    const none = $("#layer-root [data-cs-none]"); if (none) none.addEventListener("click", () => set(""));
  });
}
const notMoneyIn = (id) => !["income", "transfer"].includes(CATS.role[id]);
const field = (name, label, value = "", attrs = "") => `<div class="field"><label>${esc(label)}</label><input name="${name}" value="${esc(value)}" autocomplete="off" ${attrs}></div>`;
const linkLine = (l) => l ? `<a class="srclink" href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.label)} ↗</a><span class="cap"> · fetched ${esc(l.fetched)}</span>` : "";

const sheets = {
  async "cancel-detail"(el) {
    const d = await get("/api/recurring"), key = el.dataset.key, id = el.dataset.id;
    const r = key ? d.series.find(r => r.series_key === key) : d.bills.find(r => String(r.id) === id);
    if (!r) return toast("This subscription is no longer available. Refresh and try again.");
    const amount = r.typical_cents ?? r.amount_cents;
    const yearly = r.yearly_cents ?? d.keyed.find(k => String(k.bill_id) === id)?.yearly_cents;
    openSheet(`${head(esc(r.merchant || r.label), "Ways to cancel")}<div class="cancel-body"><p>${amount == null ? "Amount unavailable" : esc(fmt.money(amount, { cents: true }))} · ${esc(r.cadence || "monthly")}${amount == null || yearly == null ? "" : ` · about ${esc(money0(yearly))} a year`}</p><p>No provider instructions or cancellation link have been added for this subscription.</p><p class="cap">Use the provider's app or website to cancel. Recording it here only updates your plan.</p></div><div class="sheet-actions">${formErrorField}<button class="btn primary block" data-act="candidate-cancel" data-key="${esc(key)}" data-id="${esc(id)}">I cancelled it</button></div>`, root => {
      $(".sheet", root).classList.add("cancel-detail-sheet");
      $("[data-act=candidate-cancel]", root).addEventListener("click", async e => {
        e.stopPropagation(); e.target.disabled = true;
        try {
          if (key) {
            const result = await api("POST", "/api/feedback", { target: "series", id: key, action: "cancelled" });
            state.candidateUndo = { feedback: result.id };
          } else {
            state.candidateUndo = { id, ends_on: r.ends_on || null, cancel_intent: !!r.cancel_intent };
            await api("PATCH", "/api/bills/" + id, { ends_on: state.today, cancel_intent: false });
          }
          closeSheet(); await route(); toast("Recorded as cancelled", { undo: "candidate", undoAct: "candidate-undo" }); $("#toast").classList.add("candidate-toast");
        } catch (err) { e.target.disabled = false; formError(root, "Couldn't record cancellation. Try again."); }
      });
    });
  },
  edit(t) { return editSheet(t); },
  async adjust() {
    const p = await planner();
    const payRow = (x) => `<div class="toggle"><label for="pay-${esc(x.key)}">${esc(x.label)}<span class="cap">${esc(meta(x.cadence, x.amount_cents ? (x.approx ? "≈" : "") + money0(x.amount_cents) : "", x.source === "hand" ? "yours" : x.source === "calendar" ? "your calendar" : `${x.deposits} deposits`))}</span></label>
      ${x.source === "calendar" ? "" : `<input type="checkbox" role="switch" id="pay-${esc(x.key)}" data-act="pay-on" data-key="${esc(x.key)}" data-pay-id="${x.pay_id ?? ""}" data-src="${esc(x.source)}" ${x.active ? "checked" : ""}>`}</div>`;
    openSheet(`${head("Paychecks")}
      <div class="toggle"><label for="carry">Carry leftover<span class="cap">into the next paycheck</span></label><input type="checkbox" role="switch" id="carry" data-act="carry" ${p.carry ? "checked" : ""}></div>
      ${p.pay.map(payRow).join("")}
      <div class="btn-row"><button type="button" class="btn" data-sheet="add-pay">Add a paycheck</button></div>`);
  },
  "add-pay"() { openSheet(`${head("Add your paycheck")}${addPayForm()}`, (root) => { const f = $("#ap-date", root); if (f) f.focus(); }); },
  async info(el) {
    let lines = [];
    try { lines = JSON.parse(el.dataset.info || "[]"); } catch { }
    openSheet(`${head(esc(el.dataset.infoTitle || "How it's figured"))}${lines.map((l) => `<p class="sheet-p">${esc(l)}</p>`).join("")}`);
  },
  async "merchant-edit"(el) {
    const d = await get("/api/merchant/" + encodeURIComponent(el.dataset.key));
    openSheet(`${head("Rename or re-file", esc(d.merchant))}<form id="m-form">
      ${field("label", "Name shown", d.meta.label || d.merchant)}
      ${catField("category", d.category)}
      <div class="btn-row"><button class="btn primary" type="submit">Save</button></div></form>`, (root) => {
      bindCatFields(root, { category: { create: true } });
      $("#m-form", root).addEventListener("submit", async (e) => {
        e.preventDefault(); const fd = new FormData(e.target);
        try { await api("PATCH", "/api/merchants/" + encodeURIComponent(el.dataset.key), { label: fd.get("label").trim(), category: fd.get("category") }); toast("Saved"); closeSheet(); route(); }
        catch (err) { toast(err.message); }
      });
    });
  },
  async refile(el) {
    openCatPicker({ current: el.dataset.cat, create: true, onPick: async (cat) => {
      try { await api("POST", "/api/checks/" + encodeURIComponent(el.dataset.key), { action: "refile", category: cat }); toast("Filed"); closeSheet(); route(); }
      catch (err) { toast(err.message); }
    } });
  },
  async category(el) {
    const cat = el.dataset.cat, month = el.dataset.month;
    if (!cat) {
      openCatPicker({ title: "Add to plan", sub: fmt.month(month), allow: notMoneyIn, create: true, onPick: (c) => sheets.category({ dataset: { cat: c, month } }) });
      return;
    }
    const p = await get("/api/plan?month=" + month);
    const row = p.rows.find((r) => r.category === cat);
    const spent = row ? row.spent_cents : (p.unplanned.find((u) => u.category === cat) || {}).spent_cents || 0;
    const sugg = p.suggested.find((s) => s.category === cat);
    openSheet(`${head(cat ? esc(CATS.label[cat] || cat) : "Add a category", esc(fmt.month(month)))}
      <form id="cat-form">
      <input type="hidden" name="category" value="${esc(cat)}">
      ${cat ? `<div class="kv"><span>Spent this month</span><span>${esc(fmt.money(spent))}</span></div>${row && row.carried_cents ? `<div class="kv"><span>Carried in</span><span>${esc(fmt.money(row.carried_cents))}</span></div>` : ""}` : ""}
      <div class="field"><label>Planned per month</label><input name="amount" type="number" inputmode="decimal" step="1" min="0" value="${row ? Math.round(row.planned_cents / 100) : sugg ? Math.round(sugg.amount_cents / 100) : ""}" placeholder="0"></div>
      <div class="toggle"><label for="roll">Unspent money rolls over</label><input id="roll" name="rollover" type="checkbox" ${row ? (row.rollover ? "checked" : "") : "checked"}></div>
      <div class="btn-row"><button class="btn primary" type="submit">Save</button>${cat ? `<a class="btn" href="#/category?id=${encodeURIComponent(cat)}&month=${esc(month)}" data-act="close">Details</a>` : ""}</div>
      ${row ? `<button class="btn danger block" type="button" data-act="del-budget" data-cat="${esc(cat)}" style="margin-top:var(--sp-3)">Remove from plan</button>` : ""}</form>`, (root) => {
      $("#cat-form", root).addEventListener("submit", async (e) => {
        e.preventDefault(); const fd = new FormData(e.target);
        const c = fd.get("category"); if (!c) return toast("Pick a category");
        try { await api("PUT", "/api/plan", { category: c, amount_cents: Math.round(+fd.get("amount") * 100), rollover: !!fd.get("rollover"), month_from: month }); toast("Saved"); closeSheet(); route(); }
        catch (err) { toast(err.message); }
      });
    });
  },
  async series(el) {
    const d = await get("/api/recurring");
    const r = d.series.find((x) => x.series_key === el.dataset.key);
    if (!r) return toast("Not found");
    const btn = (st, label) => `<button class="btn${r.status === st ? " primary" : ""}" data-act="mark" data-key="${esc(r.series_key)}" data-status="${st}">${label}</button>`;
    openSheet(`${head(esc(r.merchant), `${esc(r.cadence)} · ${esc(r.account || "")}${r.variable ? " · amount varies" : ""}`)}
      <div class="big ${r.kind === "income" ? "pos" : ""}">${esc(fmt.money(r.kind === "income" ? r.typical_cents : -r.typical_cents, { plus: true }))}</div>
      <div class="kv"><span>Next expected</span><span>${esc(r.next_expected ? fmt.date(r.next_expected) : "not active")}</span></div>
      <div class="kv"><span>Seen</span><span>${r.occurrences}× since ${esc(fmt.date(r.first_seen, { short: true }))}</span></div>
      <div class="kv"><span>Per year</span><span>${esc(fmt.money(r.yearly_cents, { round: true }))}</span></div>
      ${r.kind === "subscription" || r.kind === "bill" ? `<h2 class="section">Your call</h2><div class="btn-row">${btn("keep", "Keep")}${btn("cancel", "Cancel candidate")}${btn("cancelled", "Cancelled")}</div>` : ""}
      <div class="btn-row"><a class="btn" href="#/merchant?key=${encodeURIComponent(r.merchant_key)}" data-act="close">History</a><button class="btn quiet" data-act="mark" data-key="${esc(r.series_key)}" data-status="dismiss">Not recurring</button></div>`);
  },
  async "bill-edit"(el) {
    const id = el.dataset.id;
    const d = id ? await get("/api/recurring") : null;
    const b = id ? d.bills.find((x) => String(x.id) === id) : null;
    const isSub = b ? b.kind === "subscription" : el.dataset.kind === "subscription";
    const cads = [["", b && b.keyed ? "monthly" : "monthly, on the due day"], ["weekly", "weekly"], ["biweekly", "every 2 weeks"], ["monthly", "monthly, from the next charge"], ["quarterly", "every 3 months"], ["yearly", "yearly"]];
    openSheet(`${head(b ? esc(b.label) : isSub ? "Add a subscription" : "Add a bill", b ? esc(b.basis) : isSub ? "Your amount and dates: it feeds the calendar, safe to spend and the bars" : "A bill the bank data does not show yet, or one paid by card")}<form id="bill-form">
      ${field("label", "Name", b ? b.label : "", "required maxlength=60")}
      <div class="field"><label>Due day of month</label><input name="due_day" type="number" inputmode="numeric" min="1" max="31" value="${b && b.due_day ? b.due_day : ""}"></div>
      <div class="field"><label>Amount</label><input name="amount" type="number" inputmode="decimal" step="0.01" min="0" value="${b && b.amount_cents != null ? (b.amount_cents / 100).toFixed(2) : ""}"></div>
      <div class="field"><label>Paid from</label><select name="paid_from">${["", "checking", "card", "elsewhere"].map((v) => `<option value="${v}" ${(b ? b.paid_from || "" : "") === v ? "selected" : ""}>${v || "not sure (counted as an estimate)"}</option>`).join("")}</select></div>
      <div class="field"><label>Repeats</label><select name="cadence">${cads.map(([v, l]) => `<option value="${v}" ${(b ? b.cadence && b.keyed ? b.cadence : "" : "") === v ? "selected" : ""}>${l}</option>`).join("")}</select></div>
      <div class="field"><label>Next charge</label><input name="next_date" type="date" value="${b && b.next_date ? esc(b.next_date) : ""}"></div>
      ${b ? `<div class="field"><label>Cancelled: runs until</label><input name="ends_on" type="date" value="${b.ends_on ? esc(b.ends_on) : ""}"></div>` : ""}
      <div class="toggle"><label for="bill-sub">A subscription</label><input id="bill-sub" type="checkbox" name="sub" ${isSub ? "checked" : ""}></div>
      <div class="toggle"><label for="bill-cancel">Cancel candidate</label><input id="bill-cancel" type="checkbox" name="cancel_intent" ${b?.cancel_intent ? "checked" : ""}></div>
      <div class="toggle"><label for="bill-trial">A free trial</label><input id="bill-trial" type="checkbox" name="trial" ${b && b.trial_state ? "checked" : ""}></div>
      <div class="field"><label>Free trial ends</label><input name="trial_ends_on" type="date" value="${b && b.trial_ends_on ? esc(b.trial_ends_on) : ""}"></div>
      ${field("note", "Note", b ? b.note || "" : "")}
      ${formErrorField}<div class="btn-row"><button class="btn primary" type="submit">Save</button></div>${b ? `<button class="btn danger block" type="button" data-act="bill-del" data-id="${b.id}" style="margin-top:var(--sp-3)">Remove</button>` : ""}</form>`, (root) => {
      const form = $("#bill-form", root), trial = $("[name=trial]", form);
      const validDate = value => /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value)) && new Date(value).toISOString().slice(0, 10) === value;
      if (el.dataset.trial === "1") trial.checked = true;
      const trialMode = () => {
        form.classList.toggle("trial-form", trial.checked);
        $(".sheet", root).classList.toggle("trial-editor", trial.checked);
        form.noValidate = trial.checked;
        if (trial.checked) {
          if (!$(".trial-fields", form)) {
            const nodes = [...form.children], fields = Object.fromEntries([...form.querySelectorAll("[name]")].map(input => [input.name, input.closest(".field,.toggle")]));
            const body = document.createElement("div"), footer = document.createElement("footer"), advanced = document.createElement("section"), hidden = document.createElement("div"), more = document.createElement("button");
            body.className = "trial-fields"; footer.className = "trial-footer"; advanced.className = "trial-advanced"; hidden.className = "trial-hidden";
            advanced.id = "trial-advanced-options"; advanced.hidden = true; advanced.setAttribute("aria-label", "More trial options"); hidden.hidden = true;
            const basic = ["label", "amount", "cadence", "trial_ends_on", "note"].map(name => fields[name]);
            body.append(...basic);
            for (const node of nodes) {
              if (basic.includes(node)) continue;
              if (node.matches("[data-form-error],.btn-row")) footer.append(node);
              else if (["due_day", "next_date", "ends_on", "sub", "trial"].some(name => fields[name] === node)) hidden.append(node);
              else advanced.append(node);
            }
            advanced.insertAdjacentHTML("beforeend", '<p class="cap" data-trial-next></p>');
            more.type = "button"; more.className = "btn quiet trial-options-toggle"; more.setAttribute("aria-controls", advanced.id); more.setAttribute("aria-expanded", "false");
            more.innerHTML = '<span>More options</span><span class="trial-chevron" aria-hidden="true">⌄</span>';
            more.addEventListener("click", () => { advanced.hidden = !advanced.hidden; more.setAttribute("aria-expanded", String(!advanced.hidden)); more.firstElementChild.textContent = advanced.hidden ? "More options" : "Fewer options"; });
            body.append(more, advanced, hidden); form.replaceChildren(body, footer);
            for (const option of $("[name=cadence]", form).options) {
              if (!option.value) { option.hidden = true; option.disabled = true; }
              else option.textContent = { weekly: "Every week", biweekly: "Every two weeks", monthly: "Every month", quarterly: "Every three months", yearly: "Every year" }[option.value];
            }
            if (!$("[name=cadence]", form).value) $("[name=cadence]", form).value = "monthly";
          }
          $(".sheet-head .title", root).textContent = b ? b.label : "Track a free trial";
          let sub = $(".sheet-head .sub", root);
          if (!sub) { sub = document.createElement("div"); sub.className = "sub"; $(".sheet-head .title", root).after(sub); }
          sub.textContent = "Keep the end date and price after the trial in your plan. No payment is made here.";
          const input = $("[name=trial_ends_on]", form);
          input.type = "text"; input.placeholder = "YYYY-MM-DD";
          input.setAttribute("aria-label", "Free trial ends");
          input.setAttribute("aria-describedby", "trial-date-error");
          if (!$("#trial-date-error", form)) input.insertAdjacentHTML("afterend", '<p id="trial-date-error" class="field-error" role="alert" hidden></p>');
          const next = $("[name=next_date]", form), derived = !b?.next_date || b.next_date === b.trial_ends_on;
          const nextCharge = () => { if (derived) next.value = validDate(input.value) ? input.value : ""; $("[data-trial-next]", form).textContent = `First expected charge: ${next.value || "Not set"}${derived ? " · from the trial end date" : " · existing billing date"}`; };
          input.oninput = () => { input.removeAttribute("aria-invalid"); $("#trial-date-error", form).hidden = true; formError(root); nextCharge(); };
          nextCharge();
          const price = $("[name=amount]", form);
          price.previousElementSibling.textContent = "Price after trial ($)";
          price.setAttribute("aria-label", "Price after trial");
          price.setAttribute("aria-describedby", "trial-price-error");
          if (!$("#trial-price-error", form)) price.insertAdjacentHTML("afterend", '<p id="trial-price-error" class="field-error" role="alert" hidden></p>');
          price.oninput = () => { price.removeAttribute("aria-invalid"); $("#trial-price-error", form).hidden = true; formError(root); };
        }
        $(".sheet", root).scrollTop = 0;
      };
      trial.addEventListener("change", trialMode);
      trialMode();
      form.addEventListener("submit", async (e) => {
        e.preventDefault(); const fd = new FormData(e.target);
        formError(form);
        let trialPriceCents = null;
        if (trial.checked) {
          if (!fd.get("label").trim()) { formError(root, "Enter a name for this trial."); $("[name=label]", form).focus(); return; }
          const value = fd.get("trial_ends_on"), valid = validDate(value);
          const input = $("[name=trial_ends_on]", form), error = $("#trial-date-error", form);
          input.setAttribute("aria-invalid", String(!valid)); error.hidden = valid;
          if (!valid) { error.textContent = "Choose the day the free trial ends (YYYY-MM-DD)."; formError(root, "Choose the day the free trial ends."); input.focus(); input.scrollIntoView({ block: "center" }); return; }
          const raw = fd.get("amount"), price = $("[name=amount]", form), priceError = $("#trial-price-error", form);
          const [whole, fraction = ""] = raw.split(".");
          trialPriceCents = raw ? Number((whole || "0") + fraction.padEnd(2, "0")) : null;
          const decimal = /^(?:\d+|\d*\.\d{1,2})$/.test(raw);
          if (price.validity.badInput || (raw && (!decimal || !Number.isSafeInteger(trialPriceCents)))) {
            const message = raw && decimal && !Number.isSafeInteger(trialPriceCents) ? "That price is too large. Enter a smaller amount." : "Enter a price of zero or more, with at most two decimal places.";
            price.setAttribute("aria-invalid", "true"); priceError.textContent = message; priceError.hidden = false;
            formError(root, message); price.focus(); price.scrollIntoView({ block: "center" }); return;
          }
        }
        const body = { label: fd.get("label").trim(), due_day: fd.get("due_day") ? +fd.get("due_day") : null, amount_cents: trial.checked ? trialPriceCents : fd.get("amount") ? Math.round(+fd.get("amount") * 100) : null, paid_from: fd.get("paid_from") || null, note: fd.get("note").trim(), cancel_intent: !!fd.get("cancel_intent") };
        const keyed = fd.get("cadence") || fd.get("next_date") || fd.get("ends_on") || fd.get("sub") || fd.get("trial") || (b && b.keyed);
        if (keyed) Object.assign(body, { kind: fd.get("sub") ? "subscription" : "bill", cadence: fd.get("cadence") || "monthly", next_date: fd.get("next_date") || null,
          ends_on: fd.get("ends_on") || null, tags: [] });
        if (trial.checked) delete body.due_day;
        if (fd.get("trial")) { if (!fd.get("trial_ends_on")) { formError(root, "Choose the day the free trial ends."); $("[data-form-error]", root).scrollIntoView({ block: "center" }); return; } Object.assign(body, { kind: "subscription", trial: true, trial_ends_on: fd.get("trial_ends_on") }); }
        else if (b && b.trial_state) body.trial = false;
        try { if (b) await api("PATCH", "/api/bills/" + b.id, body); else await api("POST", "/api/bills", body); const txn = $(".sheet", root).dataset.returnTxn; closeSheet(); await route(); if (txn) await teach("txn", txn); toast("Saved"); }
        catch (err) { formError(form, sessionRequestRefused(err) ? "Bill not saved. Your entries are kept. Select Save to try again." : err.message); $("[type=submit]", form).scrollIntoView({ block: "center" }); }
      });
    });
  },
  async "how-safe"() {
    const d = state.lastHome || await get("/api/home");
    const s = d.safe;
    openSheet(`${head("How safe to spend is computed", "")}
      <div class="kv"><span>Available on checking</span><span>${esc(fmt.money(s.available_cents))}</span></div>
      ${s.bills.map((b) => `<div class="kv"><span>${MINUS} ${esc(b.merchant)}${b.late ? " " + tag("late", "amber") : ""}${b.estimate ? " " + estimate(b.basis) : ""}<br><span class="cap">${esc(fmt.date(b.date, { short: true }))} · ${esc(b.basis)}</span></span><span>${editIn({ key: b.series_key || (b.bill_id != null ? `bill:${b.bill_id}` : null), label: b.merchant, date: b.date, orig_date: b.orig_date, amount_cents: b.bill_cents ?? b.amount_cents, uncertain: b.uncertain || (b.estimate ? ["estimate"] : []) }, esc(pricedAmount(b.amount_cents)))}</span></div>`).join("")}
      <div class="kv" style="font-weight:600"><span>= Safe to spend until ${esc(fmt.date(s.until, { short: true }))}</span><span>${s.complete === false ? "Unavailable" : esc(fmt.money(s.safe_cents))}</span></div>
      ${d.tomorrow && d.tomorrow.bills.length ? `<h2 class="section">Tomorrow</h2>${d.tomorrow.bills.map((b) => `<div class="kv"><span>${esc(b.merchant)}${b.variable ? " " + tag("varies", "grey") : ""}${b.estimate ? " " + estimate(b.basis) : ""}${b.card ? " " + tag("on your card", "grey") : ""}</span><span>${esc(pricedAmount(b.amount_cents))}</span></div>`).join("")}
      <div class="kv" style="font-weight:600"><span>Cash after tomorrow's bills${d.tomorrow.estimate ? " " + estimate(d.tomorrow.basis) : ""}<br><span class="cap plain">${esc(d.tomorrow.basis)}</span></span><span>${d.tomorrow.complete === false ? "Unavailable" : esc(fmt.money(d.tomorrow.cash_after_cents))}</span></div>` : ""}
      <p class="cap">${esc(s.basis)}. ${s.payday_known ? `Payday comes from ${esc(s.payday_source === "deposits" ? "your deposits" : "your calendar")}.` : "No regular paycheck found, so the window is 14 days."} Savings are not counted as money to spend; a bill paid from savings counts only the part savings cannot cover.</p>
      <div class="btn-row"><a class="btn" href="#/recurring" data-act="close">Recurring</a></div>`);
  },
  period() {
    const sort = getSort();
    const opt = (act, k, v, label, on) => `<button type="button" class="row opt-row${on ? " on" : ""}" data-act="${act}" data-${k}="${v}" aria-pressed="${on}"><div class="main"><div class="t">${esc(label)}</div></div>${on ? `<span class="pos" aria-hidden="true">✓</span>` : ""}</button>`;
    openSheet(`${head("Order of the rows", "typical and still due, by category")}<div class="list">${SORTS.map(([v, l]) => opt("sort", "sort", v, l, v === sort)).join("")}</div>`);
  },
  async reconcile() {
    const r = await get("/api/reconcile");
    openSheet(`${head(r.ok ? "Numbers check out" : "A check failed", `${r.checks.filter((c) => c.ok).length} of ${r.checks.length} pass · every sync`)}
      ${r.checks.map((c) => `<details class="chk"><summary><b class="${c.ok ? "pos" : "neg"}" aria-label="${c.ok ? "passes" : "fails"}">${c.ok ? "✓" : "✕"}</b><span>${esc(c.label)}</span><span class="chev" aria-hidden="true">›</span></summary><p class="cap">${esc(c.detail)} · ${esc(c.basis)}</p></details>`).join("")}`);
  },
  async "calendar-day"(el) {
    const date = el.dataset.date;
    openSheet(`${head(esc(fmt.date(date)), "Recurring activity")}<div data-calendar-day><p role="status">Loading charges and pay…</p><div class="day-skeleton" aria-hidden="true"></div></div>`);
    const loading = $("#sheet-root [role=status]");
    try {
      const d = await get("/api/recurring"), c = d.calendar, total = c.days[date];
      if (!loading.isConnected) return;
      const rows = c.occurrences.filter((r) => r.date === date);
      const covered = date >= (c.history_from || c.as_of) && date <= c.horizon;
      const summary = [rows.some(r => r.kind !== "pay") ? `${total.charges_cents == null ? "Amount unavailable" : fmt.money(total.charges_cents, { cents: true })} in recurring charges` : "", rows.some(r => r.kind === "pay") ? `${total.pay_cents == null ? "Amount unavailable" : fmt.money(total.pay_cents, { cents: true })} ${rows.filter(r => r.kind === "pay").every(r => r.actual) ? "recorded pay" : "expected pay"}` : ""].filter(Boolean).join(" · ");
      openSheet(`${head(esc(fmt.date(date)), esc(summary || (covered ? "No recurring charges" : "Dates unavailable")))}
        <div class="list" data-calendar-day>${rows.map((r) => `<div class="row">${tile(r.kind === "pay" ? "down" : "receipt")}<div class="main"><div class="t">${esc(r.label)}</div><div class="s">${meta(r.kind === "pay" ? "Payday" : "", esc(r.cadence_value || r.cadence), r.actual ? "recorded" : "estimate")}</div></div>${r.amount_cents == null ? '<span class="amt cap">Amount unavailable</span>' : r.actual ? `<button class="amt amt-edit" data-sheet="txn" data-id="${esc(r.txn_id)}">${r.kind === "pay" ? "+" : ""}${esc(fmt.money(r.amount_cents, { cents: true }))}</button>` : editAmt(r, `${r.kind === "pay" ? "+" : ""}${esc(fmt.money(r.amount_cents, { cents: true }))}`)}</div>`).join("")}</div>
        ${!covered ? `<p class="cap">History and estimates cover ${esc(fmt.date(c.history_from || c.as_of, { year: true }))} through ${esc(fmt.date(c.horizon, { year: true }))}.</p><a class="btn" data-act="close" href="#/recurring?view=calendar&month=${c.as_of.slice(0, 7)}">Return to ${esc(fmt.month(c.as_of.slice(0, 7)))}</a>` : ""}`);
      $("#sheet-root .sheet").dataset.calendarDate = date;
    } catch (err) { if (loading.isConnected) openSheet(`${head(esc(fmt.date(date)), "Recurring activity")}<div data-calendar-day><p role="alert">Couldn't load charges and pay for this day. The month view is still available.</p><button class="btn" data-sheet="calendar-day" data-date="${esc(date)}">Try again</button></div>`); }
  },
  async goal(el) {
    const id = el.dataset.id;
    const goals = await get("/api/goals");
    const g = id ? goals.find((x) => String(x.id) === id) : el.dataset.kind === "emergency" ? goals.find((x) => x.suggested) || null : null;
    const accts = (await getAccounts()).filter((a) => a.type === "depository");
    const isNew = !id;
    openSheet(`${head(isNew ? (g ? "Emergency fund" : "New goal") : esc(g.name), g && g.note ? esc(g.note) : "")}
      ${g ? `<div class="row" style="min-height:0;margin:var(--sp-2) 0 var(--sp-3)"><div class="main"><div class="big" style="margin:0">${g.current_cents == null ? "Balance unavailable" : esc(fmt.money(g.current_cents, { cents: true }))}</div><div class="sub">of ${esc(fmt.money(g.target_cents, { cents: true }))}</div></div>${g.pct == null ? "" : ring(g.pct, Math.round(g.pct) + "%")}</div>` : ""}
      <form id="goal-form"><div class="goal-fields"><div class="field"><label for="goal-name">Name</label><input id="goal-name" name="name" value="${esc(g ? g.name : "")}" required maxlength="60"></div>
      <div class="field"><label for="goal-target">Target ($)</label><input id="goal-target" name="target" type="number" inputmode="decimal" min="0.01" step="0.01" value="${g ? g.target_cents / 100 : ""}" required></div>
      <div class="field"><label for="goal-account">Counts the balance of</label><select id="goal-account" name="account"><option value="">Nothing (I'll update it myself)</option>${accts.map((a) => `<option value="${esc(a.account_id)}" ${g && g.account_id === a.account_id ? "selected" : ""}>${esc(a.name)}</option>`).join("")}</select></div>
      ${!g || !g.account_id ? `<div class="field"><label for="goal-saved">Saved so far ($)</label><input id="goal-saved" name="saved" type="number" inputmode="decimal" min="0" step="0.01" value="${g ? (g.saved_cents || 0) / 100 : 0}"></div>` : ""}
      <fieldset><legend>Contribution plan</legend><p class="cap">Planning only. Plainbook never moves money or changes your saved balance automatically.</p>
      <div class="field"><label for="goal-contribution">Amount ($)</label><input id="goal-contribution" name="contribution" type="number" inputmode="decimal" min="0" step="0.01" value="${(g?.contribution_cents || 0) / 100}"></div>
      <div class="field"><label for="goal-frequency">Frequency</label><select id="goal-frequency" name="contribution_cadence">${["weekly", "biweekly", "monthly"].map((c) => `<option value="${c}" ${c === (g?.contribution_cadence || "monthly") ? "selected" : ""}>${esc(c)}</option>`).join("")}</select></div>
      <div class="field"><label for="goal-date">Starts</label><input id="goal-date" name="contribution_date" type="date" value="${esc(g?.contribution_date || state.today)}"></div>
      ${g?.next_contribution_date ? `<p class="cap">Next planned contribution: ${esc(fmt.date(g.next_contribution_date))}</p>` : ""}
      ${g?.timing ? `<p class="cap">Suggested review: ${esc(fmt.date(g.timing.date))}. ${esc(g.timing.basis)}</p>` : '<p class="cap">No timing recommendation yet. Review your balances and upcoming bills first.</p>'}</fieldset>
      ${!isNew ? `<button class="btn danger block" type="button" data-act="goal-del" data-id="${esc(id)}">Delete goal</button>` : ""}</div>
      <footer class="goal-footer"><p class="goal-error" role="alert" tabindex="-1" hidden></p><div class="btn-row"><button class="btn primary" type="submit">${isNew ? "Create" : "Save"}</button>${!isNew ? `<button class="btn" type="button" data-act="goal-done" data-id="${esc(id)}" data-done="${g.done_at ? 0 : 1}">${g.done_at ? "Reopen" : "Mark done"}</button>` : ""}</div></footer></form>`, (root) => {
      $("#goal-form", root).addEventListener("submit", async (e) => {
        e.preventDefault(); const fd = new FormData(e.target);
        const body = { name: fd.get("name").trim(), target_cents: Math.round(+fd.get("target") * 100), account_id: fd.get("account") || null, kind: g && g.kind === "emergency" ? "emergency" : "custom" };
        Object.assign(body, { contribution_cents: Math.round(+fd.get("contribution") * 100), contribution_cadence: fd.get("contribution_cadence"), contribution_date: fd.get("contribution_date") || null });
        if (fd.has("saved")) body.saved_cents = Math.round(+fd.get("saved") * 100);
        const save = e.target.querySelector('[type="submit"]'); save.disabled = true;
        try { if (isNew) await api("POST", "/api/goals", body); else await api("PATCH", "/api/goals/" + id, body); toast("Saved"); closeSheet(); route(); }
        catch (err) { const error = $(".goal-error", root); error.textContent = "Couldn't save. Your changes are kept. Try again."; error.hidden = false; error.focus({ preventScroll: true }); }
        finally { save.disabled = false; }
      });
    });
  },
  async "net-worth"() {
    const nw = (await get("/api/accounts")).net_worth;
    openSheet(`${head("How net worth is computed", "")}
      <div class="kv"><span>Cash in the bank</span><span>${esc(fmt.money(nw.cash_cents))}</span></div>
      <div class="kv"><span>Investments</span><span>${esc(fmt.money(nw.investments_cents))}</span></div>
      <div class="kv"><span>Manual assets</span><span>${esc(fmt.money(nw.manual_assets_cents))}</span></div>
      <div class="kv"><span>${MINUS} Owed on cards</span><span>${esc(fmt.money(nw.cards_cents))}</span></div>
      <div class="kv"><span>${MINUS} Loans</span><span>${esc(fmt.money(nw.loans_cents))}</span></div>
      <div class="kv"><span>${MINUS} Other manual debts</span><span>${esc(fmt.money(nw.debts_cents))}</span></div>
      <div class="kv" style="font-weight:600"><span>= Net worth</span><span>${esc(fmt.money(nw.total_cents))}</span></div>
      ${exclusionNote(nw)}<p class="cap" data-nw-basis>${esc(nw.basis)}</p>`);
  },
  async "account-classification"(el) {
    const a = await get("/api/accounts/" + encodeURIComponent(el.dataset.id));
    const choices = [["depository", "checking"], ["depository", "savings"], ["depository", "cash"], ["depository", "other"], ["investment", "brokerage"], ["investment", "retirement"], ["investment", "other"], ["credit", "credit card"], ...["mortgage", "auto", "student", "personal", "other"].map(s => ["loan", s]), ["unknown", ""]];
    openSheet(`${head("Classify account", esc(a.name))}<p class="cap">Your choice applies to current totals and reconstructed history. ${a.source_type ? `Source type remains ${esc(a.source_type)}.` : "No source type was supplied."} Saved valuations stay unchanged.</p><form id="classification-form"><div class="field"><label for="classification-choice">Account type</label><select id="classification-choice" name="choice" required>${!a.source_type && a.classification_source !== "user_override" ? '<option value="" selected disabled>Choose a type</option>' : ""}<option value="source">Use source classification</option>${choices.map(([t,s]) => `<option value="${t}|${s}" ${a.classification_source === "user_override" && a.type === t && (a.subtype || "") === s ? "selected" : ""}>${t === "unknown" ? "Unknown — exclude" : `${["credit", "loan"].includes(t) ? "Debt" : "Asset"} · ${t} · ${s}`}</option>`).join("")}</select></div><button class="btn primary" type="submit">Save classification</button></form>`, root => {
      $("#classification-form", root).addEventListener("submit", async e => {
        e.preventDefault();
        const choice = new FormData(e.target).get("choice"), [type, subtype] = choice.split("|");
        try {
          await api("PUT", "/api/account-classifications/" + encodeURIComponent(a.account_id), {type: choice === "source" ? null : type, subtype: subtype || ""});
          accountsCache = null; closeSheet(); route(); toast("Classification saved");
        } catch (err) { toast(err.message); }
      });
    });
  },
  async "manual-edit"(el) {
    const d = await get("/api/accounts"), kind = el.dataset.kind, id = el.dataset.id;
    const item = (kind === "asset" ? d.manual_assets : d.manual_debts).find(a => String(a.id) === id);
    const history = d.manual_history.filter(v => v.kind === kind && v.item_id === item?.id);
    openSheet(`${head(item ? esc(item.name) : `Add ${kind}`, "Manual valuation")}
      <form id="manual-form">
      <div class="field"><label for="manual-name">Name</label><input id="manual-name" name="name" required maxlength="200" value="${esc(item?.name || "")}"></div>
      <div class="field"><label for="manual-category">Category</label><input id="manual-category" name="category" required maxlength="200" value="${esc(item?.category || (kind === "asset" ? "Property" : "Debt"))}"></div>
      <div class="field"><label for="manual-value">Value</label><input id="manual-value" name="value" type="number" min="0" max="100000000000" step="0.01" required value="${item ? (item.balance_cents / 100).toFixed(2) : ""}"></div>
      <div class="field"><label for="manual-date">As of</label><input id="manual-date" name="date" type="date" required max="${state.today}" value="${item?.balance_as_of || state.today}"></div>
      ${kind === "debt" ? `<div class="field"><label for="manual-link">Linked account</label><select id="manual-link" name="link"><option value="">None — count separately</option>${item?.linked_account_id && !d.accounts.some(a => a.account_id === item.linked_account_id) ? `<option value="${esc(item.linked_account_id)}" selected>Unavailable account — select None to save</option>` : ""}${d.accounts.filter(a => ["credit", "loan"].includes(a.type)).map(a => `<option value="${esc(a.account_id)}" ${item?.linked_account_id === a.account_id ? "selected" : ""}>${esc(a.name)} · ${esc(a.mask || a.account_id)} · ${esc(a.type)}</option>`).join("")}</select><p class="cap">A linked debt uses the account balance in totals. The manual value stays on file.</p></div>` : ""}
      <div class="btn-row"><button class="btn primary" type="submit">Save</button>${item ? `<button class="btn" type="button" id="manual-delete">Delete</button>` : ""}</div></form>
      ${history.length ? `<h2 class="section">Value history</h2>${history.map(v => `<div class="kv"><span>${esc(fmt.date(v.date))}</span><span>${esc(fmt.money(v.balance_cents))}</span></div>`).join("")}` : ""}`, root => {
        const form = $("#manual-form", root), url = kind === "asset" ? "/api/manual-assets" : "/api/manual-debts";
        form.addEventListener("submit", async e => {
          e.preventDefault(); const fd = new FormData(form), button = form.querySelector('[type="submit"]'); button.disabled = true;
          try {
            const result = await api(item ? "PUT" : "POST", url + (item ? `/${item.id}` : ""), { name: fd.get("name"), category: fd.get("category"), balance_cents: Math.round(Number(fd.get("value")) * 100), balance_as_of: fd.get("date"), linked_account_id: fd.get("link") || null });
            if (result.error) throw new Error(result.error);
            state.lastHome = null; closeSheet(); toast("Saved"); await route();
          } catch (err) { toast(err.message); button.disabled = false; }
        });
        $("#manual-delete", root)?.addEventListener("click", async () => {
          if (!confirm("Delete this manual item and its value history? Saved valuations will stay.")) return;
          try { await api("DELETE", `${url}/${item.id}`); state.lastHome = null; closeSheet(); await route(); } catch (err) { toast(err.message); }
        });
      });
  },
  async "valuation-save"() {
    const nw = (await get("/api/accounts")).net_worth;
    openSheet(`${head("Save valuation", "Today's linked balances and latest manual values")}
      ${exclusionNote(nw)}<p class="cap">This preserves the values currently on file, including their dates. It does not refresh bank balances.</p><button class="btn primary" id="save-valuation">Save valuation</button>`, root => {
      $("#save-valuation", root).addEventListener("click", async e => {
        e.target.disabled = true;
        try { await api("POST", "/api/valuations/snapshots", {}); closeSheet(); toast("Valuation saved"); await route(); } catch (err) { toast(err.message); e.target.disabled = false; }
      });
    });
  },
  async "valuation-history"() {
    const d = await get("/api/accounts");
    openSheet(`${head("Saved valuations", "Linked balances + manual values on file; no backfill")}<button class="btn" data-sheet="valuation-save">Save valuation</button>${d.valuation_snapshots.slice().sort((a,b) => b.date.localeCompare(a.date)).map(s => valuationRow(esc(fmt.date(s.date)), esc(s.recorded_at), `data-sheet="valuation-detail" data-id="${s.id}"`, esc(fmt.money(s.valuation.net_worth.total_cents)))).join("")}`);
  },
  async "valuation-add"() {
    openSheet(`${head("Add to net worth", "")}<a class="btn" href="#/connections">Connect account</a><button class="btn" data-sheet="manual-edit" data-kind="asset">Add asset</button><button class="btn" data-sheet="manual-edit" data-kind="debt">Add debt</button>`);
  },
  async "valuation-detail"(el) {
    const d = await get("/api/accounts"), s = d.valuation_snapshots.find(s => String(s.id) === el.dataset.id), v = s.valuation;
    openSheet(`${head("Saved valuation", esc(s.recorded_at))}<div class="big">${esc(fmt.money(v.net_worth.total_cents))}</div>${v.net_worth.exclusions ? exclusionNote(v.net_worth) : '<p class="cap">Completeness was not recorded for this older snapshot.</p>'}
      ${v.accounts.map(a => `<div class="kv"><span>${esc(a.name)} · linked</span><span>${esc(fmt.money(a.current_cents))}</span></div>`).join("")}
      ${[...v.assets, ...v.debts].map(a => `<div class="kv"><span>${esc(a.name)} · ${a.source === "linked_account" ? "counted in linked account" : `manual ${esc(a.balance_as_of)}`}</span><span>${esc(fmt.money(a.balance_cents))}</span></div>`).join("")}`);
  },
  async "node-edit"(el) {
    const id = el.dataset.id;
    const d = await get("/api/taxonomy");
    const n = id ? d.nodes.find((x) => x.id === id) : null;
    const parents = d.nodes.filter((x) => !x.archived && x.depth <= 2 && (!n || (x.id !== n.id && !x.path.startsWith(n.path + " ›"))));
    openSheet(`${head(n ? esc(n.label) : "Add a category", n ? `${n.txn_count} transactions · ${esc(n.path)}` : "")}<form id="node-form">
      ${field("label", "Name", n ? n.label : "", "required maxlength=40")}
      ${catField("parent_id", n ? n.parent_id || "" : "", "Under", "Top level (a bucket)")}
      <div class="field"><label>Role (buckets only)</label><select name="role"><option value="">inherit</option>${CATS.roles.map((r) => `<option value="${r.id}" ${n && n.own_role === r.id ? "selected" : ""}>${esc(r.label)}</option>`).join("")}</select></div>
      <div class="btn-row"><button class="btn primary" type="submit">${n ? "Save" : "Add"}</button></div>
      ${n ? `<h2 class="section">Merge into another</h2>${catField("merge_into", "", "Into", "Choose")}<button class="btn danger block" type="button" data-act="node-merge">Merge (moves every transaction, rule and plan row)</button>` : ""}</form>`, (root) => {
      const form = $("#node-form", root);
      bindCatFields(root, { parent_id: { title: "Under", allow: (x) => parents.some((p) => p.id === x), none: "Top level", empty: "Top level (a bucket)" },
        merge_into: { title: "Merge into", allow: (x) => !n || x !== n.id } });
      form.addEventListener("submit", async (e) => {
        e.preventDefault(); const fd = new FormData(form);
        const body = { label: fd.get("label").trim(), parent_id: fd.get("parent_id") || null };
        if (fd.get("role")) body.role = fd.get("role");
        try { if (n) await api("PATCH", "/api/taxonomy/" + encodeURIComponent(n.id), body); else await api("POST", "/api/taxonomy", body); toast("Saved"); closeSheet(); await refreshMeta(); route(); }
        catch (err) { toast(err.message); }
      });
      const mb = root.querySelector("[data-act=node-merge]");
      if (mb) mb.addEventListener("click", async () => {
        const target = new FormData(form).get("merge_into"); if (!target) return toast("Pick a target");
        if (!confirm(`Merge ${n.label} into ${CATS.path[target] || target}?`)) return;
        try { await api("PATCH", "/api/taxonomy/" + encodeURIComponent(n.id), { merge_into: target }); toast("Merged"); closeSheet(); await refreshMeta(); nav("categories"); }
        catch (err) { toast(err.message); }
      });
    });
  },
  async settings() {
    const m = await refreshMeta().then((x) => x || state.meta);
    const theme = store.get("mh-theme", "auto");
    const sy = m.sync || {};
    const syncLine = sy.state === "syncing" ? "syncing now…" : sy.state === "requested" ? "requested, waiting for the sync job" : sy.state === "done" ? `done ${fmt.time(sy.finished_at)}${sy.added != null ? ` · +${sy.added} new` : ""}` : sy.state === "failed" ? `failed ${fmt.time(sy.finished_at)}${sy.error ? " · " + esc(sy.error) : ""}` : "none requested yet";
    openSheet(`${head("Data and settings", "")}
      <div class="list quiet-list"><button type="button" class="row more-row" style="width:100%;text-align:left" data-sheet="alerts">${tile('settings','var(--ink2)')}<div class="main"><div class="t">Notifications &amp; alerts</div><div class="s">Limits, delivery and privacy</div></div><span class="chev" aria-hidden="true">›</span></button></div>
      <div class="kv"><span>Bank data as of</span><span>${esc(fmt.time(m.as_of))}</span></div>
      <div class="kv"><span>Age</span><span class="${m.stale ? "warn" : ""}">${esc(fmt.age(m.age_hours))}${m.stale ? " · stale" : ""}</span></div>
      <div class="kv"><span>Last bank sync</span><span class="${m.sync_ok === false ? "neg" : ""}">${m.sync_ok === false ? "failed" + (m.error ? " · " + esc(m.error) : "") : "ok"}</span></div>
      <div class="kv"><span>Resync now</span><span class="${sy.state === "failed" ? "neg" : ""}">${syncLine}</span></div>
      <div class="btn-row"><button class="btn primary" data-act="resync" ${sy.cooldown || sy.state === "syncing" || sy.state === "requested" ? "disabled" : ""}>↻ Resync now</button></div>
      ${sy.cooldown ? `<p class="cap">Available again ${esc(fmt.time(sy.cooldown_until))} (10-minute cooldown).</p>` : ""}
      <div class="kv"><span>Numbers check</span><span class="${m.checks_ok === false ? "neg" : ""}">${m.checks_ok == null ? "not run yet" : m.checks_ok ? "all pass" : "a check failed"}${m.checks_at ? " · " + esc(fmt.time(m.checks_at)) : ""}</span></div>
      <div class="kv"><span>Institution</span><span>${esc(m.institution || "—")}</span></div>
      <div class="kv"><span>Transactions</span><span>${m.transactions}</span></div>
      <h2 class="section">App ${info("About the data", ["Syncs on a schedule, plus Resync now.", "Edits you make here live in the app's own database; the bank data is never written."], "About the data")}</h2>
      <div class="field"><label>Appearance</label><select id="theme">${["auto", "light", "dark"].map((t) => `<option value="${t}" ${theme === t ? "selected" : ""}>${t[0].toUpperCase() + t.slice(1)}</option>`).join("")}</select></div>
      <div class="list quiet-list">${moreRow("Accounts &amp; connections", "", 'data-href="#/connections" data-act="close"')}${moreRow("Views", "pages you and your agent saved", 'data-href="#/views/home" data-act="close"')}${moreRow("What you've taught it", "with undo", 'data-sheet="taught"')}${moreRow("Numbers check", m.checks_ok === false ? `<span class="neg">a check failed</span>` : "all pass", 'data-sheet="reconcile"')}</div>
      <div class="btn-row"><a class="btn" href="/agents">Agent access</a></div>
      ${formErrorField}<div class="btn-row"><a class="btn" href="#/categories" data-act="close">Categories</a><button class="btn" data-act="reload">Refresh</button><button class="btn danger" data-act="logout">Sign out</button></div><div class="btn-row"><button class="btn" data-act="logout-all">Sign out everywhere</button></div>`, (root) => {
      $("#theme", root).addEventListener("change", (e) => { store.set("mh-theme", e.target.value); applyTheme(); });
    });
  },
  async alerts() {
    const [push, accounts, meta] = await Promise.all([get("/api/push").catch(() => null), get("/api/accounts").catch(() => null), refreshMeta()]);
    const local = push?.ready ? await pushLocal().catch(() => null) : null;
    clearTimeout(toastT); $("#toast").classList.remove("show");
    openSheet(`${head("Notifications &amp; alerts") }<section class="alert-delivery">${pushSection(push, local)}</section><section data-alert-source hidden></section>${alertSection(push, accounts)}<section class="alert-history"><h2 class="section">Delivered alerts</h2><div class="list">${(push?.delivered || []).map((item, i) => {
      const [description, url, action] = {
        'Low balance':['A balance reached your low limit.','#/more','Review balances'],
        'High credit balance':['A credit balance reached your limit.','#/more','Review balances'],
        'Large charge':['A posted charge reached your limit.','#/transactions','Review activity'],
        'Budget nearing its limit':['Spending approached a budget limit.','#/plan','Review budget'],
        'Budget limit reached':['Spending reached a budget limit.','#/plan','Review budget'],
        'Safe to spend is low':['Safe to spend reached your limit.','#/dashboard?sheet=how-safe','Review breakdown'],
        'Bill tomorrow':['A bill reminder was delivered.','#/dashboard?sheet=how-safe','Review upcoming bills'],
        'Unusual charge':['An unusual spending alert was delivered.','#/transactions','Review activity'],
        'Your week':['Your weekly recap was delivered.','#/transactions','Review spending'],
      }[item.title] || (item.title.endsWith('bills tomorrow') ? ['Bill reminders were delivered.','#/dashboard?sheet=how-safe','Review upcoming bills'] : ['A money alert was delivered.',item.url,'Review summary']);
      return moreRow(esc(item.title), `${esc(fmt.time(item.sent_at))} · ${i + 1} of ${push.delivered.length}<br>${description}<br>${action}`, `data-href="${esc(url)}" data-act="close"`);
    }).join('') || `<p class="sub">${push ? 'No delivered alerts yet.' : 'History unavailable.'}</p>`}</div></section>`, root => {
      if (!push) return;
      root.querySelectorAll('[data-alert-group], .alert-privacy').forEach(group => {
        const slot = group.querySelector('[data-alert-info-slot]');
        const details = group.querySelector(':scope > .alert-info');
        if (slot && details) {
          slot.replaceWith(details);
          const row = group.querySelector('.toggle, .alert-label'), caption = details.querySelector('.cap');
          const updateInfo = () => {
            if (!group.isConnected) return resize.disconnect();
            caption.style.top = `${row.offsetHeight + 8}px`;
            row.style.marginBottom = details.open ? `${caption.offsetHeight + 16}px` : '';
          };
          const resize = new ResizeObserver(updateInfo);
          details.addEventListener('toggle', updateInfo);
          resize.observe(caption);
          resize.observe(row);
        }
      });
      const form = root.querySelector("#alert-settings"), status = form.querySelector('[role="status"]'), save = form.querySelector('[type="submit"]');
      const update = () => {
        form.querySelectorAll('[data-alert-group]').forEach(group => {
          const enabled = group.querySelector('[data-alert-kind]').checked;
          group.querySelectorAll('[data-alert-value]').forEach(el => { el.disabled = !enabled; });
          const hint = group.querySelector('[data-limit-hint]');
          if (hint) hint.hidden = !enabled || [...group.querySelectorAll('[data-account]')].some(el => el.value !== '');
        });
        form.querySelector('#push-amounts').disabled = !form.querySelector('#push-names').checked;
        save.disabled = ![...form.querySelectorAll('input')].some(el => el.type === 'checkbox' ? el.checked !== el.defaultChecked : el.value !== el.defaultValue);
      };
      form.addEventListener('input', () => { status.textContent = 'Unsaved changes'; status.className = 'cap'; save.textContent = 'Save notifications & alerts'; update(); });
      form.querySelector('[data-alert-cancel]').addEventListener('click', () => { form.reset(); update(); save.textContent = 'Save notifications & alerts'; status.className = 'cap'; status.textContent = 'Changes discarded'; });
      form.addEventListener('change', event => { const el = event.target; if (el.dataset.alertValue && el.dataset.alertValue !== 'budget_percent' && el.value !== '' && el.validity.valid) el.value = Number(el.value).toFixed(2); });
      const sourceTime = Math.max(Date.now(), Date.parse(meta?.as_of) || 0);
      const rows = accounts?.accounts || [];
      const fresh = a => a?.fetched_at && Number.isFinite(Date.parse(a.fetched_at)) && sourceTime - Date.parse(a.fetched_at) >= 0 && sourceTime - Date.parse(a.fetched_at) <= push.stale_hours * 3600000;
      const affected = [['low_balance','Low balance'],['high_credit','High credit'],['large_charge','Large charge'],['budget','Budget'],['safe','Safe to spend']].filter(([kind]) => {
          if (!push.prefs[kind]) return false;
          if (!accounts || meta?.stale || meta?.sync_ok === false) return true;
          if (kind === 'low_balance' || kind === 'high_credit') return Object.entries(push.prefs.accounts || {}).some(([id, limits]) => {
            if (limits[`${kind}_cents`] == null) return false;
            const a = rows.find(a => a.account_id === id), low = kind === 'low_balance';
            return !fresh(a) || a.type !== (low ? 'depository' : 'credit') || a[low ? 'available_cents' : 'current_cents'] == null;
          });
          if (kind === 'large_charge') return rows.some(a => a.type === 'unknown' || (['depository','credit'].includes(a.type) && !fresh(a)));
          return !rows.length || rows.some(a => !['depository','credit','investment','loan'].includes(a.type) || a.current_cents == null || !fresh(a));
        }).map(([,label]) => label);
      if (affected.length) {
        const block = root.querySelector('[data-alert-source]');
        block.hidden = !affected.length;
        block.className = 'alert-paused';
        block.innerHTML = `<h2 class="section">Alerts paused</h2><p>${esc(affected.join(', '))}</p><p class="sub">${meta?.sync_ok === false ? 'Bank sync failed.' : meta?.stale || rows.some(a => !fresh(a)) ? 'Bank data needs an update.' : 'Some balances or account types are missing.'}</p><button type="button" class="btn" data-sheet="settings">Check bank data</button>`;
      }
      if (push.last_run?.queued?.threshold_error || push.last_run?.threshold_error) {
        const block = root.querySelector('[data-alert-source]');
        block.hidden = false; block.className = 'alert-paused';
        block.innerHTML = '<h2 class="section">Alert checks failed</h2><p class="sub">Money limits could not be checked. Other reminders can still arrive.</p><button type="button" class="btn" data-sheet="settings">Check bank data</button>';
      }
      update();
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const prefs = {accounts: {...push.prefs.accounts}};
        form.querySelectorAll("[data-alert-kind]").forEach(el => { prefs[el.dataset.alertKind] = el.checked; });
        form.querySelectorAll('[data-push-pref]').forEach(el => { prefs[el.dataset.pushPref] = el.checked; });
        for (const el of form.querySelectorAll("[data-alert-value]")) {
          const value = el.value === "" ? null : Math.round(Number(el.value) * (el.dataset.alertValue === "budget_percent" ? 1 : 100));
          if (el.dataset.account) {
            const id = el.dataset.account;
            prefs.accounts[id] = {...prefs.accounts[id]};
            if (value === null) delete prefs.accounts[id][el.dataset.alertValue]; else prefs.accounts[id][el.dataset.alertValue] = value;
            if (!Object.keys(prefs.accounts[id]).length) delete prefs.accounts[id];
          } else prefs[el.dataset.alertValue] = value;
        }
        form.querySelectorAll('input, button').forEach(el => { el.disabled = true; }); status.className = 'cap'; status.textContent = "Saving…";
        try {
          const saved = await api("PUT", "/api/push/prefs", prefs); push.prefs = saved.prefs;
          form.querySelectorAll('input').forEach(el => { if (el.type === 'checkbox') el.defaultChecked = el.checked; else { if (el.value !== '' && el.dataset.alertValue !== 'budget_percent') el.value = Number(el.value).toFixed(2); el.defaultValue = el.value; } });
          status.textContent = "Notifications & alerts saved";
          save.textContent = 'Save notifications & alerts';
        }
        catch (err) { status.className = 'neg'; status.textContent = err.message === "unauthorized" ? 'Sign in to save your changes.' : 'Could not save. Your changes are kept.'; save.textContent = 'Try again'; }
        finally { form.querySelectorAll('input, button').forEach(el => { el.disabled = false; }); update(); }
      });
    });
  },
};

const pushSupported = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const b64uBytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - s.length % 4) % 4)), (c) => c.charCodeAt(0));
const bytesB64u = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
async function pushLocal() {
  if (!pushSupported() || Notification.permission !== "granted") return null;
  const reg = await Promise.race([navigator.serviceWorker.ready, new Promise((r) => setTimeout(() => r(null), 3000))]);
  return reg ? reg.pushManager.getSubscription() : null;
}
async function pushOn(publicKey) {
  const perm = await Notification.requestPermission();
  if (perm !== "granted") throw new Error(perm === "denied" ? "Notifications are blocked for Plainbook. Review this site's notification permission in your device or browser settings." : "Notifications were not allowed");
  const reg = await navigator.serviceWorker.ready;
  let sub = await reg.pushManager.getSubscription();
  const k = sub && sub.options && sub.options.applicationServerKey;
  if (sub && k && bytesB64u(k) !== publicKey) { await sub.unsubscribe(); sub = null; }
  if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uBytes(publicKey) });
  const device = /iPhone/.test(navigator.userAgent) ? "iPhone" : /iPad/.test(navigator.userAgent) ? "iPad" : /Android/.test(navigator.userAgent) ? "Android" : "Browser";
  return api("POST", "/api/push/subscribe", { subscription: sub.toJSON(), device });
}
async function pushOff() {
  const sub = await pushLocal();
  if (!sub) return;
  await api("POST", "/api/push/unsubscribe", { endpoint: sub.endpoint });
  await sub.unsubscribe();
}
const PUSH_KINDS = [
  ["bill", "Bill tomorrow", "about 7 pm the day before"],
  ["unusual", "Unusual charge", "$150+ or half a category's month"],
  ["recap", "Weekly recap", "Sunday about 6 pm"],
];
function alertSection(st, accounts) {
  if (!st) return `<div class="alert-load-error"><h2 class="section">Alerts unavailable</h2><button class="btn" data-sheet="alerts">Try again</button></div>`;
  const p = st.prefs;
  const toggle = (key, label) => `<div class="toggle"><div class="alert-label"><label for="alert-${key}">${esc(label)}</label><span data-alert-info-slot="${key}"></span></div><input id="alert-${key}" type="checkbox" data-alert-kind="${key}" ${p[key] ? "checked" : ""}></div>`;
  const input = (key, label, value, account = "") => `<div class="field"><label for="alert-${esc(key+account)}">${esc(label)}</label><input id="alert-${esc(key+account)}" type="text" inputmode="${key === 'budget_percent' ? 'numeric' : 'decimal'}" pattern="${key === 'budget_percent' ? '[0-9]{1,2}' : '[0-9]+([.][0-9]{1,2})?'}" data-alert-value="${key}" ${account ? `data-account="${esc(account)}"` : 'required'} value="${value == null ? '' : key === 'budget_percent' ? value : (value / 100).toFixed(2)}" ${account ? 'placeholder="No limit"' : ''}></div>`;
  const rows = Array.isArray(accounts) ? accounts : (accounts?.accounts || []);
  const info = text => `<details class="alert-info"><summary aria-label="About this alert">ⓘ</summary><p class="cap">${text}</p></details>`;
  return `<form id="alert-settings">
    ${[['low_balance','depository','Low balance','low_balance_cents','Available ≤ ($)'],['high_credit','credit','High credit balance','high_credit_cents','Owed ≥ ($)']].map(([kind,type,label,key,limit]) => `<section data-alert-group class="alert-group">${toggle(kind,label)}${rows.filter(a => a.type === type).map(a => input(key,`${a.name} · ${limit}`,p.accounts?.[a.account_id]?.[key],a.account_id)).join('')}<p class="cap" data-limit-hint hidden>Set an account limit.</p>${info('Alerts resume after recovery. Changing a limit starts a new check for that account.')}</section>`).join('')}
    ${accounts ? '' : '<p class="sub">Accounts unavailable. Saved account thresholds will be kept.</p>'}
    <section data-alert-group class="alert-group">${toggle('large_charge','Large charge')}${input('large_charge_cents','Charge ≥ ($)',p.large_charge_cents)}${info('Once per posted charge from the last two days. Editing the limit never repeats a delivered charge.')}</section>
    <section data-alert-group class="alert-group">${toggle('budget','Budget limits')}${input('budget_percent','Near limit (%)',p.budget_percent)}${info('Resets monthly, including rollover. Near and at-limit alerts may arrive together.')}</section>
    <section data-alert-group class="alert-group">${toggle('safe','Safe to spend')}${input('safe_cents','Available ≤ ($)',p.safe_cents)}</section>
    <h2 class="section">Reminders</h2>${PUSH_KINDS.map(([key,label,sub]) => `${toggle(key,label)}<p class="cap">${esc(sub)}</p>`).join('')}
    <section class="alert-group alert-privacy"><div class="alert-label"><h2 class="section">Privacy</h2><span data-alert-info-slot="privacy"></span></div>${info('Details off hides names and amounts. Amounts off hides money values.')}</section>
    <div class="toggle"><label for="push-names">Notification details</label><input id="push-names" type="checkbox" data-push-pref="names" ${p.names ? 'checked' : ''}></div>
    <div class="toggle"><label for="push-amounts">Notification amounts</label><input id="push-amounts" type="checkbox" data-push-pref="amounts" ${p.amounts ? 'checked' : ''}></div>
    <div class="alert-actions"><p class="cap">Save applies to all limits, reminders and privacy settings above. Closing discards unsaved changes.</p><button class="btn primary block" type="submit">Save notifications &amp; alerts</button><button class="btn block" type="button" data-alert-cancel>Cancel changes</button><p role="status" class="cap" aria-live="polite"></p></div></form>`;
}
function pushSection(st, local) {
  if (!pushSupported()) {
    const ios = /iPhone|iPad/.test(navigator.userAgent);
    return `<p class="sub">${ios ? "In Safari, use Share, then Add to Home Screen. Open Plainbook there." : "Use a browser that supports web push to enable notifications."}</p><button class="btn" data-sheet="alerts">Check again</button>`;
  }
  if (!st) return "";
  if (!st.ready) return `<p class="sub">Ask your administrator to enable delivery.</p><button class="btn" data-sheet="alerts">Check again</button>`;
  const on = !!(local && st.devices.some((d) => d.endpoint === local.endpoint));
  if (!on) {
    if (Notification.permission === "denied") return `<p class="sub neg">Notifications are blocked for Plainbook. ${/iPhone|iPad/.test(navigator.userAgent) ? 'In iOS Settings, open Notifications, select this installed app and allow notifications.' : 'Open this site’s permissions in your browser settings and allow notifications.'}</p><button class="btn" data-sheet="alerts">Check again</button>`;
    return `<p class="sub">Up to ${st.cap} alerts a day, outside ${esc(st.quiet)}.</p>
      <div class="btn-row"><button class="btn primary" data-act="push-on" data-key="${esc(st.public_key)}">Turn on notifications</button></div>`;
  }
  const lr = st.last_run;
  const runLine = lr ? `last run ${esc(fmt.time(lr.at))}${lr.sent ? ` · sent ${lr.sent}` : ""}${lr.status && lr.status !== "ok" ? ` · <span class="warn">${esc(lr.status)}</span>` : ""}` : "the sender has not run yet";
  return `
      <p class="cap">Notifications on · up to ${st.cap} a day · quiet ${esc(st.quiet)} · ${st.devices.length} device${st.devices.length === 1 ? "" : "s"} · ${runLine}</p>
      <div class="btn-row"><button class="btn" data-act="push-test" ${st.test_requested ? "disabled" : ""}>Send a test</button><button class="btn quiet" data-act="push-off">Turn off here</button></div>`;
}
function pickSheet(kind) {
  const q = { ...state.route.q };
  if (kind === "tags") {
    tagSheet(null, q);
  } else if (kind === "category") {
    openCatPicker({ title: "Category", current: q.category, foot: `<button class="btn" data-act="pick-clear" data-k="category">Any category</button>`,
      onPick: (c) => { q.category = c; closeSheet(); nav("transactions", q); } });
  } else if (kind === "account") {
    getAccounts().then((accts) => openSheet(`${head("Account")}<div class="list">${accts.map((a) => `<button class="row" style="width:100%;text-align:left" data-pick-account="${esc(a.account_id)}"><div class="main"><div class="t">${esc(a.name)}</div></div>${a.account_id === q.account ? "✓" : ""}</button>`).join("")}</div><div class="btn-row"><button class="btn" data-act="pick-clear" data-k="account">Any account</button></div>`, (root) => {
      root.querySelectorAll("[data-pick-account]").forEach((b) => b.addEventListener("click", () => { q.account = b.dataset.pickAccount; closeSheet(); nav("transactions", q); }));
    }));
  } else if (kind === "month") {
    const months = []; let m = state.today.slice(0, 7);
    for (let i = 0; i < 24; i++) { months.push(m); m = prevMonth(m); }
    openSheet(`${head("Month")}<div class="cat-grid">${months.map((x) => `<button type="button" data-pick-month="${x}" class="${x === q.month ? "on" : ""}" style="--c:transparent">${esc(fmt.month(x).replace(/(\w{3})\w* (\d{4})/, "$1 $2"))}</button>`).join("")}</div><div class="btn-row"><button class="btn" data-act="pick-clear" data-k="month">Any month</button></div>`, (root) => {
      root.querySelectorAll("[data-pick-month]").forEach((b) => b.addEventListener("click", () => { q.month = b.dataset.pickMonth; closeSheet(); nav("transactions", q); }));
    });
  }
}

const folderPick = (kind, ref, label) => `data-act="f-pick" data-kind="${esc(kind)}" data-ref="${esc(ref)}" data-label="${esc(label || "")}"`;
const tbtn = (label, attrs, cls = "") => `<button type="button" class="tbtn ${cls}" ${attrs}>${label}</button>`;
const fbAttrs = (target, id, action, extra = "") => `data-act="fb" data-target="${esc(target)}" data-id="${esc(id)}" data-action="${esc(action)}" ${extra}`;
async function tagSheet(t, q = {}) {
  const data = await get("/api/transaction-tags");
  const selected = new Set(t ? t.tags || [] : JSON.parse(q.tags || "[]"));
  const names = [...selected];
  for (const name of data.tags) if (!names.some((x) => x.toLowerCase() === name.toLowerCase())) names.push(name);
  const title = t ? `<div class="sheet-head tag-head"><button class="close" data-act="close" aria-label="Close">×</button><div><div class="title">Add tags</div></div><button type="button" class="tag-new" id="tag-new" aria-label="Create a tag">${icon("plus")}</button></div>` : head("Filter tags", "Match all selected tags");
  openSheet(`${title}<div class="search"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><input type="search" id="tag-search" aria-label="Search tags" placeholder="Search" maxlength="60"></div>${t ? `<form id="tag-create-form" hidden><div class="field"><label for="tag-name">New tag</label><input id="tag-name" maxlength="60" required></div><button class="btn outline" type="submit">${icon("plus")} Add tag</button></form>` : ""}<div id="tag-options"></div><button type="button" class="btn outline tag-create" id="tag-create" hidden></button><div class="tag-footer">${formErrorField}<button type="button" class="btn primary block" id="tag-apply">Apply</button></div>`, (root) => {
    $(".sheet", root).classList.add("tag-sheet");
    const input = $("#tag-search", root), options = $("#tag-options", root), create = $("#tag-create", root);
    function draw() {
      const search = input.value.trim().toLowerCase();
      const shown = names.filter((name) => name.toLowerCase().includes(search));
      const rows = (list) => list.map((name) => `<label class="tag-option"><span class="tag-option-name"><span class="tag-lead">${icon("tag")}</span><span>${esc(name)}</span></span><input type="checkbox" value="${esc(name)}" ${selected.has(name) ? "checked" : ""}></label>`).join("");
      const recent = shown.filter((name) => (data.recent || []).some((x) => x.toLowerCase() === name.toLowerCase())), other = shown.filter((name) => !recent.includes(name));
      options.innerHTML = `${recent.length ? `<h2 class="section">Recently used</h2>${rows(recent)}` : ""}${other.length ? `<h2 class="section">Other tags</h2>${rows(other)}` : ""}${shown.length ? "" : `<div class="tag-empty"><p>${search ? "No tags found." : "No tags yet."}</p>${t ? '<p class="cap">Create a tag to keep related transactions together.</p>' : ""}</div>`}`;
      create.hidden = !t || !search || names.some((name) => name.toLowerCase() === search);
      create.innerHTML = `${icon("plus")}<span>Create “${esc(input.value.trim())}”</span>`;
    }
    const stage = (name) => {
      name = name.trim();
      if (!name) return;
      const existing = names.find((x) => x.toLowerCase() === name.toLowerCase());
      if (!selected.has(existing || name) && selected.size >= 30) return formError(root, "Choose up to 30 tags.");
      if (!existing) names.push(name);
      selected.add(existing || name); input.value = ""; formError(root); draw();
    };
    input.addEventListener("input", () => { formError(root); draw(); });
    options.addEventListener("change", (e) => { if (e.target.checked) selected.add(e.target.value); else selected.delete(e.target.value); });
    create.addEventListener("click", () => stage(input.value));
    if (t) {
      const form = $("#tag-create-form", root), name = $("#tag-name", root);
      $("#tag-new", root).addEventListener("click", () => { form.hidden = false; name.value = input.value.trim(); name.focus(); });
      form.addEventListener("submit", (e) => { e.preventDefault(); stage(name.value); form.hidden = true; });
    }
    $("#tag-apply", root).addEventListener("click", async (e) => {
      e.target.disabled = true;
      try {
        if (t) await feedback({ target: "txn", id: t.split_of || t.id, action: "tags", tags: [...selected] }, t.split_of || t.id);
        else { if (selected.size) q.tags = JSON.stringify([...selected]); else delete q.tags; closeSheet(); nav("transactions", q); }
      } catch (err) { e.target.disabled = false; formError(root, err.message); }
    });
    draw();
  }, !!t);
}
function txnNoteSheet(t) {
  openSheet(`${head("Note")}<form id="note-form"><div class="field"><label for="txn-note">Your note</label><textarea id="txn-note" name="note" maxlength="500" rows="4">${esc(t.note || "")}</textarea></div>${formErrorField}<button type="submit" class="btn primary block">Save</button></form>`, (root) => {
    $("#txn-note", root).addEventListener("input", () => formError(root));
    $("#note-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      formError(root);
      try { await feedback({ target: "txn", id: t.split_of || t.id, action: "note", note: new FormData(e.target).get("note") }, t.split_of || t.id); } catch (err) { formError(root, err.message); }
    });
  }, true);
}
function txnRenameSheet(t) {
  openSheet(`${head("Rename", "Applies to this merchant’s charges")}<form id="rename-form">${field("label", "Merchant name", t.merchant)}${formErrorField}<button type="submit" class="btn primary block">Save</button></form>`, (root) => {
    $("#rename-form input", root).addEventListener("input", () => formError(root));
    $("#rename-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      try { await api("PATCH", "/api/merchants/" + encodeURIComponent(t.merchant_key), { label: new FormData(e.target).get("label").trim() }); closeSheet(); await route(); await teach("txn", t.id); } catch (err) { formError(root, err.message); }
    });
  }, true);
}
function txnRuleSheet(t) {
  openSheet(`${head("Create rule", "Applies to matching past and future charges")}<form id="txn-rule-form">${field("pattern", "Description contains", t.raw_name || t.merchant)}${catField("category", t.category, "Category")}${formErrorField}<button type="submit" class="btn primary block">Create rule</button></form>`, (root) => {
    $(".sheet", root).dataset.returnTxn = t.id;
    bindCatFields(root, { category: { create: true } });
    $("#txn-rule-form", root).addEventListener("submit", async (e) => {
      e.preventDefault(); const fd = new FormData(e.target);
      try { await feedback({ target: "rule", action: "create", pattern: fd.get("pattern"), category: fd.get("category"), field: "any" }, t.id); } catch (err) { formError(root, err.message); }
    });
  });
}
function pickInto(title, sub, current, onPick, o = {}) {
  const scope = o.scope ? `<div class="toggle"><label for="scope-this">Only this transaction</label><input id="scope-this" type="checkbox"></div>` : "";
  openCatPicker({ title, sub, current, allow: o.spending ? notMoneyIn : null, create: true, foot: scope, onPick: async (cat) => {
    const box = $("#scope-this"), only = o.scope && box && box.checked;
    try { await onPick(cat, only ? "this" : "merchant"); } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
  } });
  if (o.returnTxn) $("#sheet-root .sheet").dataset.returnTxn = o.returnTxn;
}
function splitSheet(t, initialMode) {
  const modes = [["equal", "Equal amounts", "equal"], ["amount", "Specific amounts", "edit"], ["percent", "Percentages", "percent"]];
  if (!initialMode) {
    openSheet(`${head("How would you like to split this transaction?")}<div class="split-choices">${modes.map(([value, label, glyph]) => `<button type="button" data-split-choice="${value}"><span>${icon(glyph)}</span>${label}</button>`).join("")}</div>`, (root) => {
      $(".sheet", root).classList.add("split-choice");
      root.querySelectorAll("[data-split-choice]").forEach((button) => button.addEventListener("click", () => splitSheet(t, button.dataset.splitChoice)));
    }, true);
    return;
  }
  const total = Math.abs(t.amount_cents);
  const partRow = (cat, cents) => `<div class="split-part"><button type="button" class="cs-field" data-cat-field="cat" aria-label="Category" style="--c:${catColor(cat)}"><span class="cs-ft">${esc(catName(cat))}</span><span class="chev" aria-hidden="true">›</span></button><input type="hidden" name="cat" value="${esc(cat)}"><input name="amt" type="number" inputmode="decimal" step="0.01" min="0.01" aria-label="Amount" value="${(cents / 100).toFixed(2)}"></div>`;
  const half = Math.floor(total / 2);
  openSheet(`${head("Split transaction")}<div class="txn-hero"><h2>${esc(t.merchant)}</h2><div class="big">${esc(fmt.money(t.amount_cents, { cents: true, plus: true }))}</div></div>
    <form id="split-form"><button type="button" id="split-mode-open" class="split-mode"><span>Split this transaction</span><span id="split-mode-label"></span>${icon("chev-down")}</button><input type="hidden" id="split-mode" value="${initialMode}">${t.pending ? '<p class="pending-notice">This transaction is pending. Its final amount may change.</p>' : ""}<p class="split-hint">Choose a category for each part. The amounts must add up to the transaction.</p><div id="parts">${partRow(t.category, total - half)}${partRow(t.category, half)}</div>
    <p id="split-left" class="cap split-status" role="status"></p>${formErrorField}<button type="button" class="btn outline block" data-split-add>${icon("plus")} Add split</button>
    <div class="btn-row"><button class="btn primary block" type="submit">Save</button></div></form>`, (root) => {
    $(".sheet", root).dataset.returnTxn = t.id;
    $(".sheet", root).classList.add("txn-editor");
    const mode = $("#split-mode", root);
    const inputs = () => [...root.querySelectorAll("input[name=amt]")];
    const values = () => inputs().map((i) => Math.round(+i.value * 100 || 0));
    const left = () => {
      const diff = (mode.value === "percent" ? 10000 : total) - values().reduce((a, b) => a + b, 0);
      const label = mode.value === "percent" ? `${(Math.abs(diff) / 100).toFixed(2)}%` : fmt.money(Math.abs(diff), { cents: true });
      $("#split-left", root).textContent = diff === 0 ? "adds up" : `${label} ${diff > 0 ? "left" : "too much"}`;
      $("#split-left", root).className = "cap " + (diff === 0 ? "pos" : "warn");
      return diff;
    };
    left();
    $(".sheet", root).addEventListener("input", () => { formError(root); left(); });
    const distribute = () => {
      const rows = inputs(), scale = mode.value === "percent" ? 10000 : total;
      let used = 0;
      rows.forEach((input, index) => {
        const boundary = Math.round(scale * (index + 1) / rows.length);
        input.value = ((boundary - used) / 100).toFixed(2); used = boundary;
        input.readOnly = mode.value === "equal";
        input.setAttribute("aria-label", mode.value === "percent" ? "Percentage" : "Amount");
        input.max = mode.value === "percent" ? "100" : "";
      });
      left();
    };
    const modeLabel = () => { $("#split-mode-label", root).textContent = "by " + modes.find(([value]) => value === mode.value)[1].toLowerCase(); };
    $("#split-mode-open", root).addEventListener("click", () => {
      openSheet(`${head("Split this transaction")}<div class="split-modes">${modes.map(([value, label]) => `<button type="button" data-split-mode="${value}" aria-pressed="${mode.value === value}">${label}${mode.value === value ? icon("check") : ""}</button>`).join("")}</div>`, (layer) => {
        layer.querySelectorAll("[data-split-mode]").forEach((button) => button.addEventListener("click", () => { mode.value = button.dataset.splitMode; modeLabel(); distribute(); formError(root); closeLayer(); }));
      }, true);
    });
    modeLabel();
    if (mode.value !== "amount") distribute();
    bindCatFields(root, { cat: { create: true } });
    $("[data-split-add]", root).addEventListener("click", (e) => {
      $("#parts", root).insertAdjacentHTML("beforeend", partRow(t.category, Math.max(0, left())));
      if (mode.value !== "amount") distribute(); else left();
      e.target.disabled = inputs().length >= 12;
    });
    $("#split-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      formError(root);
      if (left() !== 0) return formError(root, mode.value === "percent" ? "The percentages must add up to 100%." : "The parts must add up to the transaction.");
      if (values().some((value) => value <= 0)) return formError(root, "Each part must be greater than zero.");
      let used = 0, cumulative = 0;
      const amounts = values().map((value) => {
        cumulative += value;
        const boundary = mode.value === "percent" ? Math.round(total * cumulative / 10000) : cumulative;
        const amount = boundary - used; used = boundary; return amount;
      });
      const parts = [...root.querySelectorAll(".split-part")].map((p, i) => ({ category: $("input[name=cat]", p).value, amount_cents: amounts[i] }));
      try { await feedback({ target: "txn", id: t.id, action: "split", parts }, t.id); } catch (err) { if (err.message !== "unauthorized") formError(root, err.message); }
    });
  });
}
async function teach(kind, id) {
  if (kind === "item") return teachItem(id);
  if (kind === "txn") {
    const t = await get("/api/transactions/" + encodeURIComponent(id));
    const s = t.merchant_stats, mm = t.merchant_meta, inflow = t.amount_cents > 0, recurring = t.recurring;
    const split = !!t.split_of;
    const many = s.count > 1;
    const fpage = state.route.tab === "folder" && state.folder && state.folder.folder.slug === state.route.q.id && !state.folder.folder.archived ? state.folder : null;
    const inFolder = !!(fpage && fpage.charges.some((c) => c.id === t.id));
    const action = (label, glyph, attrs) => tbtn(`${icon(glyph)}<span>${label}</span>`, attrs);
    const recurringLabel = recurring ? ({ notbill: "Not a bill", cancelled: "Cancelled" }[recurring.status] || (recurring.active ? recurring.cadence : "Past pattern")) : "Not detected";
    const quick = `<div class="txn-actions">${action("Rename", "edit", 'data-act="t-rename"')}${action(`Is recurring?<span class="txn-value">${esc(recurringLabel)}${icon("chev-down")}</span>`, "clock", 'data-act="t-recurring"')}${!split ? action(`Ignore<span class="txn-value">${t.category === "transfer.ignored" ? "Ignored" : "Don't ignore"}${icon("chev-down")}</span>`, "ban", 'data-act="t-ignore"') : ""}</div>
      <div class="txn-actions">${action("Add tags", "tag", 'data-act="t-tags"')}${action(t.note ? "Edit note" : "Add note", "receipt", 'data-act="t-note"')}${action("Create rule", "bolt", 'data-act="t-rule"')}
      ${!split ? action("Split", "swap", `data-act="t-split" data-id="${esc(t.id)}"`) : ""}${split ? action("Undo split", "swap", fbAttrs("txn", t.split_of, "unsplit")) : ""}
      ${action('Reviewed<span class="switch-track" aria-hidden="true"></span>', "check", `data-act="t-review" role="switch" aria-checked="${t.confirmed}" aria-label="Reviewed"`)}</div>`;
    const other = [inflow && !split ? tbtn("It's a refund", fbAttrs("txn", t.id, "refund", 'data-scope="this"')) : "",
      t.role !== "transfer" && !split ? tbtn("It's a transfer", fbAttrs("txn", t.id, "transfer", `data-scope="${many ? "merchant" : "this"}"`)) : "",
      tbtn("Add to folder…", folderPick("txn", t.id, t.merchant)),
      inFolder ? tbtn(`Leave out of ${esc(state.folder.folder.name)}`, `data-act="f-out" data-slug="${esc(state.folder.folder.slug)}" data-ref="${esc(t.id)}"`) : ""].join("");
    openSheet(`${head(esc(fmt.date(t.date)))}<div class="txn-hero">
      ${t.pending ? '<span class="pending-pill">Pending transaction</span>' : ""}<h2>${esc(t.merchant)}</h2>
      <div class="big ${t.role === "income" && inflow ? "pos" : ""}">${esc(fmt.money(t.amount_cents, { cents: true, plus: true }))}</div>
      <div class="cat-line"><button type="button" class="chip" data-act="t-pick" data-id="${esc(t.id)}" data-cat="${esc(t.category)}" data-many="${many ? 1 : 0}" ${split ? "disabled" : ""}>${icon("tag")}<span>${esc(catName(t.category))}</span>${icon("chev-down")}</button>${split ? tag("split", "grey") : ""}</div>
      ${t.tags && t.tags.length ? `<div class="txn-tags" aria-label="Applied tags">${t.tags.slice(0, 2).map((name) => `<span class="txn-tag" title="${esc(name)}">${esc(name)}</span>`).join("")}${t.tags.length > 2 ? `<button type="button" class="txn-tag" data-act="t-tags" aria-label="View all ${t.tags.length} tags">+${t.tags.length - 2}</button>` : ""}</div>` : ""}
      </div>
      ${mm && mm.what ? `<p class="cap basis">Most likely: ${esc(mm.what)}${mm.confidence != null ? ` · ${Math.round(mm.confidence * 100)}% sure` : ""}${mm.reason ? ` · ${esc(mm.reason)}` : ""}</p>` : ""}
      ${quick}
      <div class="list quiet-list">
        ${disc("More actions", "", `<div class="tgrid">${other}</div>`)}
      </div>
      <div class="txn-facts"><div><h3>Account</h3><a href="#/account?id=${encodeURIComponent(t.account_id)}" data-act="close">${esc(t.account || "")}</a></div><div><h3>Statement description</h3><p class="raw-name">${esc(t.raw_name || "")}</p></div><p class="cap">${s.count} charge${s.count === 1 ? "" : "s"} · ${esc(fmt.money(s.total_cents))} total</p></div>
      <div class="btn-row"><a class="btn" href="#/merchant?key=${encodeURIComponent(t.merchant_key)}" data-act="close">${esc(t.merchant)} history</a></div>`, (root) => {
      $(".sheet", root).classList.add("txn-detail");
      $(".sheet", root).classList.toggle("pending", !!t.pending);
    });
    state.teachTxn = t;
    return;
  }
  if (kind === "merchant") {
    const d = await get(`/api/merchant/${encodeURIComponent(id)}`);
    if (d.series && d.series.kind !== "income") return teach("series", d.series.series_key);
    openSheet(`${head(esc(d.meta.label || d.merchant), `${d.stats.count} charges · ${esc(money0(d.stats.all_time_cents))} all time`)}
      <div class="cat-line">${pill(d.category, { path: true })} ${d.confirmed ? "" : tag("unconfirmed", "amber")}</div>
      <div class="tgrid">
        ${!d.confirmed ? tbtn(`✓ Yes, ${esc(CATS.label[d.category] || d.category)}`, fbAttrs("merchant", d.merchant_key, "confirm"), "ok") : ""}
        ${tbtn("Wrong category", `data-act="m-pick" data-id="${esc(d.merchant_key)}" data-cat="${esc(d.category)}"`)}
        ${d.role !== "transfer" ? tbtn("It's a transfer", fbAttrs("merchant", d.merchant_key, "transfer")) : ""}
        ${d.category !== "transfer.ignored" ? tbtn("Ignore it", fbAttrs("merchant", d.merchant_key, "ignore")) : ""}
        ${tbtn("Add to folder…", folderPick("merchant", d.merchant_key, d.meta.label || d.merchant))}
      </div><p class="cap">Applies to all ${d.stats.count} charges</p>`);
    return;
  }
  if (kind === "series") {
    const d = await get("/api/recurring");
    const r = d.series.find((x) => x.series_key === id);
    if (!r) return toast("Not found");
    const listed = d.bills.some((b) => b.series_key === r.series_key);
    openSheet(`${head(esc(r.merchant), `${esc(r.cadence)} · ${esc(fmt.money(r.typical_cents))} typical · ${r.occurrences}× seen`)}
      <div class="cat-line">${pill(r.category, { path: true })} ${tag(({ bill: "bill", subscription: "subscription", debt_payment: "debt payment", income: "income" }[r.kind]) || r.kind, "grey")}${r.status ? tag(r.status === "notbill" ? "not a bill" : r.status, "grey") : ""}</div>
      <div class="tgrid">
        ${r.kind !== "income" && !listed && r.status !== "notbill" ? tbtn("Track as a bill", fbAttrs("series", r.series_key, "bill")) : ""}
        ${r.kind !== "income" && r.status !== "notbill" ? tbtn("Not a bill", fbAttrs("series", r.series_key, "not_bill")) : ""}
        ${r.kind !== "subscription" && r.kind !== "income" ? tbtn("It's a subscription", fbAttrs("series", r.series_key, "subscription")) : ""}
        ${r.status !== "cancelled" && r.kind !== "income" ? tbtn("I cancelled it", fbAttrs("series", r.series_key, "cancelled")) : ""}
        ${r.kind === "subscription" && r.status !== "keep" ? tbtn("Keep it", fbAttrs("series", r.series_key, "keep")) : ""}
        ${tbtn("Wrong category", `data-act="m-pick" data-id="${esc(r.merchant_key)}" data-cat="${esc(r.category)}"`)}
        ${tbtn("Add to folder…", folderPick("series", r.series_key, r.merchant))}
      </div><p class="cap">"Not a bill" and "cancelled" leave bills and safe to spend; it stays in Bills › All.</p>
      <div class="btn-row"><a class="btn" href="#/merchant?key=${encodeURIComponent(r.merchant_key)}" data-act="close">History</a></div>`);
    return;
  }
  if (kind === "bill") {
    const d = await get("/api/recurring");
    const b = d.bills.find((x) => String(x.id) === String(id));
    if (!b) return toast("Not found");
    openSheet(`${head(esc(b.label), esc(b.basis || "on your list"))}
      <div class="tgrid">${tbtn("Paid by card", fbAttrs("bill", b.id, "card"))}${tbtn("Paid elsewhere", fbAttrs("bill", b.id, "elsewhere"))}${tbtn("Remove from my list", fbAttrs("bill", b.id, "remove"))}${tbtn("Add to folder…", folderPick("bill", String(b.id), b.label))}</div>
      <p class="cap">Card or elsewhere: it leaves checking's safe to spend.</p>
      <div class="btn-row"><button class="btn" data-sheet="bill-edit" data-id="${b.id}">Edit the bill</button></div>`);
    return;
  }
  if (kind === "category") {
    const month = state.route.q.month;
    const d = await get(`/api/category/${encodeURIComponent(id)}${month ? "?month=" + month : ""}`);
    openSheet(`${head(`What's in ${esc(d.node.label)}?`, "Move a merchant that doesn't belong; every charge from it moves too")}
      <div class="list">${d.top_merchants.map((m) => `<div class="row"><div class="main"><div class="t">${esc(m.merchant)}</div><div class="s">${m.count}× · ${esc(money0(m.cents))}</div></div><button class="btn small" data-act="m-pick" data-id="${esc(m.merchant_key)}" data-cat="${esc(m.category)}">Move</button></div>`).join("") || `<div class="sub">Nothing filed here yet.</div>`}</div>
      <div class="btn-row"><button type="button" class="btn" ${folderPick("category", d.node.id, d.node.label)}>Add to folder…</button></div>`);
  }
}
Object.assign(sheets, {
  async txn(el) { const day = $("#sheet-root [data-calendar-day]") ? $("#sheet-root .sheet").dataset.calendarDate : null; await teach("txn", el.dataset.id); if (day) $("#sheet-root .sheet").dataset.returnDay = day; },
  async item(el) { return teachItem(el.dataset.id); },
  async changed() {
    const d = state.lastHome || await get("/api/home");
    const ch = d.changed;
    openSheet(`${head("Since you last opened", ch.since ? esc(fmt.time(ch.since)) : "")}
      <div class="kv"><span>New transactions</span><span>${ch.new_count} · ${esc(fmt.money(ch.new_cents, { plus: true }))} net</span></div>
      ${ch.posted_bills.length ? `<h2 class="section">Bills that posted</h2><div class="list">${ch.posted_bills.map((b) => `<div class="row" data-href="#/merchant?key=${encodeURIComponent(b.merchant_key)}"><div class="main"><div class="t">${esc(b.merchant)}</div><div class="s">${esc(fmt.date(b.date, { short: true }))}</div></div><div class="amt">${esc(fmt.money(b.amount_cents, { cents: true }))}</div></div>`).join("")}</div>` : ""}
      ${ch.unusual.length ? `<h2 class="section">Unusual</h2><div class="list">${ch.unusual.map((u) => `<div class="row" data-sheet="txn" data-id="${esc(u.id)}" ${teachAttrs("txn", u.id)}><div class="main"><div class="t">${esc(u.merchant)}</div><div class="s">${esc(fmt.date(u.date, { short: true }))} · ${u.why === "share" ? "half or more of its category's typical month" : "$150 or more"}</div></div><div class="amt">${esc(fmt.money(u.amount_cents, { cents: true }))}</div></div>`).join("")}</div>` : ""}
      <div class="btn-row"><a class="btn" href="#/transactions" data-act="close">All transactions</a></div>`);
  },
  async insights() {
    const d = state.lastHome || await get("/api/home");
    openSheet(`${head("Worth knowing", "computed from your data; each with its basis")}
      <div class="list">${d.insights.map((i) => `<div class="row ins-row" data-href="${esc(i.link)}"><div class="main"><div class="t" style="white-space:normal">${esc(i.text)}${i.estimate ? " " + estimate(i.basis) : ""}</div><div class="cap basis">${esc(i.basis || "")}</div></div><span class="chev" aria-hidden="true">›</span></div>`).join("")}</div>`);
  },
  async paydays() {
    const d = await get("/api/recurring");
    const p = d.paydays;
    openSheet(`${head("Payday", p.next ? esc(fmt.date(p.next)) : "not found yet")}
      <p class="sub" style="white-space:normal">${esc(p.basis || "")}</p>${p.confirmed ? `<p>${tag("confirmed by deposits")}</p>` : p.source === "calendar" ? `<p>${estimate(p.basis)}</p>` : ""}`);
  },
  async taught() {
    const rows = await get("/api/feedback?limit=40");
    const list = Array.isArray(rows) ? rows : rows.items || [];
    openSheet(`${head("What you've taught it", "newest first")}
      <div class="list">${list.length ? list.map((f) => `<div class="row"><div class="main"><div class="t">${esc(f.label || f.target_id)}</div><div class="s" style="white-space:normal">${esc(f.summary || f.action)} · ${esc(fmt.time(f.created_at))}</div></div>${f.undone_at ? tag("undone", "grey") : `<button class="btn small" data-act="undo" data-id="${esc(f.id)}">Undo</button>`}</div>`).join("") : `<div class="sub">Nothing yet. Long-press any charge, bill or category to teach it.</div>`}</div>`);
  },
  async "add-bank"(el) {
    const conn = state.conn || {}, cur = (conn.cost && conn.cost.add_bank) || {};
    if (el.getAttribute("aria-disabled") === "true") return toast(conn.helper && conn.helper.installed === false ? "Connections are not set up on the server yet" : LINK_ACTIVE.includes((conn.link || {}).state) ? "A connection is already in progress" : cur.label || "Cost not confirmed yet");
    const d = await get("/api/connections");
    const c = (d.cost && d.cost.add_bank) || {};
    if (!c.confirmed || !c.available || !c.text) { toast(c.label || "Cost not confirmed yet"); return route(); }
    const text = c.text;
    openSheet(`${head("Add a bank", "a new connection through Plaid")}
      <div class="cost">${c.monthly_cents ? `<div class="big">${esc(money0(c.monthly_cents))}<span class="unit"> a month</span></div>` : ""}<p class="sub" style="white-space:normal">${esc(text)}</p>
      ${(d.cost && d.cost.sources || []).map((s) => `<a class="srclink cap" href="${esc(s.url)}" target="_blank" rel="noopener">source ↗</a><span class="cap"> · fetched ${esc(fmt.time(s.fetched_at))}</span>`).join(" ")}</div>
      <p class="cap">Adding accounts at a bank you already connected is free: use Add accounts on that bank instead.</p>
      <div class="toggle"><label for="cost-ok">I understand the cost and want to add a bank</label><input id="cost-ok" type="checkbox"></div>
      <div class="btn-row"><button class="btn primary" id="add-bank-go" disabled>Continue to Plaid</button></div>`, (root) => {
      $("#cost-ok", root).addEventListener("change", (e) => { $("#add-bank-go", root).disabled = !e.target.checked; });
      $("#add-bank-go", root).addEventListener("click", async () => {
        try { if (await startLink("add_bank", null, { confirm_cost: true, cost_text: text }) === false) { closeSheet(); route(); } } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
      });
    });
  },
});

const LP = { t: null, x: 0, y: 0, at: 0, swallow: false };
function lpFire(el) {
  clearTimeout(LP.t); LP.t = null;
  if (Date.now() - LP.at < 700) return;
  LP.at = Date.now(); LP.swallow = true;
  el.classList.add("pressed"); setTimeout(() => el.classList.remove("pressed"), 220);
  teach(el.dataset.teach, el.dataset.teachId).catch((err) => { if (err.message !== "unauthorized") toast(err.message); });
}
document.addEventListener("pointerdown", (e) => {
  const el = e.target.closest("[data-teach]");
  if (!el || (e.pointerType === "mouse" && e.button !== 0)) return;
  LP.x = e.clientX; LP.y = e.clientY;
  clearTimeout(LP.t);
  LP.t = setTimeout(() => lpFire(el), 480);
});
document.addEventListener("pointermove", (e) => { if (LP.t && (Math.abs(e.clientX - LP.x) > 10 || Math.abs(e.clientY - LP.y) > 10)) { clearTimeout(LP.t); LP.t = null; } }, { passive: true });
["pointerup", "pointercancel", "scroll"].forEach((ev) => document.addEventListener(ev, () => { clearTimeout(LP.t); LP.t = null; }, { passive: true }));
document.addEventListener("click", (e) => { if (LP.swallow) { LP.swallow = false; e.preventDefault(); e.stopImmediatePropagation(); } }, true);
["pointerdown", "touchstart", "keydown"].forEach((ev) => document.addEventListener(ev, () => { LP.swallow = false; }, { capture: true, passive: true }));
document.addEventListener("contextmenu", (e) => { const el = e.target.closest("[data-teach]"); if (!el) return; e.preventDefault(); lpFire(el); });

document.addEventListener("click", async (e) => {
  const yn = e.target.closest("[data-yn]");
  if (yn) {
    const row = yn.closest("[data-csub]"), on = yn.getAttribute("aria-pressed") !== "true";
    row.querySelectorAll("[data-yn]").forEach((b) => b.setAttribute("aria-pressed", "false"));
    yn.setAttribute("aria-pressed", String(on)); row.dataset.ok = on ? yn.dataset.yn : ""; return;
  }
  const bar = e.target.closest(".bar-g");
  if (bar) {
    const q = { ...state.route.q }; q.month = bar.dataset.month;
    if (["category", "merchant", "spending", "folder"].includes(state.route.tab)) { nav(state.route.tab, q); return; }
  }
  const opener = e.target.closest("[data-teach-open]");
  if (opener) { try { await teach(opener.dataset.teachOpen, opener.dataset.teachId); } catch (err) { if (err.message !== "unauthorized") toast(err.message); } return; }
  const t = e.target.closest("[data-act],[data-sheet],[data-nav],[data-pick],[data-toggle],[data-href],[data-picker] button");
  if (!t) return;
  if (t.closest(".cs-list")) return;
  if (t.dataset.href) { if (t.closest(".sheet")) closeSheet(); location.hash = t.dataset.href; return; }
  if (t.dataset.href === "" && !t.dataset.sheet) return;
  if (t.dataset.nav) {
    const q = {}; for (const [k, v] of Object.entries(t.dataset)) if (k.startsWith("q")) q[k.slice(1).toLowerCase()] = v;
    nav(t.dataset.nav, q); return;
  }
  if (t.dataset.sheet) { e.preventDefault(); try { await sheets[t.dataset.sheet](t); } catch (err) { if (err.message !== "unauthorized") toast(err.message); } return; }
  if (t.dataset.pick) { pickSheet(t.dataset.pick); return; }
  if (t.dataset.toggle) { const q = { ...state.route.q }; const k = t.dataset.toggle; if (k === "folder" || k === "role") delete q[k]; else if (k === "merchant") { delete q.merchant; delete q.txn; } else if (k === "dates") { delete q.from; delete q.to; } else if (q[k] === "1") delete q[k]; else q[k] = "1"; nav("transactions", q); return; }
  const act = t.dataset.act;
  try {
    if (act === "close") { if (t.tagName === "A") { closeSheet(); location.hash = t.getAttribute("href"); } else await dismissSheet(); }
    else if (act === "reload") { closeSheet(); accountsCache = null; await refreshMeta(); await route(); }
    else if (act === "view-undo") { t.disabled = true; await api("POST", "/api/views/" + encodeURIComponent(t.dataset.id) + "/undo"); toast("View undone"); await route(); }
    else if (act === "view-reset") { if (!confirm("Reset this view to its built-in default?")) return; t.disabled = true; await api("POST", "/api/views/" + encodeURIComponent(t.dataset.id) + "/reset"); toast("View reset"); await route(); }
    else if (act === "logout") {
      const sheet = t.closest(".sheet"); formError(sheet);
      try {
        await pushOff().catch(() => {});
        await api("POST", "/api/logout");
        purgeLocal(); closeSheet(); showLogin();
      } catch (err) {
        if (err.message === "unauthorized") closeSheet();
        else { formError(sheet, sessionRequestRefused(err) ? "Sign out didn't finish. You're still signed in. Select Sign out to try again." : err.message); t.scrollIntoView({ block: "center" }); }
      }
    }
    else if (act === "logout-all") {
      if (!confirm("Sign out on every device and browser, including this one?")) return;
      const sheet = t.closest(".sheet"); formError(sheet);
      try {
        await pushOff().catch(() => {});
        await api("POST", "/api/logout", { everywhere: true });
        purgeLocal(); closeSheet(); showLogin();
      } catch (err) {
        if (err.message === "unauthorized") closeSheet();
        else { formError(sheet, sessionRequestRefused(err) ? "Sign out didn't finish. You're still signed in. Try again." : err.message); t.scrollIntoView({ block: "center" }); }
      }
    }
    else if (act === "resync") { closeSheet(); await resync(); }
    else if (act === "more") {
      t.disabled = true; const p = new URLSearchParams(ACT.params); p.set("offset", ACT.next);
      const d = await get("/api/transactions?" + p);
      Object.assign(ACT, { items: ACT.items.concat(d.items), next: d.next_offset, shown: d.shown, months: { ...ACT.months, ...d.months }, days: { ...ACT.days, ...d.days } });
      $("#txn-list").innerHTML = txnRows(ACT.items);
      $("#more").innerHTML = txnFoot();
    }
    else if (act === "period") { store.set("mh-period", t.dataset.period); closeSheet(); const q = { ...state.route.q }; if (q.period || q.month) { delete q.period; delete q.month; nav(state.route.tab, q); } else await route(); }
    else if (act === "sort") { store.set("mh-sort", t.dataset.sort); closeSheet(); await route(); }
    else if (act === "sp-period" || act === "sp-at") {
      const q = { ...state.route.q }; delete q.period; delete q.month; delete q.at;
      if (act === "sp-period") store.set("mh-period", t.dataset.period); else if (!t.dataset.cur) q.at = t.dataset.at;
      if (new URLSearchParams(q).toString() !== new URLSearchParams(state.route.q).toString()) nav("spending", q); else await route();
    }
    else if (act === "sp-week") { store.set("mh-week-sort", t.dataset.sort); await route(); }
    else if (act === "sp-tab") { store.set("mh-sp-tab", t.dataset.tab); await route(); }
    else if (act === "sp-bills") { store.set("mh-bills", !!t.checked); await route(); }
    else if (act === "sp-open") { const open = t.getAttribute("aria-expanded") !== "true"; t.setAttribute("aria-expanded", String(open)); $("#sp-split").hidden = !open; $(".chev", t).textContent = open ? "⌃" : "⌄"; }
    else if (act === "subs-all") { document.querySelectorAll("[data-csub]").forEach((r) => { if (!r.dataset.ok) { r.dataset.ok = "1"; r.querySelector('[data-yn="1"]').setAttribute("aria-pressed", "true"); } }); }
    else if (act === "subs-save") {
      const items = [];
      for (const r of document.querySelectorAll("[data-csub]")) {
        if (!r.dataset.ok) continue;
        const amt = Math.round(parseFloat(String(r.querySelector("[data-amt]").value).replace(/[$,\s]/g, "")) * 100);
        if (r.dataset.ok === "1" && !(amt > 0)) { toast("An amount is needed for each ✓"); return; }
        const tend = r.querySelector("[data-tend]");
        if (r.dataset.ok === "1" && tend && !tend.value) { toast("A free trial needs the day it ends"); return; }
        items.push(r.dataset.ok === "1" ? { id: +r.dataset.csub, ok: true, amount_cents: amt, ...(tend ? { trial_ends_on: tend.value } : {}) } : { id: +r.dataset.csub, ok: false });
      }
      if (!items.length) { toast("Tap ✓ or ✗ on a row first"); return; }
      t.disabled = true;
      let res;
      try { res = await api("POST", "/api/subscriptions/confirm", { items }); } finally { t.disabled = false; }
      if (res.changed > 0 || !state.subsUndo) state.subsUndo = res.before;
      toast(meta(res.confirmed ? `${res.confirmed} confirmed` : "", res.declined ? `${res.declined} not yours` : ""), { undo: "subs", undoAct: "subs-undo" }); await route();
    }
    else if (act === "trial") {
      t.disabled = true;
      let r;
      try { r = await api("POST", "/api/trials/" + t.dataset.id, { action: t.dataset.action }); } finally { t.disabled = false; }
      const ends = t.dataset.ends ? "ends " + fmt.date(t.dataset.ends) : "";
      state.trialNotice = { id: r.id, text: t.dataset.action === "cancelled" ? `Trial marked cancelled${ends ? " · " + ends : ""}` : "Trial marked to keep" }; await route();
    }
    else if (act === "trial-undo") { t.disabled = true; await api("POST", "/api/trials/" + t.dataset.id + "/undo"); state.trialNotice = null; toast("Undone"); await route(); }
    else if (act === "candidate-undo") { const u = state.candidateUndo; if (u.feedback) await api("POST", "/api/feedback/" + u.feedback + "/undo"); else await api("PATCH", "/api/bills/" + u.id, { ends_on: u.ends_on, cancel_intent: u.cancel_intent }); state.candidateUndo = null; await route(); toast("Cancellation record undone"); }
    else if (act === "subs-undo") { if (state.subsUndo) { await api("POST", "/api/subscriptions/confirm", { items: state.subsUndo }); state.subsUndo = null; toast("Undone"); await route(); } }
    else if (act === "adopt") { await api("POST", "/api/plan/suggest"); toast("Plan created"); await route(); }
    else if (act === "del-budget") { await api("DELETE", "/api/plan/" + t.dataset.cat); toast("Removed"); closeSheet(); await route(); }
    else if (act === "mark") { const st = t.dataset.status; await api("PATCH", "/api/recurring/" + encodeURIComponent(t.dataset.key), { status: st }); toast(st === "dismiss" ? "Hidden" : "Saved"); closeSheet(); await route(); }
    else if (act === "goal-done") { await api("PATCH", "/api/goals/" + t.dataset.id, { done: t.dataset.done === "1" }); toast("Saved"); closeSheet(); await route(); }
    else if (act === "goal-del") { if (!confirm("Delete this goal?")) return; await api("DELETE", "/api/goals/" + t.dataset.id); toast("Deleted"); closeSheet(); await route(); }
    else if (act === "bill-del") { if (!confirm("Remove this bill from your list?")) return; await api("DELETE", "/api/bills/" + t.dataset.id); toast("Removed"); closeSheet(); await route(); }
    else if (act === "cat-filter") catFilterSheet(t.dataset.sheetK);
    else if (act === "qset") {
      const q = { ...state.route.q }, v = t.dataset.v;
      if (v === "range") { closeSheet(); return; }
      (t.dataset.clear || "").split(",").filter(Boolean).forEach((k) => delete q[k]);
      if (v.startsWith("p:")) { delete q.month; q.period = v.slice(2); closeSheet(); nav(state.route.tab, q); return; }
      if (v && !(t.dataset.k === "sort" && v === "new") && !(t.dataset.k === "amount" && v === "all")) q[t.dataset.k] = v; else delete q[t.dataset.k];
      closeSheet(); nav(state.route.tab, q);
    }
    else if (act === "pick-clear") { const q = { ...state.route.q }; delete q[t.dataset.k]; closeSheet(); nav("transactions", q); }
    else if (act === "check") {
      const card = t.closest(".check"); if (card) card.classList.add("gone");
      const r = await api("POST", "/api/checks/" + encodeURIComponent(t.dataset.key), { action: t.dataset.action });
      toast(r.remaining ? `${r.remaining} left` : "All confirmed");
      if (card) setTimeout(() => card.remove(), 180); else await route();
      const hero = $(".hero"); if (hero) hero.textContent = r.remaining;
    }
    else if (act === "fb") {
      const body = { target: t.dataset.target, id: t.dataset.id, action: t.dataset.action };
      if (t.dataset.scope) body.scope = t.dataset.scope;
      if (t.dataset.category) body.category = t.dataset.category;
      const returnTxn = t.closest(".sheet")?.dataset.returnTxn || (t.closest(".txn-detail") && body.target === "txn" ? body.id : null);
      t.disabled = true; await feedback(body, returnTxn);
    }
    else if (act === "rule-undo") {
      t.disabled = true; $("#toast").classList.remove("show");
      await undoRules(t.dataset.id.split(",").map(Number)); PLAN.last = [];
      if (t.closest(".sheet")) closeSheet();
      toast("Undone"); await rerender();
    }
    else if (act === "drift") {
      const x = driftOf(t.dataset.key); if (!x) return;
      t.disabled = true; const id = await postRule(x.rule);
      if (t.closest(".sheet")) closeSheet();
      ruleToast(`${x.label}: ${fmt.money(x.charged_cents)} from now on`, [id]); await rerender();
    }
    else if (act === "psugg") {
      const sg = PLAN.data && PLAN.data.suggestion; if (!sg) return;
      t.disabled = true; const id = await postRule(sg.rule_one);
      ruleToast(`${sg.label} moved to ${fmt.date(sg.to_payday, { short: true })}`, [id]); await rerender();
    }
    else if (act === "e-move") { const l = $(".emove", t.closest(".sheet")); l.hidden = !l.hidden; t.setAttribute("aria-expanded", String(!l.hidden)); if (!l.hidden) $("button", l).focus(); }
    else if (act === "e-move-to" || act === "e-paid") {
      const s = $("[data-edit-form]", t.closest(".sheet")), src = state.editFrom || {};
      const v = act === "e-paid" ? "paid" : t.dataset.v;
      await movePaycheck(src.key, src.orig, v, act === "e-paid" ? `${src.label}: paid early` : `${src.label} moved to ${fmt.date(v, { short: true })}`);
    }
    else if (act === "carry") { await api("POST", "/api/planner/carry", { on: t.checked }); await rerender(); }
    else if (act === "pay-on") {
      if (t.dataset.src === "hand") await api("PATCH", `/api/pay-series/${t.dataset.payId}`, { active: t.checked });
      else await api("POST", "/api/pay-series", { series_key: t.dataset.key, active: t.checked });
      await rerender();
    }
    else if (act === "undo") { const history = t.closest(".sheet") && !t.closest(".sheet-notice"); t.disabled = true; clearToast(); await undoFeedback(t.dataset.id); if (history) sheets.taught(); }
    else if (act === "t-pick") {
      const tx = state.teachTxn;
      pickInto("Which category?", tx ? `${tx.merchant} · ${fmt.money(tx.amount_cents, { cents: true })}` : "", t.dataset.cat, (cat, scope) => feedback({ target: "txn", id: t.dataset.id, action: "category", category: cat, scope: t.dataset.many === "1" ? scope : "this" }, t.dataset.id), { scope: t.dataset.many === "1", returnTxn: t.dataset.id });
    }
    else if (act === "t-split") { if (state.teachTxn) splitSheet(state.teachTxn); }
    else if (act === "t-tags") { if (state.teachTxn) await tagSheet(state.teachTxn); }
    else if (act === "t-note") { if (state.teachTxn) txnNoteSheet(state.teachTxn); }
    else if (act === "t-rename") { if (state.teachTxn) txnRenameSheet(state.teachTxn); }
    else if (act === "t-rule") { if (state.teachTxn) txnRuleSheet(state.teachTxn); }
    else if (act === "t-ignore") {
      const tx = state.teachTxn; if (!tx) return;
      const ignored = tx.category === "transfer.ignored";
      openSheet(`${head("Ignore transaction", "Ignored charges stay in your history and leave spending totals.")}<div class="split-modes"><button type="button" data-ignore="include" aria-pressed="${!ignored}">Don't ignore${!ignored ? icon("check") : ""}</button><button type="button" data-ignore="ignore" aria-pressed="${ignored}">Ignore from spending${ignored ? icon("check") : ""}</button></div>`, (root) => {
        $(".sheet", root).dataset.returnTxn = tx.id;
        root.querySelectorAll("[data-ignore]").forEach((button) => button.addEventListener("click", async () => {
          try {
            if (button.dataset.ignore === "ignore") await feedback({ target: "txn", id: tx.id, action: "ignore", scope: "this" }, tx.id);
            else if (ignored) pickInto("Include this transaction", "Choose the category it belongs to", tx.category, (category) => feedback({ target: "txn", id: tx.id, action: "category", category, scope: "this" }, tx.id), { returnTxn: tx.id });
            else { closeSheet(); await teach("txn", tx.id); }
          } catch (err) { toast(err.message); }
        }));
      });
    }
    else if (act === "t-recurring") {
      const tx = state.teachTxn; if (!tx) return;
      if (tx.recurring) await teach("series", tx.recurring.series_key);
      else {
        await sheets["bill-edit"]({ dataset: { id: "" } });
        $("#bill-form [name=label]").value = tx.merchant;
        $("#bill-form [name=amount]").value = (Math.abs(tx.amount_cents) / 100).toFixed(2);
      }
      $("#sheet-root .sheet").dataset.returnTxn = tx.id;
    }
    else if (act === "t-review") { const tx = state.teachTxn; if (tx) { t.disabled = true; try { await feedback({ target: "txn", id: tx.split_of || tx.id, action: "reviewed", reviewed: !tx.confirmed }, tx.split_of || tx.id); } finally { t.disabled = false; } } }
    else if (act === "m-pick") pickInto("Which category?", "every charge from this merchant moves", t.dataset.cat, (cat) => feedback({ target: "merchant", id: t.dataset.id, action: "category", category: cat }));
    else if (act === "q-answer" || act === "q-other") {
      const key = t.dataset.key, [kind, ...rest] = key.split(":"), ident = rest.join(":");
      const target = { merchant: "merchant", series: "series", bill: "bill" }[kind] || kind;
      const send = async (action, category, bill) => {
        const card = $(".qcard"); if (card) card.classList.add("gone");
        await feedback({ target, id: ident, action, check_key: key, ...(category ? { category } : {}), ...(bill ? { bill_id: +bill } : {}) });
      };
      if (act === "q-other") pickInto("Which category?", "your answer becomes the rule", t.dataset.cat, (cat) => send("category", cat));
      else { t.disabled = true; await send(t.dataset.action, t.dataset.category, t.dataset.bill); }
    }
    else if (act === "q-skip") { QUEUE.skipped.add(t.dataset.key); await route(); }
    else if (act === "r-answer") { t.setAttribute("aria-disabled", "true"); if (t.disabled !== undefined) t.disabled = true; await feedback({ target: "receipt", id: t.dataset.id, action: t.dataset.action, ...(t.dataset.key ? { check_key: t.dataset.key } : {}) }); }
    else if (act === "r-later") { t.disabled = true; await api("POST", "/api/checks/" + encodeURIComponent(t.dataset.key), { action: "later" }); toast("Kept waiting"); await route(); }
    else if (act === "r-retry") { const files = UP.queue; UP.queue = []; await uploadReceipts(files, { fresh: t.dataset.fresh === "1" }); }
    else if (act === "r-photo") openSheet(`${head("Photo")}<img class="rphoto-full" src="${esc(t.dataset.src)}" alt="Receipt photo">`);
    else if (act === "r-delete") rDeleteSheet(t.dataset.id, t.dataset.linked === "1");
    else if (act === "r-delete-go") await rDelete(t);
    else if (act === "i-scope") { state.itemScope = t.dataset.scope; t.parentElement.querySelectorAll("button").forEach((b) => { b.classList.toggle("on", b === t); b.setAttribute("aria-pressed", String(b === t)); }); }
    else if (act === "i-yes") { t.disabled = true; await feedback({ target: "item", id: t.dataset.id, action: "category", scope: state.itemScope || "everywhere", category: t.dataset.cat }); }
    else if (act === "i-pick") { const id = t.dataset.id; pickInto("Which category?", "", t.dataset.cat, (cat) => feedback({ target: "item", id, action: "category", scope: state.itemScope || "everywhere", category: cat }), { spending: true }); }
    else if (act === "chart-tab") {
      const card = t.closest(".card"); card.querySelectorAll(".seg [data-act=chart-tab]").forEach((b) => b.classList.toggle("on", b === t));
      card.querySelectorAll(".chart-pane").forEach((p) => { p.hidden = p.dataset.pane !== t.dataset.k; });
    }
    else if (act === "link") { t.disabled = true; await startLink(t.dataset.mode, t.dataset.inst); }
    else if (act === "push-on") { await pushOn(t.dataset.key); await sheets.alerts(); }
    else if (act === "push-off") { await pushOff(); await sheets.alerts(); }
    else if (act === "push-test") { t.disabled = true; await api("POST", "/api/push/test"); toast("Test requested: it arrives within a minute"); }
    else if (act === "f-new") newFolderSheet();
    else if (act === "f-pick") await openFolderPicker({ kind: t.dataset.kind, ref: t.dataset.ref, sub: t.dataset.label });
    else if (act === "f-add-cat") openFolderAdd(t.dataset.slug, state.folder && state.folder.folder.slug === t.dataset.slug ? state.folder.folder.name : t.dataset.slug);
    else if (act === "f-add" || act === "f-remove" || act === "f-out") {
      t.setAttribute("aria-disabled", "true");
      const body = act === "f-out" ? { action: "add", slug: t.dataset.slug, kind: "txn", ref: t.dataset.ref, mode: "out" } : { action: act === "f-add" ? "add" : "remove", slug: t.dataset.slug, kind: t.dataset.kind, ref: t.dataset.ref };
      if (await folderFb(body)) await route(); else t.removeAttribute("aria-disabled");
    }
    else if (act === "f-rename") renameFolderSheet(t.dataset.slug, t.dataset.name);
    else if (act === "f-archive") { t.disabled = true; if (await folderFb({ action: "archive", slug: t.dataset.slug })) nav("spending"); else t.disabled = false; }
  } catch (err) { if (err.message !== "unauthorized") toast(err.message); }
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape") dismissSheet().catch((err) => toast(err.message)); });
let searchT;
document.addEventListener("input", (e) => {
  if (e.target.id !== "q") return;
  clearTimeout(searchT);
  searchT = setTimeout(() => { if (parseHash().tab !== "transactions") return; const q = { ...state.route.q }; if (e.target.value.trim()) q.q = e.target.value.trim(); else delete q.q; nav("transactions", q); }, 350);
});
document.addEventListener("keydown", (e) => {
  const r = e.target.closest && e.target.closest(".fsugg, .fadd");
  if (r && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); r.click(); }
});
$("#view").addEventListener("rendered", () => {
  fitSummary();
  const on = $(".lens .on"); if (!on) return;
  const l = on.closest(".lens"), r = on.getBoundingClientRect(), lr = l.getBoundingClientRect();
  if (r.right > lr.right - 8 || r.left < lr.left) l.scrollLeft += r.left - lr.left - 24;
});
window.addEventListener("resize", () => fitSummary());
document.fonts.ready.then(() => fitSummary());
$("#view").addEventListener("rendered", () => { const q = $("#q"); if (q && state.route.q.q && document.activeElement !== q) { q.focus({ preventScroll: true }); q.setSelectionRange(q.value.length, q.value.length); } });
$("#asof").addEventListener("click", () => sheets.settings().catch((err) => { if (err.message !== "unauthorized") toast(err.message); }));
window.addEventListener("hashchange", route);
window.addEventListener("online", () => { state.offline = false; route(); });
window.addEventListener("offline", () => { state.offline = true; renderAsOf(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && state.meta) route(); });

function applyTheme() {
  const t = store.get("mh-theme", "auto");
  if (t === "auto") document.documentElement.removeAttribute("data-theme"); else document.documentElement.dataset.theme = t;
  const band = getComputedStyle(document.documentElement).getPropertyValue("--band-1").trim();
  if (!band) { window.addEventListener("load", applyTheme, { once: true }); return; }
  document.querySelectorAll('meta[name="theme-color"]').forEach((m) => (m.content = band));
}
async function boot() {
  applyTheme();
  try {
    const [m] = await Promise.all([get("/api/meta"), loadLogos()]);
    store.set("mh-signed-in", true);
    setMeta(m);
    renderAsOf(); watchSync();
    $("#tabs").style.display = ""; $("#app").classList.remove("signed-out");
    await route();
    loadCatHints();
  } catch (e) {
    if (e.message === "offline") { if (signedIn()) LOGOS = store.get("mh-last-logos", {}); renderAsOf(); const m = signedIn() ? store.get("mh-meta") : null; if (m) setMeta(m); await route(); }
  }
}
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
  navigator.serviceWorker.addEventListener("message", (e) => {
    if (e.data && e.data.type === "open" && typeof e.data.url === "string" && e.data.url.startsWith("#/")) { closeSheet(); location.hash = e.data.url; }
  });
}
boot();
})();
