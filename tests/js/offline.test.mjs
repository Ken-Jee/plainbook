import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = file => readFileSync(new URL("../../moneyhub_oss/static/" + file, import.meta.url), "utf8");

test("only the app shell can answer offline navigation", async () => {
  const origin = "https://example.test", events = {}, removed = [], entries = new Map();
  const cache = { put: (key, response) => entries.set(key, response), match: key => entries.get(key) };
  let online = true;
  vm.runInNewContext(source("sw.js"), {
    importScripts() {}, URL, Response,
    self: { location: { origin }, addEventListener: (k, fn) => events[k] = fn, clients: { claim() {} } },
    caches: { open: async () => cache, match: async key => cache.match(key),
      keys: async () => ["mh-shell-old", "other-app"], delete: key => removed.push(key) },
    fetch: async req => {
      if (!online) throw Error("offline");
      return new Response(new URL(req.url).pathname === "/" ? "Home" : "Other");
    },
  });
  const visit = async (path, mode = "navigate") => {
    let response;
    events.fetch({ request: { method: "GET", mode, url: origin + path }, respondWith: p => response = p });
    return response ? (await response).text() : null;
  };
  assert.equal(await visit("/"), "Home");
  await visit("/connect");
  online = false;
  assert.equal(await visit("/"), "Home");
  for (const path of ["/connect", "/connect?state=abc", "/agents", "/api/meta", "/logos/key", "/unknown"]) {
    assert.equal(await visit(path), null, path);
    assert.equal(await visit(path, "cors"), null, path);
  }
  let activation;
  events.activate({ waitUntil: p => activation = p });
  await activation;
  assert.deepEqual(removed, ["mh-shell-old"]);
});

for (const [tab, query] of [["account", "id=B"], ["receipt", "id=2"], ["transactions", "month=2030-02"]]) {
  test("offline " + tab + " never renders a saved record from another URL", async () => {
    const view = { textContent: "" }, app = source("app.js");
    const storage = new Map([["mh-signed-in", "true"], ["mh-last-" + tab,
      JSON.stringify({at: "2030-01-01", html: '<button data-id="A">January receipt 1</button>'})]]);
    const offline = async () => { throw Error("offline"); };
    const sandbox = {
      location: { hash: "#/" + tab + "?" + query }, URLSearchParams, clearTimeout, view,
      document: {body: {classList: {toggle() {}, remove() {}}}, querySelectorAll: () => []},
      $: () => view, localStorage: {getItem: key => storage.get(key)}, fmt: {time: x => x}, esc: x => x,
      receiptsOn: () => true, txnOpenT: null, searchT: null, connPoll: null, pinTitle() {},
    };
    for (const fn of ["home", "activity", "spend", "bills", "moreMenu", "accounts", "checks", "merchant",
      "category", "folder", "accountPage", "categories", "connections", "receiptsView", "receiptPage"]) sandbox[fn] = offline;
    await vm.runInNewContext(app.slice(app.indexOf("const state ="), app.indexOf("async function api("))
      + app.slice(app.indexOf("function parseHash()"), app.indexOf("const back = (href")) + "route()", sandbox);
    assert.doesNotMatch(view.innerHTML, /January|data-id=/);
    assert.match(view.innerHTML, /Try again/);
  });
}
