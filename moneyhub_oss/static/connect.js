(() => {
"use strict";
const PLAID_JS = "https://cdn.plaid.com/link/v2/stable/link-initialize.js";
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"'`]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "`": "&#96;" }[c]));
const params = new URLSearchParams(location.search);
let id = params.get("id") || "";
const oauth = params.has("oauth_state_id");
const nonce = (document.currentScript && document.currentScript.nonce) || "";
const STEPS = { requested: 1, preparing: 1, ready: 2, exchanging: 3, syncing: 3, done: 4 };
let opened = false, posted = false, timer = null;

try { const t = JSON.parse(localStorage.getItem("mh-theme") || '"auto"'); if (t !== "auto") document.documentElement.dataset.theme = t; } catch { }

async function call(method, path, body) {
  const res = await window.mhSessionFetch(path, { method, credentials: "same-origin", headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  if (res.status === 401) { location.href = "/"; throw new Error("unauthorized"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok && res.status !== 409) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
function show(title, sub, state, actions = "") {
  $("#c-title").textContent = title;
  $("#c-sub").textContent = sub;
  const n = STEPS[state] || 0;
  document.querySelectorAll("#c-steps i").forEach((el, i) => el.classList.toggle("on", i < n));
  $("#c-actions").innerHTML = actions;
}
const home = (label = "Back to accounts") => `<a class="btn primary" href="/#/connections">${esc(label)}</a>`;

async function poll() {
  clearTimeout(timer);
  let d;
  try { d = await call("GET", "/api/connections"); } catch (e) { if (e.message !== "unauthorized") { show("Can't reach the app", "Check your connection and try again.", "", home()); } return; }
  const L = d.link || {};
  if (oauth && !id && L.id) id = L.id;
  if (L.id !== id) { show("This session has ended", "Start again from Accounts & connections.", "", home()); return; }
  const st = L.state;
  if (st === "requested" || st === "preparing") show("Connecting securely…", "Getting a one-time Plaid session from the server.", st);
  else if (st === "ready") {
    if (!posted) {
      show("Plaid is ready", "Choose your bank and the accounts to share in Plaid's window.", st, `<button class="btn primary" id="open-plaid">Continue to Plaid</button>`);
      $("#open-plaid").addEventListener("click", () => openLink(L.link_token, true));
      if (oauth && !opened) openLink(L.link_token, false);
    } else show("Saving the connection…", "Plaid is done; the server is picking it up.", "exchanging");
  }
  else if (st === "exchanging") show("Saving the connection…", "Storing it safely on your server.", st);
  else if (st === "syncing") show("Bringing in your accounts…", "The first sync can take up to a minute.", st);
  else if (st === "done") {
    const r = L.result || {};
    show(r.new_accounts ? `${r.new_accounts} account${r.new_accounts === 1 ? "" : "s"} added` : "Connection updated", r.transactions_added ? `${r.transactions_added} transactions came in.` : "Everything is up to date.", st, home("Done"));
    setTimeout(() => { location.href = "/#/connections"; }, 1600);
    return;
  }
  else if (st === "cancelled") { show("No changes made", "You closed Plaid before finishing.", "", home()); return; }
  else { show(st === "expired" ? "The session timed out" : "That didn't finish", (L.error || "Nothing changed.") + " You can try again.", "", home()); return; }
  timer = setTimeout(poll, st === "ready" ? 5000 : 1500);
}

function onSuccess(publicToken, meta) {
  posted = true;
  const m = meta || {};
  const body = { public_token: publicToken,
    institution: m.institution ? { name: m.institution.name, institution_id: m.institution.institution_id } : undefined,
    accounts: (m.accounts || []).map((a) => ({ id: a.id, name: a.name, mask: a.mask, type: a.type, subtype: a.subtype })) };
  show("Saving the connection…", "Plaid is done; the server is picking it up.", "exchanging");
  call("POST", `/api/connections/link/${encodeURIComponent(id)}/result`, body).then(poll).catch((e) => show("That didn't finish", e.message, "", home()));
}
function onExit(err) {
  if (posted) return;
  call("POST", `/api/connections/link/${encodeURIComponent(id)}/exit`, { error_code: (err && err.error_code) || null })
    .finally(() => { location.href = "/#/connections"; });
}

function openLink(token, userTap) {
  if (!userTap && !oauth) return;
  opened = true;
  if (!token) return;
  if (token.startsWith("link-fake-")) return standIn();
  const go = () => {
    try { window.Plaid.create({ token, onSuccess, onExit, ...(oauth ? { receivedRedirectUri: window.location.href } : {}) }).open(); }
    catch (e) { show("Plaid didn't open", "Tap Continue to try again.", "ready", `<button class="btn primary" id="open-plaid">Continue to Plaid</button>`); $("#open-plaid").addEventListener("click", () => openLink(token, true)); }
  };
  if (window.Plaid) return go();
  const s = document.createElement("script");
  s.src = PLAID_JS; if (nonce) s.nonce = nonce;
  s.onload = go;
  s.onerror = () => {
    show("Couldn't load Plaid", "Plaid's page didn't load. Check your connection and try again.", "ready", `<button class="btn primary" id="open-plaid">Try again</button>`);
    $("#open-plaid").addEventListener("click", () => { s.remove(); openLink(token, true); });
  };
  document.head.appendChild(s);
}

function standIn() {
  const root = $("#sheet-root");
  const accts = [{ id: "fake-chk", name: "Basic Checking", mask: "0420", type: "depository", subtype: "checking" }, { id: "fake-sav", name: "Rainy Day Savings", mask: "7731", type: "depository", subtype: "savings" }];
  root.innerHTML = `<div class="sheet-back"></div><div class="sheet" role="dialog" aria-modal="true" aria-label="Plaid stand-in"><div class="grab"></div>
    <div class="sheet-head"><div><div class="title">Plaid <span class="tag grey">stand-in</span></div><div class="sub">Fake backend: nothing leaves this machine</div></div></div>
    <div class="kv"><span>Institution</span><span>Example Platypus Bank</span></div>
    ${accts.map((a, i) => `<div class="toggle"><label for="fa${i}">${esc(a.name)} ·· ${esc(a.mask)}</label><input id="fa${i}" type="checkbox" checked data-i="${i}"></div>`).join("")}
    <div class="btn-row"><button class="btn" id="fake-cancel">Cancel</button><button class="btn primary" id="fake-ok">Continue</button></div></div>`;
  $("#fake-ok").addEventListener("click", () => {
    const chosen = [...root.querySelectorAll("input[data-i]:checked")].map((el) => accts[+el.dataset.i]);
    const uuid = (crypto.randomUUID && crypto.randomUUID()) || "00000000-0000-4000-8000-000000000000";
    root.innerHTML = "";
    onSuccess("public-sandbox-" + uuid, { institution: { name: "Example Platypus Bank", institution_id: "ins_fake" }, accounts: chosen });
  });
  $("#fake-cancel").addEventListener("click", () => { root.innerHTML = ""; onExit(null); });
}

if (!id && !oauth) show("No session", "Start from Accounts & connections.", "", home()); else poll();
})();
