import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const C = require("../../moneyhub_oss/static/catsearch.js");

const T = [
  ["food", null, "Food"], ["food.groceries", "food", "Groceries"], ["food.restaurants", "food", "Restaurants"],
  ["food.fast", "food", "Fast food"], ["food.coffee", "food", "Café"],
  ["auto", null, "Auto"], ["auto.fuel", "auto", "Fuel"], ["auto.ins", "auto", "Car insurance"], ["auto.park", "auto", "Parking"],
  ["health", null, "Health"], ["health.medical", "health", "Medical"], ["health.dental", "health", "Doctor & dental"],
  ["health.pharmacy", "health", "Pharmacy"],
  ["home", null, "Home"], ["home.repairs", "home", "Repairs"], ["home.work", "home", "Homework"],
  ["fun", null, "Fun"], ["fun.bighome", "fun", "Big home party"], ["fun.chrome", "fun", "Chromehome"], ["fun.hone", "fun", "Hone"],
  ["house", null, "Household"], ["old", null, "Old stuff"],
].map(([id, parent_id, label]) => ({ id, parent_id, label, depth: parent_id ? 1 : 0, archived: id === "old" }));
const HINTS = { merchants: { "auto.fuel": ["Fuelstop", "Corner Gas"], "food.groceries": ["FreshMart"] },
  plaid: { "health.medical": ["medical"], "auto.fuel": ["transportation gas"] }, recent: [], top: [] };
const ix = C.build(T, HINTS);
const ids = (q, o) => C.search(ix, q, o).results.map((r) => r.id);
const first = (q) => ids(q)[0];
const marked = (r) => C.highlight(r.label, r.hl, (s) => s);

test("exports", () => {
  for (const k of ["build", "search", "highlight", "norm", "dist", "prefixDist", "maxEdits"]) assert.ok(k in C, k);
});

test("prefix and substring anywhere", () => {
  assert.equal(first("groc"), "food.groceries");
  assert.equal(first("staur"), "food.restaurants");
  assert.equal(C.search(ix, "staur").results[0].tier, "substring");
});

test("word starts across the label and its parent: 'gr fo' → Groceries · Food", () => {
  const r = C.search(ix, "gr fo").results[0];
  assert.equal(r.id, "food.groceries");
  assert.equal(r.parent, "Food");
  assert.equal(marked(r), "<mark>Gr</mark>oceries");
  assert.equal(C.highlight(r.parent, r.phl, (s) => s), "<mark>Fo</mark>od");
  assert.equal(first("car ins"), "auto.ins");
  assert.equal(first("fa fo"), "food.fast");
  assert.equal(first("ins car"), "auto.ins");
});

test("subcategories carry their parent; a parent's name finds its children", () => {
  const r = C.search(ix, "food").results;
  assert.equal(r[0].id, "food");
  assert.ok(r.some((x) => x.id === "food.restaurants" && x.parent === "Food" && x.tier === "parent"));
  assert.ok(r.findIndex((x) => x.id === "food.fast") < r.findIndex((x) => x.id === "food.restaurants"), "a word in the name beats the parent's");
});

test("small typos by length: 1 edit from 4 letters, 2 from 6, none under 4", () => {
  assert.deepEqual([C.maxEdits(3), C.maxEdits(4), C.maxEdits(5), C.maxEdits(6), C.maxEdits(12)], [0, 1, 1, 2, 2]);
  assert.equal(first("resturant"), "food.restaurants");
  assert.equal(first("grocreies"), "food.groceries");
  assert.equal(first("pharmcy"), "health.pharmacy");
  assert.equal(first("parkng"), "auto.park");
  assert.equal(first("grocr"), "food.groceries");
  assert.equal(C.search(ix, "resturant").results[0].tier, "fuzzy");
  assert.deepEqual(ids("fen"), []);
  assert.ok(!ids("rxstxxrant").includes("food.restaurants"), "3 edits is too many");
  assert.equal(C.dist("restaurant", "resturant"), 1);
  assert.equal(C.dist("ab", "ba"), 1);
});

test("synonyms from the tree's own words: gas → Fuel, doctor → Medical", () => {
  const gas = C.search(ix, "gas").results[0];
  assert.equal(gas.id, "auto.fuel");
  assert.equal(gas.tier, "alias");
  assert.equal(gas.alias.text, "gas");
  assert.equal(first("gasoline"), "auto.fuel");
  assert.ok(ids("doctor").slice(0, 2).includes("health.medical"));
  assert.equal(first("doctor"), "health.dental");
  assert.equal(first("prescription"), "health.pharmacy");
  assert.equal(first("dinner"), "food.restaurants");
  assert.equal(first("medicl"), "health.medical");
});

test("merchant history and Plaid words are aliases", () => {
  const r = C.search(ix, "fuelstop").results[0];
  assert.equal(r.id, "auto.fuel");
  assert.equal(r.alias.kind, "merchant");
  assert.equal(C.highlight(r.alias.text, r.alias.hl, (s) => s), "<mark>Fuelstop</mark>");
  assert.equal(first("corner"), "auto.fuel");
  assert.equal(first("freshmrt"), "food.groceries");
  const p = C.search(ix, "transportation").results.find((x) => x.id === "auto.fuel");
  assert.equal(p.alias.kind, "plaid");
  assert.equal(p.alias.text, "transportation");
});

test("generic words do not drag a synonym group onto every node that says them", () => {
  assert.deepEqual(ids("supermarket"), ["food.groceries"]);
});

test("ranking order: exact, prefix, word start, substring, alias, parent, fuzzy", () => {
  const r = C.search(ix, "home").results;
  const order = r.map((x) => `${x.id}:${x.tier}`);
  assert.deepEqual(order.slice(0, 6), ["home:exact", "home.work:prefix", "fun.bighome:wordstart", "fun.chrome:substring", "house:alias", "home.repairs:parent"]);
  const tiers = r.map((x) => x.tier);
  const rank = ["exact", "prefix", "wordstart", "words", "substring", "alias", "parent", "fuzzy", "fuzzyAlias"];
  for (let i = 1; i < tiers.length; i++) assert.ok(rank.indexOf(tiers[i - 1]) <= rank.indexOf(tiers[i]), order.join(" "));
  assert.equal(r[r.length - 1].id, "fun.hone");
  assert.equal(r[r.length - 1].tier, "fuzzy");
});

test("recent and most used break ties inside a band, never across bands", () => {
  const plain = C.build(T, {}), used = C.build(T, { recent: ["food.fast"], top: ["food.coffee"] });
  assert.notEqual(C.search(plain, "f").results[0].id, "food.fast");
  assert.equal(C.search(used, "f").results[0].id, "food.fast");
  assert.equal(C.search(used, "food").results[0].id, "food");
});

test("accents, punctuation and 'and' fold away; highlights land on the original letters", () => {
  assert.equal(first("cafe"), "food.coffee");
  const r = C.search(ix, "doctor and dental").results[0];
  assert.equal(r.id, "health.dental");
  const d = C.search(ix, "doctor d").results[0];
  assert.equal(d.id, "health.dental");
  assert.equal(marked(d), "<mark>Doctor & d</mark>ental");
  assert.equal(C.highlight("a<b", [[0, 3]], (s) => s.replace("<", "&lt;")), "<mark>a&lt;b</mark>");
});

test("no match: nothing ranked, the closest few by letters, and no exact flag", () => {
  const r = C.search(ix, "groshers");
  assert.ok(r.results.length === 0 || r.results[0].tier.startsWith("fuzzy"));
  const z = C.search(ix, "qqqzzz");
  assert.deepEqual(z.results, []);
  assert.deepEqual(z.closest, []);
  const c = C.search(ix, "medcare");
  assert.ok(c.closest.length <= 3);
  assert.equal(C.search(ix, "fuel").exact, true);
  assert.equal(C.search(ix, "fue").exact, false);
});

test("archived nodes and the caller's filter are left out", () => {
  assert.deepEqual(ids("old stuff"), []);
  assert.ok(!ids("old").includes("old"));
  assert.ok(!ids("f", { filter: (id) => !id.startsWith("food") }).some((id) => id.startsWith("food")));
});

test("empty query: no results (the picker shows recent, most used and the tree)", () => {
  assert.deepEqual(C.search(ix, "   ").results, []);
});

test("fast on a large tree: 2,000 nodes, every prefix of 12 queries", () => {
  const big = [];
  const words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet", "kilo", "lima"];
  for (let b = 0; b < 40; b++) {
    big.push({ id: "b" + b, parent_id: null, label: words[b % 12] + " " + b, depth: 0 });
    for (let c = 0; c < 49; c++) big.push({ id: `b${b}.c${c}`, parent_id: "b" + b, label: `${words[(b + c) % 12]} ${words[c % 12]} ${c}`, depth: 1 });
  }
  const bix = C.build(big, { merchants: { "b1.c1": ["Some Store", "Another Shop"] } });
  const qs = ["grocries", "hotel ind", "foxtrt", "kilo lima", "zzz", "del", "echo 4", "juliett", "brvo", "charly", "some st", "al ec"];
  const times = [];
  for (const q of qs) for (let i = 1; i <= q.length; i++) { const t0 = performance.now(); C.search(bix, q.slice(0, i)); times.push(performance.now() - t0); }
  times.sort((a, b) => a - b);
  const p95 = times[Math.floor(times.length * 0.95)];
  console.log(`# catsearch 2000 nodes: ${times.length} keystrokes, median ${times[times.length >> 1].toFixed(2)} ms, p95 ${p95.toFixed(2)} ms`);
  assert.ok(p95 < 50, `p95 ${p95} ms`);
});
