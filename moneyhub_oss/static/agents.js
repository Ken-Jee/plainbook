const scrollHow = () => matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";
const $ = (selector, root = document) => root.querySelector(selector);

try { const t = JSON.parse(localStorage.getItem("mh-theme") || '"auto"'); if (t !== "auto") document.documentElement.dataset.theme = t; } catch { }

// Each permission in plain words. Only the modes some agent tool uses: other writes would grant nothing.
const PERMS = [
  ["accounts", "read", "See accounts", "accounts"],
  ["balances", "read", "See balances", "balances"],
  ["transactions", "read", "See transactions and spending", "spending"],
  ["transactions", "write", "Change categories, add notes and sorting rules", "sorting and notes"],
  ["bills", "read", "See bills and paychecks", "bills"],
  ["views", "read", "See custom pages", "custom pages"],
  ["views", "write", "Build custom pages", "building pages"],
];
const READ = ["accounts:read", "balances:read", "transactions:read", "bills:read"];
const PRESETS = {
  read: { name: "Read only", scopes: READ },
  sort: { name: "Can sort and add notes", scopes: [...READ, "transactions:write"] },
};
const TOOL_WORDS = {
  list_accounts: "Looked at accounts", get_balances: "Looked at balances", search_transactions: "Searched transactions",
  list_bills: "Looked at bills", list_subscriptions: "Looked at subscriptions", spending_summary: "Looked at spending",
  safe_to_spend: "Checked safe to spend", paycheck_plan: "Looked at the paycheck plan",
  categorize_transaction: "Changed a category", add_note: "Added a note", add_rule: "Added a sorting rule",
  get_view: "Opened a custom page", render_view_data: "Opened a custom page", set_view: "Saved a custom page",
};
// Writes whose audit reference is a feedback id the app's Undo understands.
const UNDOABLE = new Set(["categorize_transaction", "add_note", "add_rule"]);
const labels = new Map();

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

async function api(method, path, body) {
  const options = { method, credentials: "same-origin", headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await window.mhSessionFetch(path, options);
  const type = response.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await response.json() : null;
  if (!response.ok) throw new Error((data && data.error) || "Request failed: " + response.status);
  return data;
}

function showError(node, error) {
  const message = String((error && error.message) || error);
  node.textContent = /sign in/i.test(message) ? "Sign in to Plainbook first, then reload this page." : message;
}

// Local time, short: "Dec 8, 1:31 PM" this year, "Dec 8, 2025" otherwise.
function when(value, withTime = true) {
  if (!value) return "never";
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return String(value);
  const thisYear = at.getFullYear() === new Date().getFullYear();
  const opts = { month: "short", day: "numeric" };
  if (!thisYear) opts.year = "numeric";
  if (withTime && thisYear) Object.assign(opts, { hour: "numeric", minute: "2-digit" });
  return at.toLocaleString([], opts);
}

const keyOf = (scope) => scope.data_type + ":" + scope.mode;
const plain = (scope) => !(scope.accounts && scope.accounts.length) && !scope.date_from && !scope.date_to && scope.redaction !== "full";

// What a key may do, in the words the form used.
function canDo(scopes) {
  const keys = scopes.map(keyOf).sort();
  if (scopes.every(plain)) {
    for (const preset of Object.values(PRESETS)) {
      if (keys.join() === [...preset.scopes].sort().join()) return preset.name;
    }
  }
  const words = PERMS.filter(([type, mode]) => keys.includes(type + ":" + mode)).map((p) => p[3]);
  let text = "Custom: " + (words.join(", ") || "nothing");
  if (scopes.some((s) => s.accounts && s.accounts.length)) text += " · some accounts";
  if (scopes.some((s) => s.date_from || s.date_to)) text += " · some dates";
  if (scopes.some((s) => s.redaction === "full")) text += " · unmasked account IDs";
  return text;
}

function statusOf(token) {
  if (token.revoked_at) return ["revoked", "tag grey"];
  if (token.expires_at && Date.parse(token.expires_at) <= Date.now()) return ["expired", "tag amber"];
  return ["on", "tag"];
}

function buildCustom() {
  const box = $("#custom");
  box.replaceChildren(el("div", "perm-head", "Permissions"));
  for (const [type, mode, words] of PERMS) {
    const row = el("div", "toggle");
    const id = "scope-" + type + "-" + mode;
    const label = el("label", null, words);
    label.htmlFor = id;
    const input = document.createElement("input");
    input.type = "checkbox";
    input.id = id;
    input.dataset.scope = type + ":" + mode;
    input.checked = READ.includes(type + ":" + mode);
    row.append(label, input);
    box.append(row);
  }
}

function chosenScopes() {
  const preset = document.querySelector("input[name=preset]:checked").value;
  const keys = preset === "custom"
    ? [...document.querySelectorAll("#custom input:checked")].map((input) => input.dataset.scope)
    : PRESETS[preset].scopes;
  return keys.map((key) => {
    const [data_type, mode] = key.split(":");
    return { data_type, mode };
  });
}

async function loadTokens() {
  const list = $("#tokens");
  const errorNode = $("#token-err");
  errorNode.textContent = "";
  const data = await api("GET", "/api/agents/tokens");
  list.replaceChildren();
  for (const token of data.tokens) labels.set(String(token.id), token.label);
  if (!data.tokens.length) {
    list.append(el("p", "cap empty", "No assistant keys yet. Make one above."));
    return;
  }
  // Keys that still work first, newest first.
  const sorted = [...data.tokens].sort((a, b) => (statusOf(a)[0] === "on" ? 0 : 1) - (statusOf(b)[0] === "on" ? 0 : 1)
    || String(b.created_at).localeCompare(String(a.created_at)) || b.id - a.id);
  for (const token of sorted) {
    const [word, cls] = statusOf(token);
    const row = el("div", "row key-row" + (word === "on" ? "" : " off"));
    const main = el("div", "main");
    const heading = el("div", "t");
    heading.append(el("span", null, token.label), el("span", cls, word));
    const ends = token.revoked_at ? "Revoked " + when(token.revoked_at, false)
      : token.expires_at ? (word === "expired" ? "Ended " : "Ends ") + when(token.expires_at, false) : "Never ends";
    main.append(heading, el("div", "s", canDo(token.scopes)),
      el("div", "s", "Made " + when(token.created_at, false) + " · " + ends + " · Last used " + when(token.last_used_at)));
    row.append(main);
    if (!token.revoked_at) {
      const button = el("button", "btn danger small", "Revoke");
      button.type = "button";
      button.setAttribute("aria-label", "Revoke " + token.label);
      button.addEventListener("click", async () => {
        if (!window.confirm("Revoke “" + token.label + "”?\n\nThe assistant using this key stops working right away. You can't turn it back on.")) return;
        button.disabled = true;
        try {
          await api("POST", "/api/agents/tokens/" + encodeURIComponent(token.id) + "/revoke", {});
          await loadTokens();
        } catch (error) {
          button.disabled = false;
          showError(errorNode, error);
        }
      });
      row.append(button);
    }
    list.append(row);
  }
}

function auditRow(row) {
  const item = el("div", "row log-row");
  const main = el("div", "main");
  const title = el("div", "t", TOOL_WORDS[row.tool] || "Asked for something it can't use");
  if (!row.allowed) title.append(el("span", "tag rose", "refused"));
  const who = labels.get(String(row.token_id)) || "A deleted key";
  const parts = [who, when(row.at)];
  const rows = Number(row.rows) || 0;
  if (row.mode === "write" && row.allowed && rows > 1) parts.push(rows.toLocaleString() + " changed");
  main.append(title, el("div", "s", parts.join(" · ")));
  item.append(main);
  if (row.allowed && UNDOABLE.has(row.tool) && row.write_ref && /^\d+$/.test(String(row.write_ref))) {
    const button = el("button", "btn small", "Undo");
    button.type = "button";
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        await api("POST", "/api/feedback/" + encodeURIComponent(row.write_ref) + "/undo", {});
        button.textContent = "Undone";
      } catch (error) {
        button.disabled = false;
        showError($("#audit-err"), error);
      }
    });
    item.append(button);
  }
  return item;
}

let before = null;

async function loadAudit(older) {
  const errorNode = $("#audit-err");
  errorNode.textContent = "";
  const params = new URLSearchParams({ limit: "50" });
  if (older && before) params.set("before", String(before));
  const data = await api("GET", "/api/agents/audit?" + params.toString());
  const body = $("#audit");
  if (!older) body.replaceChildren();
  for (const item of data.items) body.append(auditRow(item));
  if (!body.children.length) body.append(el("p", "cap empty", "Nothing yet."));
  before = data.next_before;
  $("#older").hidden = !before;
  const chain = $("#chain");
  chain.textContent = data.verify_chain ? "log intact" : "log was changed";
  chain.className = data.verify_chain ? "tag" : "tag rose";
}

// Setup text for the three ways an assistant connects, with this server's address and the new key filled in.
function snippets(key) {
  const origin = window.location.origin;
  return {
    http: {
      help: "For apps that connect to an MCP server by web address, like Claude Code, Cursor or VS Code. Paste this into the app's MCP settings.",
      text: JSON.stringify({ mcpServers: { plainbook: { type: "http", url: origin + "/mcp", headers: { Authorization: "Bearer " + key } } } }, null, 2),
    },
    local: {
      help: "For apps on this computer when Plainbook is installed directly here (not in Docker). Save the key in a file only you can read, then fill in both paths.",
      text: JSON.stringify({ mcpServers: { plainbook: { command: "plainbook", args: ["mcp", "--stdio"],
        env: { MONEYHUB_DATA_DIR: "/path/to/plainbook-data", MONEYHUB_AGENT_TOKEN_FILE: "/path/to/plainbook-key" } } } }, null, 2),
    },
    curl: {
      help: "To test the key from a terminal. This lists what the key can use.",
      text: "curl -H 'Authorization: Bearer " + key + "' \\\n  " + origin + "/api/agent/v1/tools",
    },
  };
}

let snips = null;

function showSnip(kind) {
  for (const tab of document.querySelectorAll("#snip-tabs [role=tab]")) {
    const on = tab.dataset.snip === kind;
    tab.classList.toggle("on", on);
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    if (on) $("#snip-panel").setAttribute("aria-labelledby", tab.id);
  }
  $("#snip-help").textContent = snips[kind].help;
  $("#snip").textContent = snips[kind].text;
  $("#copy-snip").textContent = "Copy";
}

async function copyFrom(node, button, done) {
  try {
    await navigator.clipboard.writeText(node.textContent);
    button.textContent = done;
  } catch (error) {
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    button.textContent = "Selected, copy it now";
  }
}

function forget() {
  $("#raw").textContent = "";
  $("#snip").textContent = "";
  snips = null;
  $("#fresh").hidden = true;
}

buildCustom();

document.querySelectorAll("input[name=preset]").forEach((input) => input.addEventListener("change", () => {
  $("#custom").hidden = document.querySelector("input[name=preset]:checked").value !== "custom";
}));

$("#issue-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorNode = $("#issue-err");
  errorNode.textContent = "";
  const name = $("#label").value.trim();
  if (!name) {
    showError(errorNode, "Give the key a name, like the assistant that will use it");
    $("#label").focus();
    return;
  }
  const scopes = chosenScopes();
  if (!scopes.length) {
    showError(errorNode, "Turn on at least one permission");
    return;
  }
  const ttl = $("#ttl").value;
  const button = event.submitter || $("#issue-form button[type=submit]");
  button.disabled = true;
  try {
    const made = await api("POST", "/api/agents/tokens", { label: name, scopes, ttl_days: ttl === "never" ? null : Number(ttl) });
    snips = snippets(made.token);
    $("#raw").textContent = made.token;
    $("#copy").textContent = "Copy key";
    showSnip("http");
    $("#fresh").hidden = false;
    $("#issue-form").reset();
    $("#custom").hidden = true;
    buildCustom();
    $("#fresh").scrollIntoView({ behavior: scrollHow(), block: "start" });
    await loadTokens();
  } catch (error) {
    showError(errorNode, error);
  } finally {
    button.disabled = false;
  }
});

$("#snip-tabs").addEventListener("click", (event) => {
  const tab = event.target.closest("[role=tab]");
  if (tab && snips) showSnip(tab.dataset.snip);
});
$("#snip-tabs").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key) || !snips) return;
  const tabs = [...document.querySelectorAll("#snip-tabs [role=tab]")];
  const at = tabs.findIndex((tab) => tab.getAttribute("aria-selected") === "true");
  const next = tabs[(at + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
  showSnip(next.dataset.snip);
  next.focus();
});
$("#copy").addEventListener("click", () => copyFrom($("#raw"), $("#copy"), "Copied"));
$("#copy-snip").addEventListener("click", () => copyFrom($("#snip"), $("#copy-snip"), "Copied"));
$("#done").addEventListener("click", () => {
  forget();
  $("#tokens").scrollIntoView({ behavior: scrollHow(), block: "center" });
});
$("#older").addEventListener("click", () => loadAudit(true).catch((error) => showError($("#audit-err"), error)));

loadTokens().catch((error) => showError($("#token-err"), error))
  .finally(() => loadAudit(false).catch((error) => showError($("#audit-err"), error)));
