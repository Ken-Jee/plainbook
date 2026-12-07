(function (root, factory) {
  "use strict";
  const M = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = M;
  if (root) root.MHCatSearch = M;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const TIER = { exact: 1000, prefix: 900, wordstart: 800, words: 700, substring: 600, alias: 500, parent: 400, fuzzy: 300, fuzzyAlias: 200 };
  const STOP = new Set(["and", "the", "of", "for", "my", "a", "to"]);

  const SYNONYMS = [
    ["gas", "fuel", "~gasoline", "~petrol", "~gas station", "~diesel"],
    ["doctor", "medical", "~clinic", "~physician", "~hospital", "~urgent care", "~copay"],
    ["dental", "dentist", "~teeth", "~orthodontist"],
    ["pharmacy", "~drugstore", "~prescription", "~meds", "~medicine", "~rx"],
    ["health", "wellness", "healthcare"],
    ["groceries", "grocery", "~food", "supermarket", "~market"],
    ["restaurants", "restaurant", "dining", "~dinner", "~lunch", "~eat out", "~eating out"],
    ["food out", "dining", "~eating out"],
    ["fast food", "~burgers", "takeout", "~drive thru"],
    ["delivery", "takeout", "~food delivery"],
    ["coffee", "cafe", "~espresso", "~latte"],
    ["rideshare", "taxi", "~cab", "~ride"],
    ["transport", "transportation", "~commute", "~travel to work"],
    ["car", "~auto", "~vehicle", "parking", "tolls", "~repair", "~mechanic", "~oil change"],
    ["rent", "~housing", "~landlord", "~lease", "~apartment", "mortgage"],
    ["electric", "electricity", "~power", "~energy"],
    ["water", "~sewer", "~trash"],
    ["internet", "wifi", "~broadband", "~cable", "~isp"],
    ["phone", "mobile", "~cell", "~cellphone", "~wireless"],
    ["utilities", "utility", "~bills"],
    ["insurance", "~policy", "~premium", "~coverage"],
    ["streaming", "~tv", "~movies", "~shows", "~video"],
    ["music", "~audio", "~songs", "~podcasts"],
    ["ai", "~chatbot", "~llm", "~assistant"],
    ["software", "~saas", "~apps", "~app"],
    ["cloud", "hosting", "~server", "~domain", "~vps"],
    ["clothing", "clothes", "apparel", "~shoes"],
    ["furniture", "~decor", "~home goods"],
    ["household", "~cleaning", "~supplies", "~toiletries", "~home"],
    ["online", "~ecommerce", "~web order", "~online shopping"],
    ["shopping", "~retail", "~store", "~stuff"],
    ["games", "gaming", "~video games", "~console"],
    ["events", "~outings", "concert", "tickets", "~show"],
    ["fun", "entertainment", "~leisure", "~hobby"],
    ["hair", "~grooming", "barber", "salon", "~haircut"],
    ["gifts", "giving", "donation", "charity", "~present"],
    ["travel", "~trip", "hotel", "flight", "~airline", "vacation"],
    ["interest", "~finance charge", "~apr"],
    ["bank", "atm", "~overdraft"],
    ["fees", "~fee", "~charges", "~penalty"],
    ["foreign", "~fx", "~international", "~currency"],
    ["paycheck", "salary", "wages", "payroll", "~pay"],
    ["income", "~earnings", "~deposit"],
    ["transfers", "transfer", "~move money"],
    ["zelle", "venmo", "~cash app", "~p2p", "~send money"],
    ["loans", "loan", "~lender", "~installment"],
    ["collections", "~settlement", "~collector"],
    ["debt", "~owe", "~payoff"],
    ["subscriptions", "subscription", "~membership", "~recurring", "~monthly"],
    ["hardware", "~parts", "computer", "~pc"],
    ["gadgets", "accessories", "~electronics", "~devices"],
    ["tech", "~electronics", "~technology"],
    ["ignored", "~ignore", "~not spending", "~skip"],
    ["unsorted", "~uncategorized", "~other", "~misc", "~unknown"],
    ["personal", "~self care"],
  ];

  function fold(s) {
    let out = "";
    for (const ch of String(s == null ? "" : s)) {
      const base = ch.normalize("NFD")[0].toLowerCase();
      const c = /[a-z0-9]/.test(base) ? base : " ";
      out += ch.length === 2 ? c + " " : c;
    }
    return out;
  }
  function normMap(s) {
    const f = fold(s);
    let n = "";
    const map = [];
    for (let i = 0; i < f.length; i++) {
      if (f[i] === " " && (!n.length || n[n.length - 1] === " ")) continue;
      n += f[i]; map.push(i);
    }
    if (n.endsWith(" ")) { n = n.slice(0, -1); map.pop(); }
    return { n, map };
  }
  const norm = (s) => normMap(s).n;
  function words(n) {
    const out = [];
    const re = /[a-z0-9]+/g;
    let m;
    while ((m = re.exec(n))) out.push({ w: m[0], at: m.index });
    return out;
  }
  const maxEdits = (n) => (n < 4 ? 0 : n < 6 ? 1 : 2);

  function prefixDist(q, w, cut) {
    const m = q.length, n = Math.min(w.length, m + cut);
    if (!m) return { d: 0, k: 0 };
    let prev2 = null, prev = new Array(n + 1), cur;
    for (let j = 0; j <= n; j++) prev[j] = j;
    for (let i = 1; i <= m; i++) {
      cur = new Array(n + 1); cur[0] = i;
      let rowMin = cur[0];
      for (let j = 1; j <= n; j++) {
        const cost = q[i - 1] === w[j - 1] ? 0 : 1;
        let v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
        if (prev2 && i > 1 && j > 1 && q[i - 1] === w[j - 2] && q[i - 2] === w[j - 1]) v = Math.min(v, prev2[j - 2] + 1);
        cur[j] = v; if (v < rowMin) rowMin = v;
      }
      if (rowMin > cut) return null;
      prev2 = prev; prev = cur;
    }
    let best = null;
    for (let k = Math.max(1, m - cut); k <= n; k++) if (!best || prev[k] < best.d) best = { d: prev[k], k };
    return best && best.d <= cut ? best : null;
  }
  function dist(a, b) {
    const m = a.length, n = b.length, D = [];
    for (let i = 0; i <= m; i++) { D.push(new Array(n + 1).fill(0)); D[i][0] = i; }
    for (let j = 0; j <= n; j++) D[0][j] = j;
    for (let i = 1; i <= m; i++) for (let j = 1; j <= n; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      D[i][j] = Math.min(D[i - 1][j] + 1, D[i][j - 1] + 1, D[i - 1][j - 1] + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) D[i][j] = Math.min(D[i][j], D[i - 2][j - 2] + 1);
    }
    return D[m][n];
  }
  function bigrams(s) {
    const t = s.replace(/ /g, ""), out = new Map();
    for (let i = 0; i < t.length - 1; i++) { const g = t.slice(i, i + 2); out.set(g, (out.get(g) || 0) + 1); }
    return out;
  }
  function dice(a, b) {
    const A = bigrams(a), B = bigrams(b);
    let inter = 0, na = 0, nb = 0;
    for (const v of A.values()) na += v;
    for (const v of B.values()) nb += v;
    for (const [g, v] of A) if (B.has(g)) inter += Math.min(v, B.get(g));
    return na + nb ? (2 * inter) / (na + nb) : 0;
  }

  function field(text, kind) { const { n, map } = normMap(text); return { text: String(text), n, map, words: words(n), kind }; }
  const toText = (fd, rs) => (rs || []).filter(([a, b]) => b > a && a < fd.map.length).map(([a, b]) => [fd.map[a], fd.map[Math.min(b, fd.map.length) - 1] + 1]);

  function build(nodes, hints) {
    hints = hints || {};
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const groups = SYNONYMS.map((g) => ({ all: g.map((w) => norm(w.replace(/^~/, ""))), strong: g.filter((w) => w[0] !== "~").map(norm) }));
    const boost = new Map();
    (hints.top || []).forEach((id, i) => boost.set(id, Math.max(boost.get(id) || 0, 6 - Math.min(i, 5))));
    (hints.recent || []).forEach((id, i) => boost.set(id, Math.max(boost.get(id) || 0, 9 - Math.min(i, 3))));
    const entries = nodes.map((n, order) => {
      const label = field(n.label, "label");
      const anc = [];
      let p = byId.get(n.parent_id), guard = 0;
      while (p && guard++ < 8) { anc.push(field(p.label, "parent")); p = byId.get(p.parent_id); }
      const seen = new Set([label.n]);
      const aliases = [];
      const add = (t, kind) => { const k = norm(t); if (k.length < 2 || seen.has(k)) return; seen.add(k); aliases.push(field(t, kind)); };
      const padded = " " + label.n + " ";
      for (const g of groups) if (g.strong.some((w) => padded.includes(" " + w + " "))) g.all.forEach((w) => add(w, "synonym"));
      for (const t of (hints.plaid || {})[n.id] || []) add(t, "plaid");
      for (const t of (hints.merchants || {})[n.id] || []) add(t, "merchant");
      return { id: n.id, depth: n.depth || 0, order, label, anc, parent: anc[0] ? anc[0].text : "", aliases, boost: boost.get(n.id) || 0, archived: !!n.archived };
    });
    return { entries, byId: new Map(entries.map((e) => [e.id, e])) };
  }

  function tokensOf(q) {
    let t = norm(q).split(" ").filter(Boolean);
    if (t.length > 1) { const k = t.filter((x) => !STOP.has(x)); if (k.length) t = k; }
    return t;
  }

  function matchTokens(tokens, fields, fuzzy) {
    const used = new Set(), hits = [];
    let edits = 0;
    for (const tok of tokens) {
      let best = null;
      fields.forEach((fd, fi) => fd.words.forEach((w, wi) => {
        if (used.has(fi + ":" + wi)) return;
        if (w.w.startsWith(tok)) { if (!best || best.d > 0 || fi < best.fi) best = { d: 0, fi, wi, at: w.at, len: tok.length }; return; }
        if (!fuzzy) return;
        const cut = maxEdits(tok.length);
        if (!cut) return;
        const r = prefixDist(tok, w.w, cut);
        if (r && (!best || r.d < best.d || (r.d === best.d && fi < best.fi))) best = { d: r.d, fi, wi, at: w.at, len: r.k };
      }));
      if (!best) return null;
      used.add(best.fi + ":" + best.wi); edits += best.d;
      hits.push({ fi: best.fi, at: best.at, len: best.len });
    }
    return { edits, hits };
  }

  function shown(a, hl) {
    if (a.kind !== "plaid") return { text: a.text, kind: a.kind, hl: toText(a, hl) };
    const hit = a.words.filter((w) => hl.some(([x, y]) => x < w.at + w.w.length && y > w.at));
    let text = "", out = [];
    for (const w of hit) {
      const at = text ? text.length + 1 : 0;
      for (const [x, y] of hl) if (x < w.at + w.w.length && y > w.at) out.push([at + Math.max(0, x - w.at), at + Math.min(w.w.length, y - w.at)]);
      text += (text ? " " : "") + w.w;
    }
    return { text, kind: a.kind, hl: out };
  }

  function score(e, full, tokens) {
    const L = e.label, ln = L.n, compact = full.replace(/ /g, "");
    const fromHits = (hits) => {
      const hl = [], phl = [];
      for (const h of hits) if (h.fi === 0) hl.push([h.at, h.at + h.len]); else if (h.fi === 1) phl.push([h.at, h.at + h.len]);
      return { hl, phl };
    };
    if (ln === full) return { tier: "exact", s: TIER.exact, hl: [[0, ln.length]] };
    if (ln.startsWith(full)) return { tier: "prefix", s: TIER.prefix, hl: [[0, full.length]] };
    const ws = (" " + ln).indexOf(" " + full);
    if (ws >= 0) return { tier: "wordstart", s: TIER.wordstart, hl: [[ws, ws + full.length]] };
    const fields = [L, ...e.anc];
    const mt = tokens.length > 1 ? matchTokens(tokens, fields, false) : null;
    if (mt && mt.hits.some((h) => h.fi === 0)) {
      const inLabel = mt.hits.every((h) => h.fi === 0);
      return { tier: "words", s: TIER.words + (inLabel ? 50 : 0), ...fromHits(mt.hits) };
    }
    if (compact.length >= 2) {
      const sub = ln.indexOf(full);
      if (sub >= 0) return { tier: "substring", s: TIER.substring, hl: [[sub, sub + full.length]] };
    }
    let alias = null;
    for (const a of e.aliases) {
      let r = null, hl = null;
      const wsA = (" " + a.n).indexOf(" " + full);
      if (a.n === full) { r = 60; hl = [[0, full.length]]; }
      else if (wsA === 0) { r = 40; hl = [[0, full.length]]; }
      else if (wsA > 0) { r = 30; hl = [[wsA, wsA + full.length]]; }
      else if (tokens.length > 1) { const m = matchTokens(tokens, [a], false); if (m) { r = 20; hl = m.hits.map((h) => [h.at, h.at + h.len]); } }
      if (r === null && compact.length >= 3) { const at = a.n.indexOf(full); if (at >= 0) { r = 0; hl = [[at, at + full.length]]; } }
      if (r === null) continue;
      r += a.kind === "synonym" ? 6 : a.kind === "merchant" ? 3 : 0;
      if (!alias || r > alias.r) alias = { r, a, hl };
    }
    if (alias) return { tier: "alias", s: TIER.alias + alias.r, hl: [], alias: shown(alias.a, alias.hl) };
    const pm = matchTokens(tokens, e.anc, false);
    if (pm && e.anc.length) return { tier: "parent", s: TIER.parent - 10 * (e.depth || 0), hl: [], phl: pm.hits.filter((h) => h.fi === 0).map((h) => [h.at, h.at + h.len]) };
    const fz = matchTokens(tokens, fields, true);
    if (fz && fz.hits.some((h) => h.fi === 0)) {
      const firstDiffers = tokens[0][0] !== (L.words[0] ? L.words[0].w[0] : "") ? 10 : 0;
      return { tier: "fuzzy", s: TIER.fuzzy - 30 * fz.edits - firstDiffers, ...fromHits(fz.hits) };
    }
    if (tokens.every((t) => t.length >= 4)) {
      let best = null;
      for (const a of e.aliases) {
        const m = matchTokens(tokens, [a], true);
        if (m && (!best || m.edits < best.m.edits)) best = { a, m };
      }
      if (best) return { tier: "fuzzyAlias", s: TIER.fuzzyAlias - 30 * best.m.edits, hl: [],
        alias: shown(best.a, best.m.hits.map((h) => [h.at, h.at + h.len])) };
    }
    return null;
  }

  function search(index, query, o) {
    o = o || {};
    const limit = o.limit || 50;
    const tokens = tokensOf(query);
    const full = tokens.join(" ");
    const pool = index.entries.filter((e) => !e.archived && (!o.filter || o.filter(e.id)));
    if (!full) return { results: [], closest: [], exact: false, tokens };
    const out = [];
    for (const e of pool) {
      const r = score(e, full, tokens);
      if (!r) continue;
      const lenPenalty = Math.min(e.label.n.length, 40) / 10;
      out.push({ id: e.id, label: e.label.text, parent: e.parent, tier: r.tier, score: r.s + e.boost - lenPenalty,
        hl: toText(e.label, r.hl), phl: e.anc[0] ? toText(e.anc[0], r.phl) : [], alias: r.alias || null, order: e.order });
    }
    out.sort((a, b) => b.score - a.score || a.order - b.order);
    const exact = out.some((r) => r.tier === "exact");
    let closest = [];
    if (!out.length) {
      const compact = full.replace(/ /g, "");
      closest = pool.map((e) => {
        let s = dice(compact, e.label.n);
        for (const a of e.aliases) s = Math.max(s, dice(compact, a.n) * 0.9);
        return { id: e.id, label: e.label.text, parent: e.parent, tier: "closest", sim: s, score: s + e.boost / 1000, hl: [], phl: [], alias: null, order: e.order };
      }).filter((r) => r.sim >= 0.2).sort((a, b) => b.score - a.score || a.order - b.order).slice(0, 3);
    }
    return { results: out.slice(0, limit), closest, exact, tokens };
  }

  function highlight(text, ranges, esc) {
    text = String(text);
    if (!ranges || !ranges.length) return esc(text);
    const marks = new Array(text.length).fill(false);
    for (const [a, b] of ranges) for (let i = Math.max(0, a); i < Math.min(text.length, b); i++) marks[i] = true;
    let out = "", i = 0;
    while (i < text.length) {
      const on = marks[i]; let j = i;
      while (j < text.length && marks[j] === on) j++;
      out += on ? "<mark>" + esc(text.slice(i, j)) + "</mark>" : esc(text.slice(i, j));
      i = j;
    }
    return out;
  }

  return { build, search, highlight, norm, fold, dist, prefixDist, maxEdits, dice, SYNONYMS, TIER, version: 1 };
});
