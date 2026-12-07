const $ = (selector, root = document) => root.querySelector(selector);

const TYPES = ["accounts", "balances", "transactions", "bills"];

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

function when(value) {
  if (!value) return "never";
  return String(value).replace("T", " ").slice(0, 19);
}

function scopeText(scopes) {
  return scopes.map((scope) => {
    let text = scope.data_type + ":" + scope.mode;
    if (scope.accounts && scope.accounts.length) text += " (" + scope.accounts.length + " accounts)";
    if (scope.date_from || scope.date_to) text += " (" + (scope.date_from || "the start") + " to " + (scope.date_to || "now") + ")";
    if (scope.redaction === "full") text += " full ids";
    return text;
  }).join(", ");
}

function statusOf(token) {
  if (token.revoked_at) return ["revoked", "tag grey"];
  if (token.expires_at && Date.parse(token.expires_at) <= Date.now()) return ["expired", "tag amber"];
  return ["active", "tag"];
}

function buildScopes() {
  const box = $("#scopes");
  box.replaceChildren();
  for (const type of TYPES) {
    const row = el("div", "scope-row");
    row.append(el("span", "scope-name", type));
    const group = el("span");
    for (const mode of ["read", "write"]) {
      const label = el("label", "scope-mode");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.id = "scope-" + type + "-" + mode;
      input.dataset.dataType = type;
      input.dataset.mode = mode;
      label.append(input, el("span", null, mode));
      group.append(label);
    }
    row.append(group);
    box.append(row);
  }
}

async function loadTokens() {
  const list = $("#tokens");
  const errorNode = $("#token-err");
  errorNode.textContent = "";
  const data = await api("GET", "/api/agents/tokens");
  list.replaceChildren();
  if (!data.tokens.length) {
    list.append(el("p", "sub", "No tokens yet."));
    return;
  }
  for (const token of data.tokens) {
    const row = el("div", "token-row");
    const main = el("div", "token-main");
    const heading = el("div", "title");
    heading.append(el("span", null, token.label));
    const [word, cls] = statusOf(token);
    heading.append(el("span", cls, word));
    const meta = el("div", "sub", scopeText(token.scopes));
    const dates = el("div", "sub", "created " + when(token.created_at) + " · expires " + when(token.expires_at) + " · last used " + when(token.last_used_at));
    main.append(heading, meta, dates);
    row.append(main);
    if (!token.revoked_at) {
      const actions = el("div", "token-actions");
      const button = el("button", "btn danger small", "Revoke");
      button.type = "button";
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await api("POST", "/api/agents/tokens/" + encodeURIComponent(token.id) + "/revoke", {});
          await loadTokens();
        } catch (error) {
          button.disabled = false;
          showError(errorNode, error);
        }
      });
      actions.append(button);
      row.append(actions);
    }
    list.append(row);
  }
}

function auditRow(row) {
  const tr = document.createElement("tr");
  const values = [when(row.at), row.token_id, row.tool, row.data_type, row.mode, row.allowed ? "yes" : "no", row.rows, row.write_ref || ""];
  values.forEach((value, index) => {
    const cell = el("td", index === 6 ? "num" : null, value);
    if (index === 5 && !row.allowed) cell.className = "neg";
    tr.append(cell);
  });
  return tr;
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
  before = data.next_before;
  $("#older").disabled = !before;
  const chain = $("#chain");
  chain.textContent = data.verify_chain ? "chain intact" : "chain broken";
  chain.className = data.verify_chain ? "tag" : "tag rose";
}

async function copyToken() {
  const button = $("#copy");
  const text = $("#raw").textContent;
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "Copied";
  } catch (error) {
    const range = document.createRange();
    range.selectNodeContents($("#raw"));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    button.textContent = "Selected, copy it now";
  }
}

buildScopes();

$("#issue-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorNode = $("#issue-err");
  errorNode.textContent = "";
  const scopes = [];
  document.querySelectorAll("#scopes input:checked").forEach((input) => {
    scopes.push({ data_type: input.dataset.dataType, mode: input.dataset.mode });
  });
  if (!scopes.length) {
    showError(errorNode, "Pick at least one scope");
    return;
  }
  const ttl = $("#ttl").value;
  try {
    const made = await api("POST", "/api/agents/tokens", {
      label: $("#label").value.trim(),
      scopes,
      ttl_days: ttl === "never" ? null : Number(ttl),
    });
    $("#raw").textContent = made.token;
    $("#fresh").hidden = false;
    $("#copy").textContent = "Copy token";
    await loadTokens();
  } catch (error) {
    showError(errorNode, error);
  }
});

$("#copy").addEventListener("click", copyToken);
$("#older").addEventListener("click", () => loadAudit(true).catch((error) => showError($("#audit-err"), error)));

loadTokens().catch((error) => showError($("#token-err"), error));
loadAudit(false).catch((error) => showError($("#audit-err"), error));
